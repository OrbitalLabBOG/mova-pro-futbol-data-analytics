"""Orquestador read-only de las 4 tools analiticas v2.2 (eval gw, market, scout, chips).

Vive en `mova_fpl.analytics` para respetar las fronteras de arquitectura:
- `ops` llama a `analytics.tool_runner` pasando `store` y `db` por inyeccion;
- `analytics` nunca importa `ops` ni `optimizer` directamente.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from mova_fpl.analytics.eval_gw import evaluate_gw_dual
from mova_fpl.analytics.market import build_market_intel
from mova_fpl.analytics.scout import build_scout_report
from mova_fpl.data import live
from mova_fpl.data.private_state import load as load_private_state
from mova_fpl.data.sources import fetch_bootstrap, fetch_team_history, fetch_team_picks
from mova_fpl.data.store import Store
from mova_fpl.engine.chip_matrix import build_chips_matrix
from mova_fpl.engine.projection import fixture_horizon_projection
from mova_fpl.engine.state import Candidate, State
from mova_fpl.models.registry import load as load_model
from mova_fpl.rules import get as get_rules
from mova_fpl.rules.base import Position, Squad, SquadPlayer

HISTORICO_HASTA = "2025-26"
_POS_BY_TYPE = {1: Position.GKP, 2: Position.DEF, 3: Position.MID, 4: Position.FWD}


def _load_local_boot_and_fixtures(store, season: str, now: datetime) -> tuple[dict, list[dict], dict | None]:
    """Lee bootstrap y fixtures local-first desde el ultimo artefacto del collector en PG."""
    art = store.latest_fpl_artifact(season=season, as_of=now)
    if art:
        d = Path(art["artifact_path"])
        bp, fp = d / "bootstrap-static.json", d / "fixtures.json"
        if bp.is_file() and fp.is_file():
            return (
                json.loads(bp.read_text(encoding="utf-8")),
                json.loads(fp.read_text(encoding="utf-8")),
                dict(art),
            )
    boot = json.loads(fetch_bootstrap(retries=2))
    from mova_fpl.data.sources import fetch_fixtures
    fixtures = json.loads(fetch_fixtures(retries=2))
    return boot, fixtures, None


def _build_local_history(store, boot: dict, fixtures: list[dict], season: str, gw: int, now: datetime) -> pd.DataFrame:
    prev = Store().as_of(HISTORICO_HASTA, 39)
    settled_gws = sorted(
        int(e["id"]) for e in boot.get("events", [])
        if int(e["id"]) < int(gw) and e.get("data_checked")
    )
    ev_hist, _ = store.settled_event_history(season, settled_gws, as_of=now) if settled_gws else ({}, {})
    if ev_hist:
        cur, _ = live.closed_history(boot, fixtures, ev_hist, season, int(gw))
        return pd.concat([prev, cur], ignore_index=True)
    return prev


def run_market_tool(
    *, store, season: str, gw: int, min_books: int = 5,
    minutes_version: str = "2.0.0", points_version: str = "2.0.0",
    now: datetime | None = None,
) -> dict:
    current = now or datetime.now(timezone.utc)
    boot, fixtures, art = _load_local_boot_and_fixtures(store, season, current)
    if not art:
        return {
            "schema": "mova-market-intel-v1", "season": season, "gw": int(gw),
            "coverage": {"fixtures_total": 0, "eligible_fixtures": 0, "coverage_ratio": 0.0, "ineligible_fixtures": []},
            "fixtures": [], "note": "sin artefacto fpl_official en Postgres",
        }
    inputs = store.market_intel_inputs(
        fpl_artifact_id=art["artifact_id"], season=season, gw=int(gw), as_of=current,
    )
    # Extraer lambdas de PointsModelV2 para contraste directo mercado vs modelo
    model_lambdas: dict[int, dict] = {}
    try:
        hist = _build_local_history(store, boot, fixtures, season, int(gw), current)
        pts_model = load_model("points", points_version)
        roster = live.roster(boot, fixtures, season, int(gw))
        equipos = live.teams(boot)
        if hasattr(pts_model, "_team_strength_causal"):
            fuerza = pts_model._team_strength_causal(hist, season)
            cs_alpha = float(getattr(pts_model, "cs_alpha", 8.0))
            prom_att = float(getattr(pts_model, "promoted_att", 0.80))
            prom_def = float(getattr(pts_model, "promoted_def", 1.22))
            for idx, r in roster.reset_index(drop=True).iterrows():
                if int(r.get("was_home", 0)) == 1 and pd.notna(r.get("fixture")):
                    fid = int(r["fixture"])
                    if fid not in model_lambdas:
                        t_h = str(r.get("team", ""))
                        opp_raw = r.get("opponent_team")
                        try:
                            t_a = equipos.get(int(opp_raw), str(opp_raw))
                        except (TypeError, ValueError):
                            t_a = str(opp_raw)
                        at_h = fuerza["att"].get(t_h, prom_att if t_h not in fuerza["prev_teams"] else 1.0)
                        df_h = fuerza["def"].get(t_h, prom_def if t_h not in fuerza["prev_teams"] else 1.0)
                        at_a = fuerza["att"].get(t_a, prom_att if t_a not in fuerza["prev_teams"] else 1.0)
                        df_a = fuerza["def"].get(t_a, prom_def if t_a not in fuerza["prev_teams"] else 1.0)
                        lh = max(0.15, fuerza["mean_g"] * at_h * df_a * fuerza["home_f"])
                        la = max(0.15, fuerza["mean_g"] * at_a * df_h * fuerza["away_f"])
                        model_lambdas[fid] = {
                            "lam_h_v2": float(lh),
                            "lam_a_v2": float(la),
                            "p_cs_h_v2": float((1.0 + la / cs_alpha) ** (-cs_alpha)),
                            "p_cs_a_v2": float((1.0 + lh / cs_alpha) ** (-cs_alpha)),
                        }
    except Exception:
        model_lambdas = {}

    return build_market_intel(
        inputs["fixtures"],
        inputs["latest_rows"],
        open_odds_rows=inputs["open_rows"],
        model_lambdas=model_lambdas,
        min_books_h2h=int(min_books),
        min_books_totals=max(2, min(int(min_books), 2)),
        gw=int(gw),
        season=season,
    )


def run_eval_gw_tool(
    *, store, db, season: str, gw: int, team_id: int,
    now: datetime | None = None,
) -> dict:
    current = now or datetime.now(timezone.utc)
    boot, _, _ = _load_local_boot_and_fixtures(store, season, current)
    names_by_el = {int(e["id"]): str(e.get("web_name") or e["id"]) for e in boot.get("elements", [])}

    batch = store.approved_batch_for_gw(season, int(gw))
    preds = store.projection_frame(batch["batch_id"]) if batch else pd.DataFrame()
    actual, _, checked = store.actual_frame(season, int(gw))
    refs = store.reference_metrics(batch, limit=6) if batch else []

    picks_curr, picks_prev, entry_hist, active_chip = [], [], None, None
    try:
        p_doc = json.loads(fetch_team_picks(int(team_id), int(gw)))
        picks_curr = list(p_doc.get("picks") or [])
        entry_hist = p_doc.get("entry_history")
        active_chip = p_doc.get("active_chip")
    except Exception:
        pass
    if int(gw) > 1:
        try:
            prev_doc = json.loads(fetch_team_picks(int(team_id), int(gw) - 1))
            picks_prev = list(prev_doc.get("picks") or [])
        except Exception:
            pass

    decision_note = None
    if db is not None:
        try:
            notes = db.strategy_notes(season=season, gw=int(gw), kinds=("decision",), limit=5)
            decision_note = notes[0] if notes else None
        except Exception:
            pass

    return evaluate_gw_dual(
        season=season, gw=int(gw),
        batch=batch, predictions=preds, actual=actual, data_checked=checked,
        reference_metrics=refs, picks_current=picks_curr, picks_prev=picks_prev,
        names_by_el=names_by_el, entry_history=entry_hist,
        active_chip=active_chip, decision_note=decision_note,
    )


def run_scout_tool(
    *, store, season: str, gw: int, horizon: int = 4,
    minutes_version: str = "2.0.0", points_version: str = "2.0.0",
    position: str | None = None, max_price: float | None = None,
    replace: str | None = None, private_state_path: str | None = None,
    team_id: int | None = None, top_n: int = 20, now: datetime | None = None,
) -> dict:
    current = now or datetime.now(timezone.utc)
    boot, fixtures, _ = _load_local_boot_and_fixtures(store, season, current)
    hist = _build_local_history(store, boot, fixtures, season, int(gw), current)
    modelos = {"minutes": load_model("minutes", minutes_version), "points": load_model("points", points_version)}
    roster = live.roster(boot, fixtures, season, int(gw))
    sched = live.fixture_schedule(fixtures, boot, int(gw), min(38, int(gw) + int(horizon) - 1))
    fproj = fixture_horizon_projection(
        history=hist, roster=roster, modelos=modelos,
        season=season, gw=int(gw), horizon=int(horizon), decay=1.0,
        schedule=sched, disponibilidad=roster["disponibilidad"].to_numpy(),
    )
    role_l5 = store.scout_role_l5(season, int(gw))
    ws_by_name = store.scout_whoscored_l5(season)
    ws_by_el = {}
    if ws_by_name:
        for e in boot.get("elements", []):
            full = f"{e.get('first_name', '')} {e.get('second_name', '')}".strip().lower()
            web = str(e.get("web_name", "")).lower()
            if full in ws_by_name:
                ws_by_el[int(e["id"])] = ws_by_name[full]
            elif web in ws_by_name:
                ws_by_el[int(e["id"])] = ws_by_name[web]

    priv = None
    if private_state_path:
        priv, _ = load_private_state(Path(private_state_path), expected_team_id=team_id)

    mkt = None
    try:
        mkt = run_market_tool(
            store=store, season=season, gw=int(gw),
            minutes_version=minutes_version, points_version=points_version, now=current,
        )
    except Exception:
        mkt = None

    return build_scout_report(
        season=season, gw=int(gw), horizon=int(horizon),
        boot=boot, fixtures=fixtures,
        horizon_xp=fproj.horizon_xp, horizon_sd=fproj.horizon_sd,
        gw1_detail=fproj.current_detail,
        role_l5=role_l5, whoscored_l5=ws_by_el, market_intel=mkt,
        private_state=priv, position_filter=position, max_price=max_price,
        replace_query=replace, top_n=top_n,
    )


def run_chips_tool(
    *, store, season: str, gw: int, team_id: int, lookahead: int = 6,
    minutes_version: str = "2.0.0", points_version: str = "2.0.0",
    private_state_path: str | None = None, now: datetime | None = None,
) -> dict:
    current = now or datetime.now(timezone.utc)
    boot, fixtures, _ = _load_local_boot_and_fixtures(store, season, current)
    hist = _build_local_history(store, boot, fixtures, season, int(gw), current)
    modelos = {"minutes": load_model("minutes", minutes_version), "points": load_model("points", points_version)}
    roster = live.roster(boot, fixtures, season, int(gw))
    rules_mod = get_rules(season)
    win = rules_mod.CHIPS.window_for(int(gw))
    end_gw = min(win.last_gw if win else 38, int(gw) + int(lookahead) - 1)
    eff_horizon = max(1, end_gw - int(gw) + 1)

    sched = live.fixture_schedule(fixtures, boot, int(gw), end_gw)
    fproj = fixture_horizon_projection(
        history=hist, roster=roster, modelos=modelos,
        season=season, gw=int(gw), horizon=eff_horizon, decay=1.0,
        schedule=sched, disponibilidad=roster["disponibilidad"].to_numpy(),
    )
    teams_map = {int(t["id"]): t["short_name"] for t in boot.get("teams", [])}
    elems_map = {int(e["id"]): e for e in boot.get("elements", [])}
    cands = tuple(
        Candidate(
            element=int(e["id"]),
            name=str(e["web_name"]),
            position=_POS_BY_TYPE[int(e["element_type"])],
            team=teams_map[int(e["team"])],
            price=round(float(e["now_cost"]) / 10.0, 1),
            xp=round(float(fproj.horizon_xp.get(int(gw), {}).get(int(e["id"]), 0.0)), 3),
        )
        for e in boot.get("elements", [])
        if int(e["element_type"]) in _POS_BY_TYPE
    )

    state_verified = False
    squad_players = []
    bank = 0.0
    fts = 1
    chips_used = ()
    if private_state_path:
        priv, _ = load_private_state(Path(private_state_path), expected_team_id=int(team_id))
        state_verified = True
        bank = round(float((priv.get("transfers") or {}).get("bank", 0)) / 10.0, 1)
        fts = int((priv.get("transfers") or {}).get("limit") or 1)
        for p in priv.get("picks", []):
            el = elems_map[int(p["element"])]
            sp = round(float(p.get("selling_price", el["now_cost"])) / 10.0, 1)
            squad_players.append(SquadPlayer(
                element=int(p["element"]), position=_POS_BY_TYPE[int(el["element_type"])],
                team=teams_map[int(el["team"])], price=sp, purchase_price=sp,
            ))
        from mova_fpl.rules.chips import ChipUse
        name_map = {"bboost": "bench_boost", "3xc": "triple_captain", "freehit": "free_hit", "wildcard": "wildcard"}
        used = []
        for ch in priv.get("chips", []):
            cname = name_map.get(str(ch.get("name")), str(ch.get("name")))
            for played_gw in ch.get("played_by_entry") or []:
                used.append(ChipUse(int(played_gw), cname))
        chips_used = tuple(used)
    else:
        # Reconstruccion publica del ultimo GW cerrado
        try:
            hist_doc = json.loads(fetch_team_history(int(team_id)))
            prev_gw = max((int(c["event"]) for c in hist_doc.get("current") or []), default=0)
            if prev_gw:
                p_doc = json.loads(fetch_team_picks(int(team_id), prev_gw))
                bank = round(float((p_doc.get("entry_history") or {}).get("bank", 0)) / 10.0, 1)
                for p in p_doc.get("picks", []):
                    el = elems_map[int(p["element"])]
                    pr = round(float(el["now_cost"]) / 10.0, 1)
                    squad_players.append(SquadPlayer(
                        element=int(p["element"]), position=_POS_BY_TYPE[int(el["element_type"])],
                        team=teams_map[int(el["team"])], price=pr, purchase_price=pr,
                    ))
                from mova_fpl.rules.chips import ChipUse
                name_map = {"bboost": "bench_boost", "3xc": "triple_captain", "freehit": "free_hit", "wildcard": "wildcard"}
                chips_used = tuple(
                    ChipUse(int(ch["event"]), name_map.get(str(ch["name"]), str(ch["name"])))
                    for ch in hist_doc.get("chips") or []
                )
        except Exception:
            pass

    squad = Squad(tuple(squad_players)) if len(squad_players) == 15 else None
    state = State(
        season=season, gw=int(gw), candidates=cands, squad=squad,
        free_transfers=fts, bank=bank, rules=rules_mod.SQUAD,
        horizon_xp=fproj.horizon_xp, chips=rules_mod.CHIPS, chips_used=chips_used,
    )
    p60_map = (
        dict(zip(fproj.current_detail["element"].astype(int), fproj.current_detail["p_60"].astype(float)))
        if not fproj.current_detail.empty and "p_60" in fproj.current_detail.columns else {}
    )
    return build_chips_matrix(
        state, fproj.horizon_xp, p60_by_element=p60_map,
        ocfg=None, lookahead=eff_horizon, state_verified=state_verified,
    )
