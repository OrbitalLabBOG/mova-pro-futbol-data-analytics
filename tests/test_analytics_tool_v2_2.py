"""Tests de PR-A — MOVA Analytics Tool v2.2 (eval gw, market, scout, chips + WindowAssignmentPlanner)."""
from __future__ import annotations

import pandas as pd

from mova_fpl.analytics.eval_gw import evaluate_gw_dual
from mova_fpl.analytics.market import build_market_intel
from mova_fpl.analytics.metrics import COMPONENTS
from mova_fpl.analytics.scout import build_scout_report
from mova_fpl.engine.chip_matrix import build_chips_matrix, plan_window_assignment, solve_window_assignment
from mova_fpl.engine.state import Candidate, State
from mova_fpl.rules import get as get_rules
from mova_fpl.rules.base import Position, Squad, SquadPlayer


def _comp(app: float = 2.0) -> dict:
    return {name: app if name == "pts_aparicion" else 0.0 for name in COMPONENTS}


def test_eval_gw_dual_isolates_model_and_manager_with_single_hit_deduction():
    preds = pd.DataFrame([
        {"element": 1, "player_name": "A", "position": "MID", "team": "LIV", "xp": 5.0, "p_play": 0.95, "p_60": 0.90, "components": _comp(2.0)},
        {"element": 2, "player_name": "B", "position": "FWD", "team": "MCI", "xp": 6.0, "p_play": 0.95, "p_60": 0.90, "components": _comp(2.0)},
        {"element": 3, "player_name": "C", "position": "DEF", "team": "ARS", "xp": 4.0, "p_play": 0.90, "p_60": 0.85, "components": _comp(2.0)},
    ])
    actual = pd.DataFrame([
        {"element": 1, "total_points": 10, "minutes": 90, "stats": {"total_points": 10, "minutes": 90}},
        {"element": 2, "total_points": 8, "minutes": 90, "stats": {"total_points": 8, "minutes": 90}},
        {"element": 3, "total_points": 1, "minutes": 20, "stats": {"total_points": 1, "minutes": 20}},
    ])
    picks_prev = [
        {"element": 3, "position": 1, "multiplier": 1, "is_captain": False, "is_vice_captain": False},
        {"element": 2, "position": 2, "multiplier": 2, "is_captain": True, "is_vice_captain": False},
    ]
    picks_curr = [
        {"element": 1, "position": 1, "multiplier": 1, "is_captain": False, "is_vice_captain": False},
        {"element": 2, "position": 2, "multiplier": 2, "is_captain": True, "is_vice_captain": False},
    ]
    out = evaluate_gw_dual(
        season="2026-27", gw=13,
        batch={"batch_id": "b1", "model_versions": {"minutes": "2.0.0", "points": "2.0.0"}, "cutoff_at": "2026-12-01T18:30:00Z"},
        predictions=preds, actual=actual, data_checked=True, reference_metrics=[],
        picks_current=picks_curr, picks_prev=picks_prev,
        names_by_el={1: "Wirtz", 2: "Haaland", 3: "Rice"},
        entry_history={"points": 26, "event_transfers_cost": 4},
        active_chip=None, decision_note={"note_id": "note_13"},
    )
    assert out["schema"] == "mova-eval-gw-v1"
    assert out["model_calibration"]["status"] == "ok"
    # Element 3 played 20m with p_60=0.85 -> minutes_shock
    neg = out["model_calibration"]["top_surprises"]["negative"]
    assert neg[0]["element"] == 3 and neg[0]["classification"] == "minutes_shock"
    # Manager audit: Wirtz (10) - Rice (1) = +9 gross/eff, minus 4 hit ONCE = +5 net
    tl = out["manager_audit"]["transfers_ledger"]
    assert tl["gross_player_delta"] == 9
    assert tl["hits_cost"] == 4
    assert tl["net_delta_after_hits"] == 5
    assert out["manager_audit"]["official_net_points"] == 22


def test_eval_gw_dual_handles_missing_sealed_projection_without_blocking_manager():
    actual = pd.DataFrame([{"element": 1, "total_points": 10, "minutes": 90, "stats": {"total_points": 10, "minutes": 90}}])
    picks = [{"element": 1, "position": 1, "multiplier": 2, "is_captain": True, "is_vice_captain": False}]
    out = evaluate_gw_dual(
        season="2026-27", gw=13, batch=None, predictions=pd.DataFrame(), actual=actual,
        data_checked=True, reference_metrics=[], picks_current=picks, picks_prev=[],
        names_by_el={1: "Wirtz"}, entry_history={"points": 20, "event_transfers_cost": 0},
    )
    assert out["model_calibration"]["status"] == "missing_sealed_projection"
    assert out["manager_audit"]["status"] == "ok"
    assert out["manager_audit"]["official_net_points"] == 20


