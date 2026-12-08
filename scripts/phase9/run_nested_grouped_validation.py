"""Leakage-conscious grouped cross-validation for DARE-RUL V1 vs V2.

Only data/features/phase4/<subset>/train_features.parquet is read. No official
test feature file or RUL_FD00*.txt label file is opened.

The code follows two levels:
1) Outer GroupKFold: each outer-held engine is excluded from all fitting/selection.
2) Inside each outer-training fold, V2 settings are selected using grouped held-out
   engines. Gate-training OOF predictions are generated only within the gate-fit
   engines. This avoids evaluating the gate on the same meta-rows used to fit it.

Because the Phase 6 validation cohort and earlier V2 results were previously seen,
the resulting estimates remain exploratory, not an untouched independent study.
"""
from __future__ import annotations

import argparse
import gc
import itertools
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.model_selection import GroupKFold

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.phase5.baseline_core import (  # noqa: E402
    build_regressor,
    calculate_metrics,
    capped_target,
    select_feature_columns,
)
from scripts.phase6.ensemble_core import (  # noqa: E402
    EXPERTS,
    adaptive_blend,
    build_error_gate,
    engine_balanced_sample_weights,
    engine_macro_metrics,
    make_gate_features,
    static_inverse_mae_weights,
)
from scripts.phase9.ensemble_v2 import blend_v2  # noqa: E402

SUBSETS = ("FD001", "FD002", "FD003", "FD004")
EXPERT_SPECS = (("RF15", "RF", 15), ("HGB15", "HGB", 15),
                ("RF30", "RF", 30), ("HGB30", "HGB", 30))


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--features-dir", type=Path, default=ROOT / "data" / "features" / "phase4")
    p.add_argument("--output-dir", type=Path, default=ROOT / "results" / "phase9" / "nested_validation")
    p.add_argument("--subsets", nargs="+", choices=SUBSETS, default=list(SUBSETS))
    p.add_argument("--rul-cap", type=int, default=125)
    p.add_argument("--outer-folds", type=int, default=5)
    p.add_argument("--inner-folds", type=int, default=3,
                   help="OOF folds used to train gates inside each fitting partition")
    p.add_argument("--gate-folds", type=int, default=3,
                   help="Grouped held-out folds used to choose V2 settings within outer training data")
    p.add_argument("--bootstrap-reps", type=int, default=500)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--overwrite", action="store_true")
    return p.parse_args()


def assert_disjoint_engines(train_ids, held_ids, label: str = "fold") -> None:
    train = set(pd.Series(train_ids).astype(int).tolist())
    held = set(pd.Series(held_ids).astype(int).tolist())
    overlap = train.intersection(held)
    if overlap:
        raise AssertionError(f"{label}: engine leakage detected: {sorted(overlap)[:10]}")


def candidate_grid() -> list[dict[str, float]]:
    """Predeclare 36 V2 candidates before running any outer folds."""
    return [
        {"error_floor": float(floor), "max_weight": float(max_weight),
         "shrinkage": float(shrinkage)}
        for floor, max_weight, shrinkage in itertools.product(
            (0.5, 1.0, 2.0), (0.5, 0.65, 0.8, 1.0), (0.0, 0.2, 0.5)
        )
    ]


def validate_training_frame(frame: pd.DataFrame, subset: str, outer_folds: int,
                            inner_folds: int, gate_folds: int) -> None:
    required = {"engine_id", "cycle", "RUL"}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"{subset}: training features lack {sorted(missing)}")
    if frame.duplicated(["engine_id", "cycle"]).any():
        raise ValueError(f"{subset}: duplicate engine_id/cycle rows")
    if frame[list(required)].isna().any().any():
        raise ValueError(f"{subset}: missing engine/cycle/RUL values")
    if not np.isfinite(frame["RUL"].to_numpy(dtype=float)).all():
        raise ValueError(f"{subset}: non-finite RUL labels")
    if frame.engine_id.nunique() < max(outer_folds, inner_folds, gate_folds):
        raise ValueError(f"{subset}: not enough engines for requested fold counts")


