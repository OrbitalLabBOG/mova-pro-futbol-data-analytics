"""Tool 4 (`mova chips`): Matriz determinista de ventana (Window 1 / Window 2) y
`WindowAssignmentPlanner` sobre tu plantilla real y proyecciones por fixture."""
from __future__ import annotations

from collections import Counter
from itertools import permutations

from mova_fpl.engine.chip_compare import compare_bench_boost
from mova_fpl.engine.planner import ChipVerdict
from mova_fpl.optimizer.milp import OptimizerConfig
from mova_fpl.rules.base import Position

SCHEMA = "mova-chips-matrix-v1"
DEFAULT_MIN_MARGIN = 1.5


def _best_legal_xi(squad_players: list[dict], xp_map: dict[int, float]) -> tuple[list[dict], list[dict]]:
    """Selecciona el mejor XI legal (1 GKP, >=3 DEF, >=2 MID, >=1 FWD) y la banca de 4."""
    gks = sorted([p for p in squad_players if p["position"] == Position.GKP],
                 key=lambda p: -xp_map.get(p["element"], 0.0))
    defs = sorted([p for p in squad_players if p["position"] == Position.DEF],
                  key=lambda p: -xp_map.get(p["element"], 0.0))
    mids = sorted([p for p in squad_players if p["position"] == Position.MID],
                  key=lambda p: -xp_map.get(p["element"], 0.0))
    fwds = sorted([p for p in squad_players if p["position"] == Position.FWD],
                  key=lambda p: -xp_map.get(p["element"], 0.0))

    xi = gks[:1] + defs[:3] + mids[:2] + fwds[:1]
    picked = {p["element"] for p in xi}
    rem_outfield = sorted(
        [p for p in squad_players if p["position"] != Position.GKP and p["element"] not in picked],
        key=lambda p: -xp_map.get(p["element"], 0.0),
    )
    xi.extend(rem_outfield[: 11 - len(xi)])
    xi_ids = {p["element"] for p in xi}
    bench = [p for p in squad_players if p["element"] not in xi_ids]
    return xi, bench


def _greedy_free_hit_xi_xp(candidates, xp_map: dict[int, float], budget: float) -> float:
    """Estimacion rapida (<1ms) del mejor XI legal en Free Hit con presupuesto liquidado."""
    by_pos = {pos: [] for pos in (Position.GKP, Position.DEF, Position.MID, Position.FWD)}
    for c in candidates:
        by_pos[c.position].append(c)
    for pos in by_pos:
        by_pos[pos].sort(key=lambda c: -xp_map.get(c.element, 0.0))

    # Reservar 4 suplentes baratos (1 GKP + 3 outfield ~ £16.5M)
    bench_cost = 16.5
    xi_budget = max(55.0, budget - bench_cost)
    selected = []
    clubs: Counter[str] = Counter()
    spent = 0.0

    def _pick(pos: Position, count: int):
        nonlocal spent
        added = 0
        for c in by_pos[pos]:
            if added >= count:
                break
            if clubs[c.team] >= 3 or c in selected:
                continue
            if spent + c.price <= xi_budget:
                selected.append(c)
                clubs[c.team] += 1
                spent += c.price
                added += 1

    _pick(Position.GKP, 1)
    _pick(Position.DEF, 3)
    _pick(Position.MID, 2)
    _pick(Position.FWD, 1)
    outfield = sorted(
        [c for c in candidates if c.position != Position.GKP and c not in selected],
        key=lambda c: -xp_map.get(c.element, 0.0),
    )
    for c in outfield:
        if len(selected) >= 11:
            break
        if clubs[c.team] >= 3:
            continue
        if spent + c.price <= xi_budget:
            selected.append(c)
            clubs[c.team] += 1
            spent += c.price
    if not selected:
        return 0.0
    xps = [xp_map.get(c.element, 0.0) for c in selected]
    return sum(xps) + max(xps)


