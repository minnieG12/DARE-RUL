# Phase 9 — Grouped nested validation protocol for adaptive ensemble V2

## Purpose
The previous V2 run reused the Phase 6 held-out validation cohort, which was already examined in earlier comparisons. This experiment provides stricter engine-grouped, training-only validation of the *selection procedure*. It does not use the Phase 8 official test files or official RUL labels.

## Inputs
Only `data/features/phase4/<FD00x>/train_features.parquet` is loaded. The script does not read `test_features.parquet`, `test_FD00x.txt`, or `RUL_FD00x.txt`.

## Validation design
- **Outer GroupKFold:** outer-held engines are excluded from all base-expert fitting, gate fitting, and V2 parameter selection.
- **Inner OOF experts:** four experts (RF15, HGB15, RF30, HGB30) generate out-of-fold predictions within each fitting partition.
- **Gate selection folds:** each candidate V2 configuration is evaluated on engines held out from the gate-selection fold. For the gate-fit side, OOF experts are generated only within that fitting side; final experts fit only on that side and predict the selection-held engines.
- **V2 parameter grid:** error floor in `{0.5, 1.0, 2.0}`, max expert weight in `{0.5, 0.65, 0.8, 1.0}`, and shrinkage in `{0.0, 0.2, 0.5}`.
- **Selection rule:** lowest engine-macro RMSE, then engine-macro MAE as tie-breaker. Settings are selected separately inside each outer-training fold.
- **Final outer-fold evaluation:** after selection, OOF experts/gates are rebuilt using only the outer training engines, and the selected V2 setting is applied to the outer-held engines.
- **Comparators:** RF15, HGB15, RF30, HGB30, equal average, static OOF inverse-MAE weighting, V1 adaptive error gate, and nested-selected V2.
- **Uncertainty:** paired engine-block bootstrap of `RMSE(V2)-RMSE(V1)` on the pooled outer-held predictions.

## Important interpretation
This is more disciplined than scoring V2 on the same gate-fit rows, but the project team has already inspected the Phase 6 validation cohort and earlier V2 results. Historical human exposure cannot be undone. The results are therefore an exploratory internal estimate, not an untouched independent confirmation. The original Phase 1 research review and protocol decision are still required.

## Outputs (local/ignored)
`results/phase9/nested_validation/`:
- `nested_cv_metrics.csv`
- `nested_cv_predictions.csv`
- `nested_cv_v2_parameter_selection.csv`
- `nested_cv_metadata.json`
- `nested_cv_summary.md`

Do not use Phase 8 official test scores to tune these settings. Do not use the new summary as proof V2 is superior unless the metrics are consistent, meaningful, and supported across all subsets and relevant baselines.
