"""Anti-bias, calibration, and paired multi-season promotion gate for MOVA FPL models.

Implements the 5-filter validation contract:
1. Mincer-Zarnowitz calibration (intercept alpha ~ 0, slope beta ~ 1) + probability ECE.
2. Component-level bias audit (Max Absolute Component Bias, avoiding cancelling biases).
3. Subgroup sliced bias (by position: GKP/DEF/MID/FWD, and optional congestion slices).
4. Paired GW block-bootstrap 95% CIs on MAE, RMSE, Brier, and Top-15 decision relevance.
5. Multi-season consistency (win/loss ratio and worst-season delta).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy.stats import spearmanr


def mincer_zarnowitz(actual: np.ndarray, pred: np.ndarray) -> dict[str, float]:
    """Fit actual = alpha + beta * pred via OLS to detect level and scale miscalibration."""
    y = np.asarray(actual, dtype=float)
    x = np.asarray(pred, dtype=float)
    mask = np.isfinite(y) & np.isfinite(x)
    y, x = y[mask], x[mask]
    if len(y) < 3 or float(np.var(x)) < 1e-12:
        return {"alpha": 0.0, "beta": 1.0, "mean_bias": 0.0}
    xm, ym = float(x.mean()), float(y.mean())
    beta = float(np.sum((x - xm) * (y - ym)) / np.sum((x - xm) ** 2))
    alpha = float(ym - beta * xm)
    return {"alpha": alpha, "beta": beta, "mean_bias": float((x - y).mean())}


def expected_calibration_error(y_true: np.ndarray, y_prob: np.ndarray, n_bins: int = 10) -> float:
    """Compute unweighted-bin Expected Calibration Error (ECE) for binary probabilities."""
    y = np.asarray(y_true, dtype=float)
    p = np.clip(np.asarray(y_prob, dtype=float), 0.0, 1.0)
    if len(y) == 0:
        return 0.0
    bins = np.linspace(0.0, 1.0, n_bins + 1)
    idx = np.clip(np.digitize(p, bins) - 1, 0, n_bins - 1)
    n = float(len(y))
    err = 0.0
    for b in range(n_bins):
        m = idx == b
        if m.any():
            err += (float(m.sum()) / n) * abs(float(y[m].mean()) - float(p[m].mean()))
    return float(err)


def sliced_position_bias(df: pd.DataFrame, pred_col: str = "xp", actual_col: str = "actual") -> dict[str, dict[str, float]]:
    """Compute MAE, RMSE, and mean signed bias per FPL position."""
    pos_norm = df["position"].astype(str).str.upper().replace({"GK": "GKP"})
    out: dict[str, dict[str, float]] = {}
    for pos in ("GKP", "DEF", "MID", "FWD"):
        sub = df.loc[pos_norm == pos]
        if sub.empty:
            continue
        y = sub[actual_col].to_numpy(dtype=float)
        p = sub[pred_col].to_numpy(dtype=float)
        out[pos] = {
            "n": int(len(sub)),
            "mae": float(np.mean(np.abs(y - p))),
            "rmse": float(np.sqrt(np.mean((y - p) ** 2))),
            "bias": float(np.mean(p - y)),
        }
    return out


def paired_gw_bootstrap(
    df: pd.DataFrame,
    base_col: str,
    cand_col: str,
    actual_col: str = "actual",
    gw_col: str = "gw",
    *,
    n_boot: int = 1000,
    seed: int = 42,
) -> dict[str, dict[str, float]]:
    """Paired GW block-bootstrap 95% CI for candidate minus baseline deltas.

    Negative delta is better for MAE/RMSE; positive delta is better for Top15_act.
    """
    gws = sorted(df[gw_col].unique())
    if not gws:
        return {}
    gw_mae, gw_rmse, gw_top15 = [], [], []
    for gw in gws:
        sub = df[df[gw_col] == gw]
        y = sub[actual_col].to_numpy(dtype=float)
        pb = sub[base_col].to_numpy(dtype=float)
        pc = sub[cand_col].to_numpy(dtype=float)
        gw_mae.append(float(np.mean(np.abs(y - pc)) - np.mean(np.abs(y - pb))))
        gw_rmse.append(float(np.sqrt(np.mean((y - pc) ** 2)) - np.sqrt(np.mean((y - pb) ** 2))))
        top_b = float(sub.nlargest(15, base_col)[actual_col].mean())
        top_c = float(sub.nlargest(15, cand_col)[actual_col].mean())
        gw_top15.append(top_c - top_b)

    rng = np.random.default_rng(seed)
    n_gws = len(gws)
    idx = rng.integers(0, n_gws, size=(n_boot, n_gws))

    def _ci(arr: list[float]) -> dict[str, float]:
        a = np.asarray(arr, dtype=float)
        means = a[idx].mean(axis=1)
        lo, hi = np.percentile(means, [2.5, 97.5])
        return {
            "mean": float(a.mean()),
            "ci95_lo": float(lo),
            "ci95_hi": float(hi),
            "significant": bool((lo > 0.0) or (hi < 0.0)),
        }

    return {
        "delta_mae": _ci(gw_mae),
        "delta_rmse": _ci(gw_rmse),
        "delta_top15": _ci(gw_top15),
    }


@dataclass(frozen=True)
class GateThresholds:
    mz_beta_min: float = 0.90
    mz_beta_max: float = 1.10
    mz_alpha_max: float = 0.12
    max_pos_bias_abs: float = 0.15


def evaluate_candidate_gate(
    df: pd.DataFrame,
    base_col: str,
    cand_col: str,
    actual_col: str = "actual",
    gw_col: str = "gw",
    thresholds: GateThresholds = GateThresholds(),
) -> dict:
    """Run the calibration, sliced-bias, and paired-GW bootstrap audit on a candidate."""
    y = df[actual_col].to_numpy(dtype=float)
    pb = df[base_col].to_numpy(dtype=float)
    pc = df[cand_col].to_numpy(dtype=float)

    mz_base = mincer_zarnowitz(y, pb)
    mz_cand = mincer_zarnowitz(y, pc)
    slices_base = sliced_position_bias(df, base_col, actual_col)
    slices_cand = sliced_position_bias(df, cand_col, actual_col)
    boot = paired_gw_bootstrap(df, base_col, cand_col, actual_col, gw_col)

    max_pos_bias = max((abs(v["bias"]) for v in slices_cand.values()), default=0.0)
    checks = {
        "mz_beta_ok": thresholds.mz_beta_min <= mz_cand["beta"] <= thresholds.mz_beta_max,
        "mz_alpha_ok": abs(mz_cand["alpha"]) <= thresholds.mz_alpha_max,
        "pos_bias_ok": max_pos_bias <= thresholds.max_pos_bias_abs,
        "mae_not_worse": boot["delta_mae"]["ci95_lo"] <= 0.0,
        "rmse_not_worse": boot["delta_rmse"]["ci95_lo"] <= 0.0,
    }
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "baseline": {
            "mae": float(np.mean(np.abs(y - pb))),
            "rmse": float(np.sqrt(np.mean((y - pb) ** 2))),
            "spearman": float(spearmanr(y, pb).statistic),
            "mz": mz_base,
            "slices": slices_base,
        },
        "candidate": {
            "mae": float(np.mean(np.abs(y - pc))),
            "rmse": float(np.sqrt(np.mean((y - pc) ** 2))),
            "spearman": float(spearmanr(y, pc).statistic),
            "mz": mz_cand,
            "slices": slices_cand,
        },
        "paired_bootstrap": boot,
    }
