"""Tool 3 (`mova scout`): Radar multi-GW de jugadores, reemplazos con selling_price
real y telemetria micro L5 (DefCon + WhoScored balon parado / toques en area)."""
from __future__ import annotations

from collections import Counter

import pandas as pd

SCHEMA = "mova-scout-v1"
POS_BY_TYPE = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}


def build_scout_report(
    *,
    season: str,
    gw: int,
    horizon: int,
    boot: dict,
    fixtures: list[dict],
    horizon_xp: dict[int, dict[int, float]],
    horizon_sd: dict[int, dict[int, float]] | None = None,
    gw1_detail: pd.DataFrame | None = None,
    role_l5: dict[int, dict] | None = None,
    whoscored_l5: dict[int, dict] | None = None,
    market_intel: dict | None = None,
    private_state: dict | None = None,
    position_filter: str | None = None,
    max_price: float | None = None,
    replace_query: str | None = None,
    exclude_owned: bool = True,
    top_n: int = 20,
    decay: float = 0.88,
) -> dict:
    """Construye `mova-scout-v1` puro a partir de proyecciones y telemetria."""
    teams = {int(t["id"]): t["short_name"] for t in boot.get("teams", [])}
    elems = {int(e["id"]): e for e in boot.get("elements", [])}
    det_map = (
        gw1_detail.set_index("element").to_dict("index")
        if gw1_detail is not None and not gw1_detail.empty and "element" in gw1_detail.columns
        else {}
    )
    l5_map = role_l5 or {}
    ws_map = whoscored_l5 or {}
    sd_map = horizon_sd or {}

    # Fixtures por equipo y GW + calculo de rest_hours_gw1 desde GW-1
    team_gw_fix: dict[tuple[int, int], list[dict]] = {}
    prev_kickoff: dict[int, pd.Timestamp] = {}
    gw1_kickoff: dict[int, pd.Timestamp] = {}
    for f in fixtures:
        ev = f.get("event")
        ko = f.get("kickoff_time")
        if ev is None or not ko:
            continue
        ev_i = int(ev)
        ts = pd.Timestamp(ko)
        th, ta = int(f["team_h"]), int(f["team_a"])
        if ev_i == gw - 1:
            prev_kickoff[th] = max(prev_kickoff.get(th, ts), ts)
            prev_kickoff[ta] = max(prev_kickoff.get(ta, ts), ts)
        if ev_i == gw:
            gw1_kickoff[th] = min(gw1_kickoff.get(th, ts), ts)
            gw1_kickoff[ta] = min(gw1_kickoff.get(ta, ts), ts)
        if gw <= ev_i < gw + horizon:
            team_gw_fix.setdefault((th, ev_i), []).append({
                "gw": ev_i, "opp": teams.get(ta, str(ta)), "home": True, "fixture": int(f["id"]),
            })
            team_gw_fix.setdefault((ta, ev_i), []).append({
                "gw": ev_i, "opp": teams.get(th, str(th)), "home": False, "fixture": int(f["id"]),
            })

    # Market overlay por fixture (delta P(CS) y lam)
    mkt_by_fix = {
        int(f["fixture"]): f for f in (market_intel or {}).get("fixtures", [])
    }

    # Estado privado: owned, club counts, selling_price y budget ceiling
    owned_ids: set[int] = set()
    club_counts: Counter[int] = Counter()
    selling_prices: dict[int, float] = {}
    bank_m = 0.0
    if private_state:
        bank_m = round(float((private_state.get("transfers") or {}).get("bank", 0)) / 10.0, 1)
        for p in private_state.get("picks", []):
            eid = int(p["element"])
            owned_ids.add(eid)
            if eid in elems:
                club_counts[int(elems[eid]["team"])] += 1
            if p.get("selling_price") is not None:
                selling_prices[eid] = round(float(p["selling_price"]) / 10.0, 1)

    # Resolver --replace
    replaced_info = None
    effective_max_price = max_price
    effective_pos = position_filter.upper() if position_filter else None
    if replace_query:
        q = str(replace_query).strip().lower()
        target_el = None
        if q.isdigit() and int(q) in elems:
            target_el = elems[int(q)]
        else:
            for e in elems.values():
                if str(e.get("web_name", "")).lower() == q or q in str(e.get("web_name", "")).lower():
                    target_el = e
                    if int(e["id"]) in owned_ids:
                        break
        if target_el:
            rid = int(target_el["id"])
            sell_p = selling_prices.get(rid, round(float(target_el["now_cost"]) / 10.0, 1))
            r_gw1 = round(float(horizon_xp.get(gw, {}).get(rid, 0.0)), 2)
            r_hor = round(sum(float(horizon_xp.get(g, {}).get(rid, 0.0)) for g in range(gw, gw + horizon)), 2)
            replaced_info = {
                "element": rid,
                "name": target_el["web_name"],
                "team": teams.get(int(target_el["team"]), "?"),
                "position": POS_BY_TYPE.get(int(target_el["element_type"]), "?"),
                "selling_price": sell_p,
                "bank": bank_m,
                "budget_ceiling": round(sell_p + bank_m, 1),
                "xp_gw1": r_gw1,
                "xp_horizon_raw": r_hor,
            }
            if effective_pos is None:
                effective_pos = replaced_info["position"]
            if effective_max_price is None and private_state:
                effective_max_price = replaced_info["budget_ceiling"]

    rows = []
    gws = list(range(gw, gw + horizon))
    for eid, el in elems.items():
        if exclude_owned and eid in owned_ids:
            continue
        pos = POS_BY_TYPE.get(int(el["element_type"]), "?")
        if effective_pos and pos != effective_pos:
            continue
        price = round(float(el["now_cost"]) / 10.0, 1)
        if effective_max_price is not None and price > effective_max_price + 1e-6:
            continue
        if el.get("status") not in (None, "a", "d"):
            continue

        tid = int(el["team"])
        xp_list = [float(horizon_xp.get(g, {}).get(eid, 0.0)) for g in gws]
        xp_gw1 = xp_list[0] if xp_list else 0.0
        xp_raw = sum(xp_list)
        xp_disc = sum(v * (decay ** i) for i, v in enumerate(xp_list))
        sd_gw1 = float((sd_map.get(gw) or {}).get(eid, 0.0))
        det = det_map.get(eid) or {}

        rest_h = None
        if tid in prev_kickoff and tid in gw1_kickoff:
            rest_h = round((gw1_kickoff[tid] - prev_kickoff[tid]).total_seconds() / 3600.0, 1)

        # Market overlay en GW1 si el fixture es elegible
        mkt_cs_delta = None
        gw1_fxs = team_gw_fix.get((tid, gw), [])
        if gw1_fxs:
            m = mkt_by_fix.get(gw1_fxs[0]["fixture"])
            if m:
                mkt_cs_delta = m.get("delta_cs_h_mkt_minus_v2") if gw1_fxs[0]["home"] else m.get("delta_cs_a_mkt_minus_v2")

        fx_summary = []
        for g, val in zip(gws, xp_list):
            f_list = team_gw_fix.get((tid, g), [])
            opp_str = ",".join(f"{x['opp']}({'H' if x['home'] else 'A'})" for x in f_list) or "BLANK"
            fx_summary.append({"gw": g, "fixture_label": opp_str, "xp": round(val, 2)})

        club_used = int(club_counts.get(tid, 0))
        if replaced_info and int(elems[replaced_info["element"]]["team"]) == tid:
            club_used = max(0, club_used - 1)

        role = {**(l5_map.get(eid) or {}), **(ws_map.get(eid) or {})}
        item = {
            "element": eid,
            "name": el["web_name"],
            "team": teams.get(tid, "?"),
            "position": pos,
            "price": price,
            "status": el.get("status", "a"),
            "ownership_pct": float(el.get("selected_by_percent") or 0.0),
            "rest_hours_gw1": rest_h,
            "short_turnaround": bool(rest_h is not None and rest_h < 96.0),
            "club_slots_used": club_used,
            "club_cap_blocked": club_used >= 3,
            "p_play": round(float(det.get("p_juega", 0.0)), 3) if det else None,
            "p_60": round(float(det.get("p_60", 0.0)), 3) if det else None,
            "xp_gw1": round(xp_gw1, 2),
            "xp_horizon_raw": round(xp_raw, 2),
            "xp_horizon_discounted": round(xp_disc, 2),
            "xp_sd_gw1": round(sd_gw1, 2),
            "mkt_cs_delta_gw1": mkt_cs_delta,
            "components_gw1": {
                k: round(float(det[k]), 2)
                for k in ("pts_aparicion", "pts_cs", "pts_defcon", "pts_goles", "pts_asistencias", "pts_bonus")
                if k in det
            },
            "role_l5": role,
            "fixtures": fx_summary,
        }
        if replaced_info:
            item["delta_xp_gw1_vs_replaced"] = round(xp_gw1 - replaced_info["xp_gw1"], 2)
            item["delta_xp_horizon_vs_replaced"] = round(xp_raw - replaced_info["xp_horizon_raw"], 2)
        rows.append(item)

    rows.sort(key=lambda r: (-r["xp_horizon_discounted"], -r["xp_gw1"], r["price"]))
    return {
        "schema": SCHEMA,
        "season": season,
        "gw": int(gw),
        "horizon": int(horizon),
        "filters": {
            "position": effective_pos,
            "max_price": effective_max_price,
            "exclude_owned": exclude_owned,
        },
        "replaced": replaced_info,
        "candidates_total": len(rows),
        "candidates": rows[: max(1, int(top_n))],
    }