def test_market_intel_supports_partial_coverage_open_movement_and_v2_divergence():
    fixtures = [
        {"fixture": 101, "kickoff_time": "2026-12-05T15:00:00Z", "home_team": "Leeds United", "away_team": "Ipswich Town"},
        {"fixture": 102, "kickoff_time": "2026-12-05T15:00:00Z", "home_team": "Arsenal", "away_team": "Tottenham Hotspur"},
    ]
    latest_rows, open_rows = [], []
    for b in range(6):
        base = {"provider_event_id": "ev_lee", "commence_time": "2026-12-05T15:00:00Z",
                "home_team": "Leeds", "away_team": "Ipswich Town", "bookmaker_key": f"b{b}"}
        latest_rows.extend([
            {**base, "market_key": "h2h", "outcome_name": "Leeds United", "price": 1.65, "point": None},
            {**base, "market_key": "h2h", "outcome_name": "Draw", "price": 4.0, "point": None},
            {**base, "market_key": "h2h", "outcome_name": "Ipswich Town", "price": 5.2, "point": None},
            {**base, "market_key": "totals", "outcome_name": "Over", "price": 1.95, "point": 2.5},
            {**base, "market_key": "totals", "outcome_name": "Under", "price": 1.90, "point": 2.5},
        ])
        open_rows.extend([
            {**base, "market_key": "h2h", "outcome_name": "Leeds United", "price": 1.90, "point": None},
            {**base, "market_key": "h2h", "outcome_name": "Draw", "price": 3.6, "point": None},
            {**base, "market_key": "h2h", "outcome_name": "Ipswich Town", "price": 4.2, "point": None},
            {**base, "market_key": "totals", "outcome_name": "Over", "price": 1.95, "point": 2.5},
            {**base, "market_key": "totals", "outcome_name": "Under", "price": 1.90, "point": 2.5},
        ])
    intel = build_market_intel(
        fixtures, latest_rows, open_odds_rows=open_rows,
        model_lambdas={101: {"lam_h_v2": 1.30, "lam_a_v2": 1.30, "p_cs_h_v2": 0.28, "p_cs_a_v2": 0.28}},
        gw=14,
    )
    assert intel["schema"] == "mova-market-intel-v1"
    assert intel["coverage"]["fixtures_total"] == 2
    assert intel["coverage"]["eligible_fixtures"] == 1
    assert len(intel["coverage"]["ineligible_fixtures"]) == 1
    fx = intel["fixtures"][0]
    assert fx["fixture"] == 101
    assert fx["lam_h_mkt"] > fx["lam_a_mkt"]
    assert fx["delta_lam_h_open_to_latest"] > 0  # Leeds shortened from 1.90 -> 1.65
    assert fx["divergence_flag"] is True


def test_scout_report_applies_selling_price_budget_and_role_telemetry():
    boot = {
        "teams": [{"id": 1, "short_name": "COV"}, {"id": 2, "short_name": "BRE"}, {"id": 3, "short_name": "MCI"}],
        "elements": [
            {"id": 183, "web_name": "Rudoni", "team": 1, "element_type": 3, "now_cost": 50, "status": "a", "selected_by_percent": "3.0"},
            {"id": 98, "web_name": "Janelt", "team": 2, "element_type": 3, "now_cost": 50, "status": "a", "selected_by_percent": "1.2"},
            {"id": 999, "web_name": "TooExpensive", "team": 3, "element_type": 3, "now_cost": 90, "status": "a", "selected_by_percent": "20.0"},
        ],
    }
    fixtures = [
        {"id": 1, "event": 13, "team_h": 2, "team_a": 3, "kickoff_time": "2026-12-02T20:00:00Z"},
        {"id": 2, "event": 14, "team_h": 2, "team_a": 1, "kickoff_time": "2026-12-05T15:00:00Z"},
    ]
    hxp = {14: {183: 3.0, 98: 4.0, 999: 7.0}, 15: {183: 3.0, 98: 4.2, 999: 7.0}}
    priv = {
        "picks": [{"element": 183, "selling_price": 50}],
        "transfers": {"bank": 2},  # ceiling = £5.2M
    }
    rep = build_scout_report(
        season="2026-27", gw=14, horizon=2, boot=boot, fixtures=fixtures,
        horizon_xp=hxp, private_state=priv, replace_query="Rudoni",
        role_l5={98: {"defcon90": 9.8, "defcon_hit12_rate": 0.4}},
        whoscored_l5={98: {"box_touches_per_match": 1.2, "corners_taken": 5}},
    )
    assert rep["schema"] == "mova-scout-v1"
    assert rep["replaced"]["budget_ceiling"] == 5.2
    ids = [c["element"] for c in rep["candidates"]]
    assert ids == [98]  # 999 filtered out by £5.2M ceiling, 183 excluded as owned
    c = rep["candidates"][0]
    assert c["short_turnaround"] is True  # Dec 2 20:00 -> Dec 5 15:00 = 67h < 96h
    assert c["delta_xp_horizon_vs_replaced"] == 2.2
    assert c["role_l5"]["corners_taken"] == 5