def solve_window_assignment(
    matrix: dict[str, dict[int, float]],
    *,
    chips_available: list[str],
    gws: list[int],
    prev_gw_chip: str | None = None,
) -> dict:
    """Asignacion optima exacta de peso maximo (<=1 chip/GW, sin FH consecutivo)."""
    chips = [c for c in chips_available if c in matrix]
    if not chips or not gws:
        return {"assignments": {}, "total_expected_gain": 0.0}

    # Con <=4 chips y <=19 GWs, restringir cada chip a sus top-6 GWs mantiene
    # exactitud optima y corre en <2ms sin dependencias externas.
    top_gws_per_chip = {
        c: sorted(gws, key=lambda g: -float(matrix[c].get(g, 0.0)))[: min(len(gws), 6)]
        for c in chips
    }
    best_total = -1e9
    best_assign: dict[str, int] = {}

    def _dfs(idx: int, used_gws: set[int], cur_assign: dict[str, int], cur_sum: float):
        nonlocal best_total, best_assign
        if idx == len(chips):
            if cur_sum > best_total:
                best_total = cur_sum
                best_assign = dict(cur_assign)
            return
        c = chips[idx]
        # Opcion: asignar a una GW disponible
        for g in top_gws_per_chip[c]:
            if g in used_gws:
                continue
            if c == "free_hit" and prev_gw_chip == "free_hit" and g == gws[0]:
                continue
            val = float(matrix[c].get(g, 0.0))
            if val <= 0.0:
                continue
            used_gws.add(g)
            cur_assign[c] = g
            _dfs(idx + 1, used_gws, cur_assign, cur_sum + val)
            del cur_assign[c]
            used_gws.remove(g)
        # Opcion: no asignar si todos los valores son <=0
        _dfs(idx + 1, used_gws, cur_assign, cur_sum)

    _dfs(0, set(), {}, 0.0)

    plan = {}
    first_gw = gws[0]
    for c in chips:
        rec_gw = best_assign.get(c)
        sorted_gws = sorted(gws, key=lambda g: -float(matrix[c].get(g, 0.0)))
        runner = next((g for g in sorted_gws if g != rec_gw), None)
        val_now = round(float(matrix[c].get(first_gw, 0.0)), 2)
        val_rec = round(float(matrix[c].get(rec_gw, 0.0)), 2) if rec_gw is not None else 0.0
        plan[c] = {
            "recommended_gw": rec_gw,
            "expected_gain": val_rec,
            "current_gw_gain": val_now,
            "runner_up_gw": runner,
            "runner_up_gain": round(float(matrix[c].get(runner, 0.0)), 2) if runner is not None else None,
            "opportunity_cost_of_playing_now": round(max(0.0, val_rec - val_now), 2),
        }
    return {
        "assignments": plan,
        "total_expected_gain": round(max(0.0, best_total), 2),
    }


