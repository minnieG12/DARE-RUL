import numpy as np
import pandas as pd
import pytest

from scripts.phase9.run_nested_grouped_validation import (
    assert_disjoint_engines,
    candidate_grid,
    grouped_bootstrap_rmse_diff,
    validate_training_frame,
)


def test_candidate_grid_is_predeclared_and_valid():
    grid = candidate_grid()
    assert len(grid) == 36
    assert all(p["error_floor"] > 0 for p in grid)
    assert all(0.25 <= p["max_weight"] <= 1.0 for p in grid)
    assert all(0.0 <= p["shrinkage"] <= 1.0 for p in grid)


def test_engine_split_checker_accepts_disjoint_groups():
    assert_disjoint_engines([1, 1, 2, 2], [3, 3, 4], "unit-test")


def test_engine_split_checker_rejects_leakage():
    with pytest.raises(AssertionError, match="leakage"):
        assert_disjoint_engines([1, 2, 3], [3, 4], "unit-test")


def test_training_frame_requires_unique_engine_cycle_rows():
    frame = pd.DataFrame({
        "engine_id": [1, 1, 2, 2, 3, 3],
        "cycle": [1, 1, 1, 2, 1, 2],
        "RUL": [2, 2, 2, 1, 2, 1],
    })
    with pytest.raises(ValueError, match="duplicate"):
        validate_training_frame(frame, "FD001", outer_folds=3, inner_folds=2, gate_folds=2)


def test_engine_bootstrap_is_deterministic_and_finite():
    frame = pd.DataFrame({
        "engine_id": np.repeat([1, 2, 3], 3),
        "y": [5, 4, 3, 7, 6, 5, 8, 7, 6],
        "v1": [5.1, 4.1, 3.1, 7.2, 6.2, 5.2, 8.3, 7.3, 6.3],
        "v2": [5.0, 4.0, 3.0, 7.0, 6.0, 5.0, 8.0, 7.0, 6.0],
    })
    a = grouped_bootstrap_rmse_diff(frame, "y", "v1", "v2", 100, 42)
    b = grouped_bootstrap_rmse_diff(frame, "y", "v1", "v2", 100, 42)
    assert a == b
    assert np.isfinite([a["median_diff"], a["ci_low"], a["ci_high"]]).all()
    assert a["ci_low"] <= a["ci_high"]