def fit_experts_predict(fit_frame: pd.DataFrame, predict_frame: pd.DataFrame,
                        cap: int, seed: int) -> pd.DataFrame:
    """Fit four fixed Phase 5 experts and return clipped predictions."""
    result = {}
    y_fit = capped_target(fit_frame, cap)
    for idx, (expert, kind, window) in enumerate(EXPERT_SPECS):
        columns = select_feature_columns(fit_frame, window)
        x_fit = fit_frame[columns].to_numpy(dtype=np.float32, copy=True)
        x_predict = predict_frame[columns].to_numpy(dtype=np.float32, copy=True)
        if not np.isfinite(x_fit).all() or not np.isfinite(x_predict).all():
            raise ValueError(f"{expert}: non-finite features")
        model = build_regressor(kind, seed=seed + idx)
        model.fit(x_fit, y_fit)
        predictions = np.asarray(model.predict(x_predict), dtype=float)
        if not np.isfinite(predictions).all():
            raise ValueError(f"{expert}: non-finite predictions")
        result[expert] = np.clip(predictions, 0.0, float(cap))
        del model, x_fit, x_predict
        gc.collect()
    return pd.DataFrame(result, columns=list(EXPERTS))


def generate_oof_experts(training: pd.DataFrame, cap: int, folds: int,
                         seed: int, label: str) -> pd.DataFrame:
    """Generate OOF base-expert predictions using only `training` engines."""
    training = training.sort_values(["engine_id", "cycle"], kind="stable").reset_index(drop=True)
    if training.engine_id.nunique() < folds:
        raise ValueError(f"{label}: not enough engines for {folds} OOF folds")
    y = capped_target(training, cap)
    groups = training.engine_id.to_numpy(dtype=int)
    oof = pd.DataFrame({
        "engine_id": groups,
        "cycle": training.cycle.astype(int).to_numpy(),
        "y_true": y,
    })
    for expert in EXPERTS:
        oof[expert] = np.nan
    cv = GroupKFold(n_splits=folds)
    for fold, (fit_idx, held_idx) in enumerate(cv.split(training, groups=groups), start=1):
        fit_frame = training.iloc[fit_idx].reset_index(drop=True)
        held_frame = training.iloc[held_idx].reset_index(drop=True)
        assert_disjoint_engines(fit_frame.engine_id, held_frame.engine_id,
                                f"{label}/OOF{fold}")
        pred = fit_experts_predict(fit_frame, held_frame, cap, seed + fold * 17)
        oof.loc[held_idx, list(EXPERTS)] = pred.to_numpy(dtype=float)
        print(f"      {label} OOF fold {fold}/{folds}: "
              f"{fit_frame.engine_id.nunique()} fit engines, {held_frame.engine_id.nunique()} held engines",
              flush=True)
    if oof[list(EXPERTS)].isna().any().any():
        raise AssertionError(f"{label}: incomplete OOF predictions")
    return oof


def engine_macro_mae_by_expert(oof: pd.DataFrame) -> dict[str, float]:
    output = {}
    y = oof.y_true.to_numpy(dtype=float)
    for expert in EXPERTS:
        abs_error = np.abs(oof[expert].to_numpy(dtype=float) - y)
        frame = pd.DataFrame({"engine_id": oof.engine_id.to_numpy(), "abs_error": abs_error})
        output[expert] = float(frame.groupby("engine_id", sort=False).abs_error.mean().mean())
    if not np.isfinite(list(output.values())).all():
        raise ValueError("OOF reliability values must be finite")
    return output