def test_window_assignment_planner_assigns_non_colliding_optimal_gws():
    matrix = {
        "bench_boost": {14: 13.3, 15: 9.0, 16: 12.0, 17: 10.0},
        "triple_captain": {14: 5.5, 15: 6.0, 16: 8.5, 17: 5.9},
        "free_hit": {14: 3.0, 15: 4.0, 16: 5.0, 17: 9.5},
    }
    plan = solve_window_assignment(
        matrix, chips_available=["bench_boost", "triple_captain", "free_hit"], gws=[14, 15, 16, 17],
    )
    assert plan["assignments"]["bench_boost"]["recommended_gw"] == 14
    assert plan["assignments"]["triple_captain"]["recommended_gw"] == 16
    assert plan["assignments"]["free_hit"]["recommended_gw"] == 17
    assert plan["total_expected_gain"] == round(13.3 + 8.5 + 9.5, 2)

    rules = get_rules("2026-27")
    specs = (
        [(1, "GKP", "LEE", 5.0), (2, "GKP", "HUL", 4.5)]
        + [(3, "DEF", "LEE", 5.0), (4, "DEF", "LEE", 4.5), (5, "DEF", "ARS", 6.0),
           (6, "DEF", "LIV", 5.0), (7, "DEF", "BHA", 5.5)]
        + [(8, "MID", "LIV", 7.5), (9, "MID", "BOU", 6.5), (10, "MID", "NFO", 7.5),
           (11, "MID", "COV", 5.0), (12, "MID", "BHA", 5.0)]
        + [(13, "FWD", "MCI", 15.0), (14, "FWD", "BOU", 6.5), (15, "FWD", "AVL", 7.0)]
    )
    cands = tuple(Candidate(element=el, name=f"P{el}", position=Position[pos], team=tm, price=pr, xp=5.0)
                  for el, pos, tm, pr in specs)
    squad = Squad(tuple(SquadPlayer(element=el, position=Position[pos], team=tm, price=pr, purchase_price=pr)
                        for el, pos, tm, pr in specs))
    # GW14 has strong bench (4.5 each), GW15 weak bench (2.0), GW16 Haaland (13) huge TC (9.0)
    hxp = {
        14: {el: (5.5 if el == 13 else 4.8 if el in (1, 3, 4, 12) else 5.0) for el, *_ in specs},
        15: {el: (5.2 if el == 13 else 2.0 if el in (1, 3, 4, 12) else 4.5) for el, *_ in specs},
        16: {el: (9.0 if el == 13 else 2.2 if el in (1, 3, 4, 12) else 4.5) for el, *_ in specs},
    }
    st = State(season="2026-27", gw=14, candidates=cands, squad=squad, free_transfers=2, bank=0.1,
               rules=rules.SQUAD, horizon_xp=hxp, chips=rules.CHIPS, chips_used=())
    verdict = plan_window_assignment(st, hxp)
    assert verdict.chip == "bench_boost"
    assert verdict.evidence["window_plan"]["assignments"]["triple_captain"]["recommended_gw"] == 16


def test_build_chips_matrix_applies_bb_decay_only_and_keeps_tc_undiscounted():
    from types import SimpleNamespace
    from mova_fpl.rules.base import Position

    players = [
        SimpleNamespace(element=1, position=Position.GKP, team="A", price=5.0),
        SimpleNamespace(element=2, position=Position.GKP, team="B", price=4.5),
    ] + [
        SimpleNamespace(element=i, position=Position.DEF, team=f"T{i%5}", price=5.0) for i in range(3, 8)
    ] + [
        SimpleNamespace(element=i, position=Position.MID, team=f"T{i%5}", price=6.0) for i in range(8, 13)
    ] + [
        SimpleNamespace(element=i, position=Position.FWD, team=f"T{i%5}", price=7.0) for i in range(13, 16)
    ]
    cands = tuple(
        SimpleNamespace(element=p.element, name=f"P{p.element}", position=p.position, team=p.team, price=p.price, xp=4.0)
        for p in players
    )
    rules = SimpleNamespace(window_for=lambda g: SimpleNamespace(name="H1", last_gw=19))
    state = SimpleNamespace(
        season="2026-27", gw=15, is_cold_start=False,
        squad=SimpleNamespace(players=tuple(players)),
        candidates=cands, bank=0.0, chips=rules, chips_used=(),
        chips_available=lambda g: ("bench_boost", "triple_captain"),
    )
    # Identical raw xP in GW15 and GW16: TC must stay identical (decay=1.0), BB gets 0.98 in GW16
    xp_same = {p.element: (7.0 if p.element == 13 else (3.0 if p.element in (2, 7, 12, 15) else 5.0)) for p in players}
    mat = build_chips_matrix(state, {15: xp_same, 16: xp_same}, lookahead=2)
    tc15 = mat["opportunity_matrix"]["triple_captain"]["15"]["expected_gain"]
    tc16 = mat["opportunity_matrix"]["triple_captain"]["16"]["expected_gain"]
    bb15 = mat["opportunity_matrix"]["bench_boost"]["15"]["expected_gain"]
    bb16 = mat["opportunity_matrix"]["bench_boost"]["16"]["expected_gain"]
    assert tc15 == tc16 == 7.0
    assert bb15 == 12.0
    assert bb16 == round(12.0 * 0.98, 2)
    assert mat["opportunity_matrix"]["bench_boost"]["16"]["bb_decay"] == 0.98
