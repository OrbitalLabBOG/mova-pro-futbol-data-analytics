"""Contract, causality, and integration tests for MOVA FPL v2.0.0 models."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from mova_fpl.analytics.market import (
    MarketDixonColesPointsModel,
    infer_dixon_coles_lambdas,
    power_devig,
)
from mova_fpl.analytics.model_training import fit_candidate_models
from mova_fpl.analytics.projection import projection_signature
from mova_fpl.engine.projection import fixture_horizon_projection, points_projection
from mova_fpl.models.minutes_v2 import (
    FEATURES_V2,
    MinutesModelV2,
    apply_squad_conservation,
    build_v2_features,
)
from mova_fpl.models.points import COMPONENTES
from mova_fpl.models.points_v2 import PointsModelV2
from mova_fpl.models.registry import load


def _synthetic_panel(seasons=("2023-24", "2024-25", "2025-26"), n_gws=8) -> pd.DataFrame:
    """Build a realistic multi-season, 2-team panel (15 players/team) for fast unit tests."""
    rng = np.random.default_rng(7)
    rows = []
    teams = [("Arsenal", 1), ("Brentford", 2)]
    positions = ["GKP", "GKP", "DEF", "DEF", "DEF", "DEF", "DEF",
                 "MID", "MID", "MID", "MID", "MID", "FWD", "FWD", "FWD"]
    fixture_id = 1
    for s_idx, season in enumerate(seasons):
        for gw in range(1, n_gws + 1):
            hg = int(rng.poisson(1.6))
            ag = int(rng.poisson(1.1))
            for t_idx, (team, tid) in enumerate(teams):
                opp_name, opp_id = teams[1 - t_idx]
                was_home = 1 if t_idx == 0 else 0
                for p_idx, pos in enumerate(positions):
                    el = t_idx * 100 + p_idx + 1
                    pk = f"{team.lower()}_p{p_idx + 1}"
                    is_starter = p_idx in (0, 2, 3, 4, 5, 7, 8, 9, 10, 12, 13)
                    if is_starter:
                        mins = 90 if rng.random() < 0.85 else (25 if rng.random() < 0.5 else 0)
                    else:
                        mins = 20 if rng.random() < 0.30 else 0
                    xg = float(rng.uniform(0.05, 0.55)) if mins > 0 and pos in ("MID", "FWD") else 0.02
                    xa = float(rng.uniform(0.02, 0.35)) if mins > 0 and pos != "GKP" else 0.0
                    rows.append({
                        "season": season,
                        "gw": gw,
                        "fixture": fixture_id,
                        "element": el,
                        "player_key": pk,
                        "name": f"{team} Player {p_idx + 1}",
                        "team": team,
                        "opponent_team": opp_id,
                        "was_home": was_home,
                        "position": pos,
                        "value": int(95 - p_idx * 3) if is_starter else 45,
                        "minutes": mins,
                        "starts": 1 if mins >= 60 else 0,
                        "goals_scored": int(rng.poisson(xg)) if mins > 0 else 0,
                        "assists": int(rng.poisson(xa)) if mins > 0 else 0,
                        "expected_goals": xg if mins > 0 else 0.0,
                        "expected_assists": xa if mins > 0 else 0.0,
                        "defensive_contribution": int(rng.poisson(9 if pos == "DEF" else 5)) if mins >= 60 else 0,
                        "bps": int(rng.integers(12, 35)) if mins >= 60 else (6 if mins > 0 else 0),
                        "bonus": 0,
                        "yellow_cards": 1 if (mins > 0 and rng.random() < 0.12) else 0,
                        "red_cards": 0,
                        "saves": int(rng.poisson(3)) if (pos == "GKP" and mins >= 60) else 0,
                        "penalties_saved": 0,
                        "own_goals": 0,
                        "team_h_score": hg,
                        "team_a_score": ag,
                        "total_points": 2 if mins >= 60 else (1 if mins > 0 else 0),
                    })
            fixture_id += 1
    return pd.DataFrame(rows)


def test_minutes_v2_features_strictly_causal():
    panel = _synthetic_panel(seasons=("2024-25", "2025-26"), n_gws=6)
    base_built = build_v2_features(panel)

    # Mutate GW6 minutes & starts drastically: GW1..GW5 features must remain identical
    mutated = panel.copy()
    mutated.loc[(mutated["season"] == "2025-26") & (mutated["gw"] == 6), "minutes"] = 0
    mutated.loc[(mutated["season"] == "2025-26") & (mutated["gw"] == 6), "starts"] = 0
    mut_built = build_v2_features(mutated)

    earlier = (base_built["season"] == "2025-26") & (base_built["gw"] < 6)
    pd.testing.assert_frame_equal(
        base_built.loc[earlier, FEATURES_V2].reset_index(drop=True),
        mut_built.loc[earlier, FEATURES_V2].reset_index(drop=True),
    )


def test_squad_conservation_reallocates_injured_minutes():
    # 15 players on one team; 2 starters zeroed out as injured -> healthy teammates absorb mass
    df = pd.DataFrame({
        "season": ["2026-27"] * 15,
        "gw": [12] * 15,
        "team": ["Arsenal"] * 15,
        "fixture": [101] * 15,
    })
    proba = np.zeros((15, 3), dtype=float)
    # 2 injured starters (pinned at 0)
    proba[:2] = [1.0, 0.0, 0.0]
    # 9 healthy starters
    proba[2:11] = [0.10, 0.15, 0.75]
    # 4 healthy subs
    proba[11:] = [0.40, 0.40, 0.20]

    before_p60_sum = proba[:, 2].sum()
    reconciled = apply_squad_conservation(df, proba, target_play=15.0, target_60=10.2, eta=0.90)

    assert np.allclose(reconciled.sum(axis=1), 1.0)
    assert np.all((reconciled >= 0.0) & (reconciled <= 1.0))
    # Injured players stay at 0
    assert np.allclose(reconciled[:2, 1:], 0.0)
    # Healthy teammates absorb probability mass toward target_60=10.2
    assert reconciled[:, 2].sum() > before_p60_sum + 1.0


def test_dixon_coles_and_market_v2_two_sided_adjustment():
    p = power_devig([1.45, 4.60, 7.20])
    assert pytest.approx(float(p.sum()), abs=1e-6) == 1.0
    lh, la, cs_h, cs_a, rmse = infer_dixon_coles_lambdas(p, 0.58, rho=-0.10)
    assert lh > la
    assert cs_h > cs_a
    assert rmse < 0.02

    panel = _synthetic_panel(seasons=("2024-25", "2025-26"), n_gws=6)
    pts = PointsModelV2().fit(panel)
    history = panel[panel["gw"] < 6]
    roster = panel[(panel["season"] == "2025-26") & (panel["gw"] == 6)].copy()
    proba = np.tile([0.1, 0.1, 0.8], (len(roster), 1))

    from mova_fpl.rules import get as get_rules
    scoring = get_rules("2025-26").SCORING
    equipos = {1: "Arsenal", 2: "Brentford"}
    base_out = pts.project(history, roster, proba, scoring, scoring.defcon_thresholds, equipos=equipos)

    fid = int(roster["fixture"].iloc[0])
    mkt = MarketDixonColesPointsModel(
        pts,
        [{"fixture": fid, "lambda_home": 2.8, "lambda_away": 0.5, "p_cs_home": 0.62, "p_cs_away": 0.06}],
    )
    mkt_out = mkt.project(history, roster, proba, scoring, scoring.defcon_thresholds, equipos=equipos)

    # Home team (Arsenal) should gain both goal points AND clean-sheet points vs base!
    home_mask = roster["was_home"].to_numpy() == 1
    assert mkt_out.loc[home_mask, "pts_goles"].sum() > base_out.loc[home_mask, "pts_goles"].sum()
    assert mkt_out.loc[home_mask, "pts_cs"].sum() > base_out.loc[home_mask, "pts_cs"].sum()


def test_fit_candidate_v2_and_projection_end_to_end(tmp_path: Path):
    panel = _synthetic_panel(seasons=("2023-24", "2024-25", "2025-26"), n_gws=6)
    records = fit_candidate_models(
        panel,
        version="2.0.0",
        holdout="2025-26",
        artifact_root=tmp_path,
        architecture="v2",
    )
    assert records["minutes"]["version"] == "2.0.0"
    assert records["points"]["version"] == "2.0.0"
    assert (tmp_path / "minutes" / "minutes-2.0.0.joblib").is_file()
    assert (tmp_path / "points" / "points-2.0.0.joblib").is_file()

    # Load back via joblib and run both points_projection and fixture_horizon_projection
    import joblib
    models = {
        "minutes": joblib.load(tmp_path / "minutes" / "minutes-2.0.0.joblib"),
        "points": joblib.load(tmp_path / "points" / "points-2.0.0.joblib"),
    }
    history = panel[panel["gw"] < 6]
    roster = panel[(panel["season"] == "2025-26") & (panel["gw"] == 6)].copy()
    disp = np.ones(len(roster), dtype=float)
    disp[0] = 0.0  # injured player

    xp, detail = points_projection(
        history, roster, models, "2025-26", con_desglose=True,
        equipos={1: "Arsenal", 2: "Brentford"}, disponibilidad=disp,
    )
    assert len(xp) == len(roster)
    assert np.all(np.isfinite(xp))
    assert np.allclose(detail[list(COMPONENTES)].sum(axis=1), detail["xp"], atol=1e-9)
    assert (detail["xp_sd"] >= 0.0).all()
    assert detail["p_juega"].iloc[0] == pytest.approx(0.0, abs=1e-6)

    # Multi-GW fixture horizon projection
    schedule = pd.DataFrame([
        {"gw": 6, "fixture": 1001, "team": "Arsenal", "opponent_team": 2, "was_home": 1},
        {"gw": 6, "fixture": 1001, "team": "Brentford", "opponent_team": 1, "was_home": 0},
        {"gw": 7, "fixture": 1002, "team": "Arsenal", "opponent_team": 2, "was_home": 0},
        {"gw": 7, "fixture": 1002, "team": "Brentford", "opponent_team": 1, "was_home": 1},
    ])
    horizon = fixture_horizon_projection(
        history=history, roster=roster, modelos=models, season="2025-26",
        gw=6, horizon=2, schedule=schedule, disponibilidad=disp,
    )
    assert set(horizon.horizon_xp.keys()) == {6, 7}
    assert len(horizon.horizon_xp[6]) == len(roster)
    assert "p_juega" in horizon.current_detail.columns
    assert "p_60" in horizon.current_detail.columns
    assert "pts_goles" in horizon.current_detail.columns

    # Signature check: 2.0.0 uses two-sided Dixon-Coles (M1e: 0.25 / 0.50), 1.1.0 stays unchanged
    sig_v2 = projection_signature("2.0.0", "2.0.0", market=True)
    sig_v1 = projection_signature("1.1.0", "1.1.0", market=True)
    assert sig_v2["versions"]["market_model"] == "dixon_coles_two_sided"
    assert sig_v2["versions"]["market_weight_att"] == pytest.approx(0.25)
    assert sig_v2["versions"]["market_weight_def"] == pytest.approx(0.50)
    assert sig_v1["versions"]["market_weight"] == 0.95


def test_squad_conservation_splits_gk_and_outfield_pools():
    # 2 GKs (starter at 75% yellow flag -> p60=0.72, backup at p60=0.01) + 14 outfielders
    positions = ["GKP", "GKP"] + ["DEF"] * 5 + ["MID"] * 6 + ["FWD"] * 3
    df = pd.DataFrame({
        "season": ["2026-27"] * len(positions),
        "gw": [14] * len(positions),
        "team": ["Arsenal"] * len(positions),
        "fixture": [140] * len(positions),
        "position": positions,
    })
    proba = np.zeros((len(positions), 3), dtype=float)
    proba[0] = [0.25, 0.03, 0.72]   # flagged starter GK
    proba[1] = [0.985, 0.005, 0.01] # backup GK
    proba[2] = [1.0, 0.0, 0.0]      # injured defender (0%)
    proba[3:12] = [0.10, 0.12, 0.78]
    proba[12:] = [0.45, 0.35, 0.20]

    reconciled = apply_squad_conservation(df, proba, target_play=15.06, target_60=10.30, eta=1.0)
    assert np.allclose(reconciled.sum(axis=1), 1.0)
    assert np.allclose(reconciled[2, 1:], 0.0)
    # GK pool conserves ~1.01 play / ~0.99 p60 (backup GK absorbs mass from flagged #1)
    assert reconciled[:2, 2].sum() == pytest.approx(0.99, abs=0.03)
    assert (reconciled[:2, 1] + reconciled[:2, 2]).sum() == pytest.approx(1.01, abs=0.03)
    assert reconciled[1, 2] > proba[1, 2] * 3.0
    # Outfield pool conserves independently (~9.31 p60)
    assert reconciled[2:, 2].sum() == pytest.approx(10.30 - 0.99, abs=0.10)


def test_build_context_supports_alt_totals_line_3_5():
    from mova_fpl.analytics.market import build_context

    fixtures = [{
        "fixture": 149,
        "home_team": "Man City",
        "away_team": "Chelsea",
        "kickoff_time": "2026-12-12T17:30:00Z",
    }]
    odds_rows = [
        {"provider_event_id": "ev1", "commence_time": "2026-12-12T17:30:00Z",
         "home_team": "Manchester City", "away_team": "Chelsea",
         "bookmaker_key": "pinnacle", "market_key": "h2h", "outcome_name": "Manchester City", "price": 1.65, "point": None},
        {"provider_event_id": "ev1", "commence_time": "2026-12-12T17:30:00Z",
         "home_team": "Manchester City", "away_team": "Chelsea",
         "bookmaker_key": "pinnacle", "market_key": "h2h", "outcome_name": "Draw", "price": 4.20, "point": None},
        {"provider_event_id": "ev1", "commence_time": "2026-12-12T17:30:00Z",
         "home_team": "Manchester City", "away_team": "Chelsea",
         "bookmaker_key": "pinnacle", "market_key": "h2h", "outcome_name": "Chelsea", "price": 5.00, "point": None},
        {"provider_event_id": "ev1", "commence_time": "2026-12-12T17:30:00Z",
         "home_team": "Manchester City", "away_team": "Chelsea",
         "bookmaker_key": "pinnacle", "market_key": "totals", "outcome_name": "Over", "price": 2.05, "point": 3.5},
        {"provider_event_id": "ev1", "commence_time": "2026-12-12T17:30:00Z",
         "home_team": "Manchester City", "away_team": "Chelsea",
         "bookmaker_key": "pinnacle", "market_key": "totals", "outcome_name": "Under", "price": 1.85, "point": 3.5},
    ]
    ctx, qual = build_context(fixtures, odds_rows)
    assert len(ctx) == 1
    assert qual["coverage_ratio"] == 1.0
    assert ctx[0]["lambda_home"] > ctx[0]["lambda_away"]
    assert ctx[0]["lambda_home"] + ctx[0]["lambda_away"] > 3.0


def test_minutes_v2_congestion_features_strictly_causal():
    panel = _synthetic_panel(seasons=("2025-26",), n_gws=5)
    # Give GW3 a short 3-day turnaround from GW2, others 7 days
    ko_map = {
        1: "2025-08-16T14:00:00Z",
        2: "2025-08-23T14:00:00Z",
        3: "2025-08-26T19:45:00Z",
        4: "2025-09-02T14:00:00Z",
        5: "2025-09-09T14:00:00Z",
    }
    panel["kickoff_time"] = panel["gw"].map(ko_map)
    built = build_v2_features(panel)

    gw3 = built[built["gw"] == 3]
    gw4 = built[built["gw"] == 4]
    assert (gw3["short_turnaround"] == 1.0).all()
    assert (gw4["short_turnaround"] == 0.0).all()
    assert (gw3["team_rest_days"] < 4.0).all()

    # Mutating GW5 minutes must not change GW1..GW4 congestion/EWMA features
    mut = panel.copy()
    mut.loc[mut["gw"] == 5, "minutes"] = 0
    mut.loc[mut["gw"] == 5, "starts"] = 0
    built_mut = build_v2_features(mut)
    cols = ["team_rest_days", "short_turnaround", "congested_3g", "cs_min_last2", "fatigue_x_short", "ewma_min_045"]
    pd.testing.assert_frame_equal(
        built.loc[built["gw"] < 5, cols].reset_index(drop=True),
        built_mut.loc[built_mut["gw"] < 5, cols].reset_index(drop=True),
    )


def test_negbin_conceded_overdispersion_and_poisson_limit():
    from mova_fpl.models.cleansheet import esperanza_division
    from mova_fpl.models.points_v2 import esperanza_division_nb

    lam = np.array([0.8, 1.4, 2.2])
    pois = esperanza_division(lam, 2)
    nb8 = esperanza_division_nb(lam, 2, alpha=8.0)
    nb_hi = esperanza_division_nb(lam, 2, alpha=1e5)

    # Overdispersion increases E[floor(GA/2)] relative to Poisson
    assert np.all(nb8 > pois)
    # Large alpha converges back to Poisson
    assert np.allclose(nb_hi, pois, atol=1e-3)


def test_model_gate_calibration_and_sliced_bias():
    from mova_fpl.analytics.model_gate import evaluate_candidate_gate, expected_calibration_error, mincer_zarnowitz

    rng = np.random.default_rng(123)
    n = 400
    pred = rng.uniform(0.5, 6.0, size=n)
    actual = pred + rng.normal(0.0, 0.2, size=n)
    mz = mincer_zarnowitz(actual, pred)
    assert 0.95 <= mz["beta"] <= 1.05
    assert abs(mz["alpha"]) < 0.12

    df = pd.DataFrame({
        "gw": np.repeat(np.arange(1, 11), 40),
        "position": np.tile(["GKP", "DEF", "MID", "FWD"], 100),
        "actual": actual,
        "xp_base": pred + 0.08,
        "xp_cand": pred,
        "xp_overconfident": pred * 1.35,
    })
    rep = evaluate_candidate_gate(df, "xp_base", "xp_cand")
    assert rep["passed"] is True
    bad = evaluate_candidate_gate(df, "xp_base", "xp_overconfident")
    assert bad["passed"] is False
    assert bad["checks"]["mz_beta_ok"] is False
    assert expected_calibration_error(np.array([0, 1, 1, 0]), np.array([0.1, 0.9, 0.8, 0.2])) < 0.20


def test_mc_bonus_simulator_deterministic_conserved_and_jensen_convex():
    from mova_fpl.models.points_v2 import simulate_match_bonus_mc

    # 22 starters (11 Home, 11 Away); player 0 is an elite FWD (high exp_g) vs player 1 (low exp_g MID)
    n = 22
    bps90 = np.full(n, 20.0)
    exp_g = np.full(n, 0.08)
    exp_g[0] = 0.85  # elite striker
    exp_a = np.full(n, 0.08)
    p_play = np.full(n, 0.95)
    p60 = np.full(n, 0.90)
    lam_team = np.array([1.8] * 11 + [1.1] * 11)
    lam_opp = np.array([1.1] * 11 + [1.8] * 11)
    pos = np.array(["FWD", "MID", "MID", "MID", "MID", "DEF", "DEF", "DEF", "DEF", "DEF", "GKP"] * 2)
    team = np.array(["Home"] * 11 + ["Away"] * 11)

    b1 = simulate_match_bonus_mc(bps90, exp_g, exp_a, p_play, p60, lam_team, lam_opp, pos, team, seed=777)
    b2 = simulate_match_bonus_mc(bps90, exp_g, exp_a, p_play, p60, lam_team, lam_opp, pos, team, seed=777)

    # Strictly deterministic
    assert np.allclose(b1, b2)
    # Conserves exact match bonus target (~6.20 pts)
    assert float(b1.sum()) == pytest.approx(6.20, abs=1e-6)
    # High-xG striker wins substantially more bonus than low-xG teammate via Jensen convexity
    assert b1[0] > b1[1] * 3.0