def fit_gates_from_oof(fit_frame: pd.DataFrame, oof: pd.DataFrame,
                       context_columns: list[str], seed: int):
    """Train the four expected-absolute-error gates on OOF predictions only."""
    if set(fit_frame.engine_id.unique()) != set(oof.engine_id.unique()):
        raise AssertionError("Gate OOF records must cover exactly the fitting engines")
    context = fit_frame[context_columns].reset_index(drop=True)
    experts = oof.loc[:, list(EXPERTS)].reset_index(drop=True)
    gate_x = make_gate_features(context, experts)
    weights = engine_balanced_sample_weights(oof.engine_id)
    gates = {}
    for idx, expert in enumerate(EXPERTS):
        errors = np.abs(oof[expert].to_numpy(dtype=float) - oof.y_true.to_numpy(dtype=float))
        gate = build_error_gate(seed + idx)
        gate.fit(gate_x.to_numpy(dtype=np.float32), errors, sample_weight=weights)
        gates[expert] = gate
    return gates


def predict_expected_errors(gates: dict[str, Any], predict_frame: pd.DataFrame,
                            expert_predictions: pd.DataFrame,
                            context_columns: list[str]) -> pd.DataFrame:
    context = predict_frame[context_columns].reset_index(drop=True)
    gate_x = make_gate_features(context, expert_predictions.loc[:, list(EXPERTS)].reset_index(drop=True))
    errors = {}
    values = gate_x.to_numpy(dtype=np.float32)
    for expert in EXPERTS:
        pred = np.maximum(np.asarray(gates[expert].predict(values), dtype=float), 0.0)
        if not np.isfinite(pred).all():
            raise ValueError(f"{expert}: predicted errors are non-finite")
        errors[expert] = pred
    return pd.DataFrame(errors, columns=list(EXPERTS))


def tune_v2_inside_outer_training(
    outer_train: pd.DataFrame, cap: int, inner_folds: int, gate_folds: int,
    seed: int, subset: str, outer_fold: int, context_columns: list[str],
    candidates: list[dict[str, float]],
) -> tuple[dict[str, float], pd.DataFrame]:
    """Select V2 combiner settings using only grouped held-out engines within outer train.

    For each gate-selection fold H:
      - all gate OOF predictions are generated only inside G=outer_train\\H;
      - gates and static weights are fitted only on G's OOF predictions;
      - experts are refit on G and predict H;
      - each candidate is scored on H.
    """
    groups = outer_train.engine_id.to_numpy(dtype=int)
    if outer_train.engine_id.nunique() < gate_folds:
        raise ValueError(f"{subset}/outer{outer_fold}: not enough engines for gate selection")
    candidate_predictions: dict[int, list[pd.DataFrame]] = {i: [] for i in range(len(candidates))}
    cv = GroupKFold(n_splits=gate_folds)
    for gate_fold, (fit_idx, held_idx) in enumerate(cv.split(outer_train, groups=groups), start=1):
        gate_fit = outer_train.iloc[fit_idx].sort_values(["engine_id", "cycle"], kind="stable").reset_index(drop=True)
        gate_held = outer_train.iloc[held_idx].sort_values(["engine_id", "cycle"], kind="stable").reset_index(drop=True)
        assert_disjoint_engines(gate_fit.engine_id, gate_held.engine_id,
                                f"{subset}/outer{outer_fold}/parameter-fold{gate_fold}")
        # Crucial: fit-gate meta examples are generated within gate_fit, never using gate_held engines.
        oof_fit = generate_oof_experts(
            gate_fit, cap, inner_folds, seed + outer_fold * 10000 + gate_fold * 100,
            f"{subset}/outer{outer_fold}/parameter-fold{gate_fold}",
        )
        gates = fit_gates_from_oof(
            gate_fit, oof_fit, context_columns,
            seed + outer_fold * 10000 + gate_fold * 1000,
        )
        static_weights = static_inverse_mae_weights(engine_macro_mae_by_expert(oof_fit))
        held_experts = fit_experts_predict(
            gate_fit, gate_held, cap,
            seed + outer_fold * 10000 + gate_fold * 1000 + 500,
        )
        expected = predict_expected_errors(gates, gate_held, held_experts, context_columns)
        y = capped_target(gate_held, cap)
        keys = gate_held[["engine_id", "cycle"]].copy()
        for candidate_id, params in enumerate(candidates):
            blended, _, _ = blend_v2(
                held_experts, expected, static_weights, rul_cap=float(cap),
                error_floor=params["error_floor"], max_weight=params["max_weight"],
                shrinkage=params["shrinkage"],
            )
            candidate_predictions[candidate_id].append(pd.DataFrame({
                "engine_id": keys.engine_id.to_numpy(dtype=int),
                "cycle": keys.cycle.to_numpy(dtype=int),
                "y_true": y,
                "prediction": blended,
            }))
        print(f"    parameter-selection fold {gate_fold}/{gate_folds}: "
              f"fit engines={gate_fit.engine_id.nunique()}, held engines={gate_held.engine_id.nunique()}",
              flush=True)
        del oof_fit, gates, held_experts, expected
        gc.collect()

    rows = []
    for candidate_id, params in enumerate(candidates):
        cv_predictions = pd.concat(candidate_predictions[candidate_id], ignore_index=True)
        if cv_predictions.duplicated(["engine_id", "cycle"]).any():
            raise AssertionError("V2 parameter selection generated duplicate held-out engine/cycle rows")
        score = engine_macro_metrics(
            cv_predictions.engine_id, cv_predictions.y_true, cv_predictions.prediction
        )
        rows.append({"candidate_id": candidate_id, **params, **score})
    table = pd.DataFrame(rows).sort_values(
        ["engine_macro_rmse", "engine_macro_mae", "error_floor", "max_weight", "shrinkage"],
        kind="stable",
    ).reset_index(drop=True)
    best = {key: float(table.loc[0, key]) for key in ("error_floor", "max_weight", "shrinkage")}
    return best, table