def build_chips_matrix(
    state,
    horizon_xp: dict[int, dict[int, float]],
    *,
    p60_by_element: dict[int, float] | None = None,
    ocfg: OptimizerConfig | None = None,
    lookahead: int = 6,
    state_verified: bool = True,
) -> dict:
    """Construye `mova-chips-matrix-v1` determinista para la ventana activa."""
    gw = int(state.gw)
    win = state.chips.window_for(gw) if state.chips else None
    last_gw = win.last_gw if win else (19 if gw <= 19 else 38)
    win_name = win.name if win else ("first_half" if gw <= 19 else "second_half")
    end_gw = min(last_gw, gw + max(1, int(lookahead)) - 1)
    gws = [g for g in range(gw, end_gw + 1) if g in horizon_xp]
    chips_avail = sorted(state.chips_available(gw)) if state.chips else []
    p60 = p60_by_element or {}

    if state.is_cold_start or state.squad is None or not gws:
        return {
            "schema": SCHEMA,
            "season": state.season,
            "gw": gw,
            "window": {
                "name": win_name, "current_gw": gw, "last_gw": last_gw,
                "remaining_gws": last_gw - gw + 1, "chips_available": chips_avail,
            },
            "opportunity_matrix": {},
            "window_plan": {"assignments": {}, "total_expected_gain": 0.0},
            "current_gw_deep_dive": None,
        }

    cand_by_id = {c.element: c for c in state.candidates}
    squad_dicts = [
        {
            "element": p.element, "position": p.position, "team": p.team,
            "price": p.price, "name": cand_by_id[p.element].name if p.element in cand_by_id else str(p.element),
        }
        for p in state.squad.players
    ]
    liquid_budget = round(sum(p.price for p in state.squad.players) + float(state.bank), 1)

    opp_numeric: dict[str, dict[int, float]] = {c: {} for c in chips_avail}
    opp_detail: dict[str, dict[str, dict]] = {c: {} for c in chips_avail}

    for g in gws:
        xpm = horizon_xp[g]
        xi, bench = _best_legal_xi(squad_dicts, xpm)
        xi_sum = sum(xpm.get(p["element"], 0.0) for p in xi)
        best_cap = max(xi, key=lambda p: xpm.get(p["element"], 0.0))
        hold_xi_with_cap = xi_sum + xpm.get(best_cap["element"], 0.0)

        if "triple_captain" in chips_avail:
            tc_gain = round(float(xpm.get(best_cap["element"], 0.0)), 2)
            opp_numeric["triple_captain"][g] = tc_gain
            opp_detail["triple_captain"][str(g)] = {
                "expected_gain": tc_gain,
                "captain_element": best_cap["element"],
                "captain_name": best_cap["name"],
                "captain_team": best_cap["team"],
                "p_60": round(float(p60[best_cap["element"]]), 3) if best_cap["element"] in p60 else None,
            }

        if "bench_boost" in chips_avail:
            bb_discount = 0.98 ** max(0, int(g) - gw)
            bb_gain = round(sum(float(xpm.get(p["element"], 0.0)) for p in bench) * bb_discount, 2)
            bench_clubs = Counter(p["team"] for p in bench)
            bench_p60s = [float(p60[p["element"]]) for p in bench if p["element"] in p60]
            opp_numeric["bench_boost"][g] = bb_gain
            opp_detail["bench_boost"][str(g)] = {
                "expected_gain": bb_gain,
                "bb_decay": round(bb_discount, 4),
                "bench_players": [
                    {"element": p["element"], "name": p["name"], "team": p["team"],
                     "xp": round(float(xpm.get(p["element"], 0.0)), 2)}
                    for p in bench
                ],
                "min_bench_p60": round(min(bench_p60s), 3) if bench_p60s else None,
                "shared_club_max": max(bench_clubs.values()) if bench_clubs else 0,
            }

        if "free_hit" in chips_avail:
            fh_xi = _greedy_free_hit_xi_xp(state.candidates, xpm, liquid_budget)
            fh_gain = round(max(0.0, fh_xi - hold_xi_with_cap), 2)
            opp_numeric["free_hit"][g] = fh_gain
            opp_detail["free_hit"][str(g)] = {
                "expected_gain": fh_gain,
                "hold_xi_xp": round(hold_xi_with_cap, 2),
                "fh_xi_xp": round(fh_xi, 2),
                "free_hit_budget": liquid_budget,
            }

        if "wildcard" in chips_avail:
            # Ganancia a 3 GWs aproximada frente a mantener plantilla actual
            wc_gws = [gg for gg in gws if g <= gg < g + 3]
            wc_gain = round(
                sum(max(0.0, _greedy_free_hit_xi_xp(state.candidates, horizon_xp[gg], liquid_budget)
                        - (sum(horizon_xp[gg].get(p["element"], 0.0) for p in _best_legal_xi(squad_dicts, horizon_xp[gg])[0])
                           + max(horizon_xp[gg].get(p["element"], 0.0) for p in _best_legal_xi(squad_dicts, horizon_xp[gg])[0])))
                    for gg in wc_gws) * 0.65,
                2,
            )
            opp_numeric["wildcard"][g] = wc_gain
            opp_detail["wildcard"][str(g)] = {"expected_gain": wc_gain, "eval_gws": wc_gws}

    prev_chip = next((u.chip for u in state.chips_used if u.gw == gw - 1), None)
    assignment = solve_window_assignment(
        opp_numeric, chips_available=chips_avail, gws=gws, prev_gw_chip=prev_chip,
    )

    deep_dive = None
    if ocfg is not None and "bench_boost" in chips_avail:
        deep_dive = compare_bench_boost(
            state, {g: horizon_xp[g] for g in gws[:3]}, ocfg,
            p60_by_element=p60, state_verified=state_verified,
        )

    return {
        "schema": SCHEMA,
        "season": state.season,
        "gw": gw,
        "window": {
            "name": win_name,
            "current_gw": gw,
            "last_gw": last_gw,
            "remaining_gws": last_gw - gw + 1,
            "chips_available": chips_avail,
        },
        "opportunity_matrix": opp_detail,
        "window_plan": assignment,
        "current_gw_deep_dive": deep_dive,
    }