def grouped_bootstrap_rmse_diff(frame: pd.DataFrame, y_col: str, pred_a: str, pred_b: str,
                                reps: int, seed: int) -> dict[str, float]:
    """Paired engine-block bootstrap of RMSE(pred_b)-RMSE(pred_a); negative favors B."""
    if reps < 1:
        raise ValueError("bootstrap reps must be positive")
    engines = np.asarray(sorted(frame.engine_id.astype(int).unique()), dtype=int)
    if len(engines) < 2:
        raise ValueError("at least two engines are required for bootstrap")
    blocks = {int(e): frame.loc[frame.engine_id.astype(int) == int(e)] for e in engines}
    rng = np.random.default_rng(seed)
    diffs = np.empty(reps, dtype=float)
    for i in range(reps):
        chosen = rng.choice(engines, size=len(engines), replace=True)
        y_parts, a_parts, b_parts = [], [], []
        for engine in chosen:
            block = blocks[int(engine)]
            y_parts.append(block[y_col].to_numpy(dtype=float))
            a_parts.append(block[pred_a].to_numpy(dtype=float))
            b_parts.append(block[pred_b].to_numpy(dtype=float))
        y = np.concatenate(y_parts)
        a = np.concatenate(a_parts)
        b = np.concatenate(b_parts)
        diffs[i] = np.sqrt(np.mean((b-y)**2)) - np.sqrt(np.mean((a-y)**2))
    return {
        "median_diff": float(np.median(diffs)),
        "ci_low": float(np.quantile(diffs, 0.025)),
        "ci_high": float(np.quantile(diffs, 0.975)),
        "reps": int(reps),
        "seed": int(seed),
    }


def run_subset(subset: str, args: argparse.Namespace, candidates: list[dict[str, float]]):
    path = args.features_dir / subset / "train_features.parquet"
    if not path.is_file():
        raise FileNotFoundError(f"Missing Phase 4 training features: {path}. Run Phase 4 first.")
    # Only this training feature file is opened. Never load a test feature or official RUL file here.
    frame = pd.read_parquet(path).sort_values(["engine_id", "cycle"], kind="stable").reset_index(drop=True)
    validate_training_frame(frame, subset, args.outer_folds, args.inner_folds, args.gate_folds)
    context_columns = select_feature_columns(frame, 30)
    outer = GroupKFold(n_splits=args.outer_folds)
    groups = frame.engine_id.to_numpy(dtype=int)
    prediction_frames, selection_frames, fold_metadata = [], [], []

    for outer_fold, (fit_idx, held_idx) in enumerate(outer.split(frame, groups=groups), start=1):
        outer_train = frame.iloc[fit_idx].sort_values(["engine_id", "cycle"], kind="stable").reset_index(drop=True)
        outer_held = frame.iloc[held_idx].sort_values(["engine_id", "cycle"], kind="stable").reset_index(drop=True)
        assert_disjoint_engines(outer_train.engine_id, outer_held.engine_id, f"{subset}/outer{outer_fold}")
        print(f"\n[{subset}] OUTER FOLD {outer_fold}/{args.outer_folds}: "
              f"train engines={outer_train.engine_id.nunique()}, held engines={outer_held.engine_id.nunique()}",
              flush=True)

        selected, candidate_table = tune_v2_inside_outer_training(
            outer_train, args.rul_cap, args.inner_folds, args.gate_folds,
            args.seed, subset, outer_fold, context_columns, candidates,
        )
        candidate_table = candidate_table.assign(subset=subset, outer_fold=outer_fold,
                                                 selected=(candidate_table.index == 0))
        selection_frames.append(candidate_table)

        # Rebuild full outer-training OOF predictions and gate models using only outer-train engines.
        oof_train = generate_oof_experts(
            outer_train, args.rul_cap, args.inner_folds,
            args.seed + outer_fold * 20000, f"{subset}/outer{outer_fold}/final-gate-fit",
        )
        gates = fit_gates_from_oof(
            outer_train, oof_train, context_columns, args.seed + outer_fold * 30000
        )
        static_weights = static_inverse_mae_weights(engine_macro_mae_by_expert(oof_train))
        held_experts = fit_experts_predict(
            outer_train, outer_held, args.rul_cap, args.seed + outer_fold * 40000
        )
        expected = predict_expected_errors(gates, outer_held, held_experts, context_columns)
        pred_v1, weights_v1 = adaptive_blend(held_experts, expected, error_floor=0.5)
        pred_v2, weights_v2, fallback = blend_v2(
            held_experts, expected, static_weights, rul_cap=float(args.rul_cap),
            error_floor=selected["error_floor"], max_weight=selected["max_weight"],
            shrinkage=selected["shrinkage"],
        )
        equal = held_experts.loc[:, list(EXPERTS)].mean(axis=1).to_numpy(dtype=float)
        static_vec = np.asarray([static_weights[e] for e in EXPERTS], dtype=float)
        static_pred = held_experts.loc[:, list(EXPERTS)].to_numpy(dtype=float) @ static_vec

        out = outer_held[["engine_id", "cycle"]].copy()
        out["subset"] = subset
        out["outer_fold"] = outer_fold
        out["y_true_capped"] = capped_target(outer_held, args.rul_cap)
        for expert in EXPERTS:
            out[expert] = held_experts[expert].to_numpy(dtype=float)
        out["equal_average"] = equal
        out["static_OOF_inverse_MAE"] = static_pred
        out["V1_adaptive_error_gate"] = pred_v1
        out["V2_nested_selected"] = pred_v2
        out["V2_fallback_reason"] = fallback.to_numpy()
        for i, expert in enumerate(EXPERTS):
            out[f"V1_weight_{expert}"] = weights_v1.iloc[:, i].to_numpy()
            out[f"V2_weight_{expert}"] = weights_v2.iloc[:, i].to_numpy()
        prediction_frames.append(out)
        fold_metadata.append({
            "outer_fold": outer_fold,
            "fit_engines": int(outer_train.engine_id.nunique()),
            "held_engines": int(outer_held.engine_id.nunique()),
            "selected_v2_parameters": selected,
            "inner_selection_metric": "engine_macro_rmse (tie-break engine_macro_mae)",
            "v2_fallback_rows": int((fallback != "").sum()),
        })
        print(f"    V2 selected parameters: {selected}; fallback rows={(fallback != '').sum()}",
              flush=True)
        del oof_train, gates, held_experts, expected
        gc.collect()

    predictions = pd.concat(prediction_frames, ignore_index=True)
    if predictions.duplicated(["engine_id", "cycle"]).any():
        raise AssertionError(f"{subset}: duplicate outer-held engine/cycle predictions")
    if set(predictions.engine_id.unique()) != set(frame.engine_id.unique()):
        raise AssertionError(f"{subset}: not every training engine was held out exactly once")

    methods = list(EXPERTS) + [
        "equal_average", "static_OOF_inverse_MAE",
        "V1_adaptive_error_gate", "V2_nested_selected",
    ]
    metric_rows = []
    y = predictions.y_true_capped.to_numpy(dtype=float)
    engine_ids = predictions.engine_id.to_numpy(dtype=int)
    for method in methods:
        y_pred = predictions[method].to_numpy(dtype=float)
        if not np.isfinite(y_pred).all():
            raise ValueError(f"{subset}/{method}: predictions are not finite")
        metrics = calculate_metrics(y, y_pred)
        macro = engine_macro_metrics(engine_ids, y, y_pred)
        metric_rows.append({
            "subset": subset, "method": method, "rows": int(len(predictions)),
            "engines": int(predictions.engine_id.nunique()), **metrics, **macro,
        })
    bootstrap = grouped_bootstrap_rmse_diff(
        predictions, "y_true_capped", "V1_adaptive_error_gate", "V2_nested_selected",
        args.bootstrap_reps, args.seed + 70000,
    )
    info = {
        "subset": subset,
        "training_engines": int(frame.engine_id.nunique()),
        "training_rows": int(len(frame)),
        "outer_folds": fold_metadata,
        "v2_minus_v1_rmse_engine_block_bootstrap": bootstrap,
        "official_test_files_loaded": False,
        "status": "EXPLORATORY_TRAINING_ONLY_GROUPED_CV",
    }
    return pd.DataFrame(metric_rows), predictions, pd.concat(selection_frames, ignore_index=True), info