def plan_window_assignment(
    state,
    horizon_xp: dict[int, dict[int, float]],
    *,
    solo: frozenset = frozenset(),
    min_margin: float = DEFAULT_MIN_MARGIN,
) -> ChipVerdict:
    """Autoriza un chip hoy solo si GW actual es su optimo en la ventana por margen >= min_margin."""
    report = build_chips_matrix(state, horizon_xp, lookahead=6)
    assignments = (report.get("window_plan") or {}).get("assignments") or {}
    if solo:
        assignments = {c: v for c, v in assignments.items() if c in solo}
    if not assignments:
        return ChipVerdict(state.gw, None, 0.0, 0.0, "sin chips disponibles en ventana")

    gw = int(state.gw)
    rem = int((report.get("window") or {}).get("remaining_gws", 1))
    # Margen decae linealmente hacia 0 en la ultima jornada de la ventana
    eff_margin = 0.0 if rem <= 1 else round(min_margin * min(1.0, (rem - 1) / 5.0), 2)
    candidates_now = {c: float(info["current_gw_gain"]) for c, info in assignments.items()}

    chosen = None
    chosen_info = None
    for chip, info in assignments.items():
        if info["recommended_gw"] == gw:
            runner = float(info["runner_up_gain"] or 0.0)
            margin = float(info["current_gw_gain"]) - runner
            if margin >= eff_margin or rem <= len(assignments):
                chosen = chip
                chosen_info = info
                break

    if chosen and chosen_info:
        runner = float(chosen_info["runner_up_gain"] or 0.0)
        reason = (
            f"WindowPlanner: {chosen} optimo en GW{gw} (+{chosen_info['current_gw_gain']:.2f} xP "
            f"vs runner-up GW{chosen_info['runner_up_gw']}={runner:.2f})"
        )
        return ChipVerdict(
            gw, chosen, float(chosen_info["current_gw_gain"]), round(runner + eff_margin, 2),
            reason, candidates_now, None,
            evidence={"window": report["window"], "window_plan": report["window_plan"]},
        )

    best_c = max(assignments, key=lambda c: float(assignments[c]["current_gw_gain"]))
    best_info = assignments[best_c]
    reason = (
        f"WindowPlanner HOLD: mejor chip hoy {best_c} (+{best_info['current_gw_gain']:.2f} xP), "
        f"pero rinde mas en GW{best_info['recommended_gw']} (+{best_info['expected_gain']:.2f} xP)"
    )
    return ChipVerdict(
        gw, None, 0.0, round(float(best_info["expected_gain"]), 2),
        reason, candidates_now, None,
        evidence={"window": report["window"], "window_plan": report["window_plan"]},
    )