def main() -> int:
    args = parse_args()
    if args.rul_cap <= 0:
        raise SystemExit("--rul-cap must be positive")
    if args.outer_folds < 3 or args.inner_folds < 2 or args.gate_folds < 2:
        raise SystemExit("Use at least 3 outer folds, 2 inner folds and 2 gate-selection folds.")
    if args.bootstrap_reps < 1:
        raise SystemExit("--bootstrap-reps must be positive")
    out_dir = args.output_dir if args.output_dir.is_absolute() else ROOT / args.output_dir
    names = ["nested_cv_metrics.csv", "nested_cv_predictions.csv",
             "nested_cv_metadata.json", "nested_cv_v2_parameter_selection.csv",
             "nested_cv_summary.md"]
    if any((out_dir / n).exists() for n in names) and not args.overwrite:
        raise SystemExit(f"Output exists at {out_dir}. Choose a new --output-dir or pass --overwrite.")
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    candidate_list = candidate_grid()
    all_metrics, all_predictions, all_selection, all_info = [], [], [], []
    for subset in args.subsets:
        metrics, predictions, selection, info = run_subset(subset, args, candidate_list)
        all_metrics.append(metrics)
        all_predictions.append(predictions)
        all_selection.append(selection)
        all_info.append(info)
        v1 = metrics.loc[metrics.method == "V1_adaptive_error_gate", "rmse"].iloc[0]
        v2 = metrics.loc[metrics.method == "V2_nested_selected", "rmse"].iloc[0]
        print(f"[{subset}] outer OOF RMSE: V1={v1:.4f}; nested-selected V2={v2:.4f}", flush=True)

    metrics = pd.concat(all_metrics, ignore_index=True)
    predictions = pd.concat(all_predictions, ignore_index=True)
    selection = pd.concat(all_selection, ignore_index=True)
    metrics.to_csv(out_dir / "nested_cv_metrics.csv", index=False)
    predictions.to_csv(out_dir / "nested_cv_predictions.csv", index=False)
    selection.to_csv(out_dir / "nested_cv_v2_parameter_selection.csv", index=False)
    metadata = {
        "phase": 9,
        "status": "EXPLORATORY_TRAINING_ONLY_GROUPED_CV",
        "input": "data/features/phase4/<subset>/train_features.parquet only",
        "official_test_files_loaded": False,
        "official_test_rul_labels_loaded": False,
        "rul_cap": args.rul_cap,
        "seed": args.seed,
        "outer_folds": args.outer_folds,
        "inner_oof_folds": args.inner_folds,
        "gate_selection_folds": args.gate_folds,
        "v2_candidates": candidate_list,
        "selection_metric": "engine_macro_rmse, tie-break engine_macro_mae, inside outer-training data only",
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "limitations": [
            "This is training-only grouped cross-validation, not official test performance.",
            "The team has previously inspected the Phase 6 validation cohort and earlier V2 experiments; this resampling estimate is stronger split discipline but not an untouched independent confirmation.",
            "For every outer fold, selected engines are excluded from expert fitting, gate fitting, and V2 parameter selection.",
            "RUL cap 125 remains provisional pending the original Phase 1 research protocol review.",
        ],
        "subsets": all_info,
    }
    (out_dir / "nested_cv_metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    lines = [
        "# Phase 9 — Grouped nested validation for adaptive ensemble V2", "",
        "- **Status:** exploratory training-only grouped validation; official test files and labels were not loaded.",
        f"- **RUL cap:** {args.rul_cap} (provisional pending research protocol closure).",
        f"- **Outer folds:** {args.outer_folds}; **inner OOF folds:** {args.inner_folds}; **V2-selection folds:** {args.gate_folds}.",
        "- **Selection:** V2 settings are chosen inside each outer-training fold using engine-macro RMSE, with engine-macro MAE as tie-breaker.",
        "- **Methods:** four experts, equal average, static OOF weighting, V1 adaptive gate, and V2 with fold-specific selected settings.",
        "",
        "## Aggregate outer-fold results", "",
        "| Subset | Method | RMSE | MAE | NASA mean | Engine-macro RMSE | Engine-macro MAE |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for r in metrics.sort_values(["subset", "method"]).itertuples(index=False):
        lines.append(f"| {r.subset} | {r.method} | {r.rmse:.4f} | {r.mae:.4f} | {r.nasa_score_mean:.4f} | {r.engine_macro_rmse:.4f} | {r.engine_macro_mae:.4f} |")
    lines += ["", "## V2 minus V1 paired engine-bootstrap RMSE difference", "",
              "| Subset | Median difference | 95% low | 95% high |", "|---|---:|---:|---:|"]
    for info in all_info:
        b = info["v2_minus_v1_rmse_engine_block_bootstrap"]
        lines.append(f"| {info['subset']} | {b['median_diff']:.5f} | {b['ci_low']:.5f} | {b['ci_high']:.5f} |")
    lines += [
        "", "## Interpretation", "",
        "Negative V2-minus-V1 RMSE favors V2. Do not promote V2 solely because some folds improve; compare all four subsets, the strongest individual expert, simple averaging, MAE and NASA score as well.",
        "",
        "The run uses only training-feature parquet files. It does not read Phase 8 official test labels. Because earlier V2 comparisons were already reviewed, results remain exploratory and should not be described as an untouched independent test.",
        "",
        "Machine-readable outputs are local/ignored under `results/phase9/nested_validation/`.",
    ]
    (out_dir / "nested_cv_summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\nPHASE 9 GROUPED NESTED VALIDATION COMPLETE (EXPLORATORY; NO OFFICIAL TEST DATA LOADED)")
    print(f"Outputs: {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
