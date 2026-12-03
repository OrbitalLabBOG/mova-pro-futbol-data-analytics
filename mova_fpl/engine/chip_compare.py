"""Comparador honesto de Bench Boost vs Hold sobre horizonte por fixture.

Evalua BB y Hold con el mismo presupuesto legal de transferencias (0..max_ft)
y sensibilidad explicita al valor terminal de conservar un Free Transfer
(`terminal_free_transfer_value`) y a los minutos esperados de la banca (`p_60`).
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace

from mova_fpl.optimizer.milp import Infeasible, OptimizerConfig, solve


def compare_bench_boost(
    state,
    xp_matrix: dict[int, dict[int, float]],
    ocfg: OptimizerConfig,
    *,
    p60_by_element: dict[int, float] | None = None,
    ft_values: tuple[float, ...] = (0.0, 1.5, 3.0),
    bench_p60_warning: float = 0.65,
    state_verified: bool = True,
) -> dict:
    """Compara BB vs Hold bajo los mismos limites de FT y sensibilidad a FT value.

    Devuelve un dict JSON-serializable rotulando la ventaja como estimacion del
    objetivo del solver (no puntos FPL garantizados, dado `bench_weight`).
    """
    if state.is_cold_start or state.squad is None:
        return {
            "schema": "mova-bb-vs-hold-v1",
            "gw": state.gw,
            "verdict_stability": "evidencia insuficiente",
            "reasons": ["sin plantilla privada verificada (cold start)"],
            "scenarios": [],
            "sensitivity": [],
        }
    if "bench_boost" not in state.chips_available(state.gw):
        return {
            "schema": "mova-bb-vs-hold-v1",
            "gw": state.gw,
            "verdict_stability": "evidencia insuficiente",
            "reasons": ["bench_boost no disponible en la ventana vigente"],
            "scenarios": [],
            "sensitivity": [],
        }

    by_id = {c.element: c for c in state.candidates}
    p60 = p60_by_element or {}
    clean_base = replace(state, chips_allowed={})
    bb_base = replace(state, chips_allowed={state.gw: frozenset({"bench_boost"})})
    max_ft = min(int(state.free_transfers), 2)
    transfer_caps = list(range(0, max_ft + 1))

    def _run_one(st, cfg_override: OptimizerConfig) -> dict | None:
        try:
            sol = solve(st, xp_matrix, replace(cfg_override, tie_break=0.0, chip_epsilon=0.0))
        except Infeasible:
            return None
        gw = state.gw
        squad_gw = tuple(sol.squad.get(gw) or ())
        starters_gw = set(sol.starters.get(gw) or ())
        bench_gw = [el for el in squad_gw if el not in starters_gw]
        cap_gw = sol.captain.get(gw)
        chip_gw = sol.chips.get(gw)
        buys_gw = list(sol.buys.get(gw) or ())
        sells_gw = list(sol.sells.get(gw) or ())
        hits_gw = int(sol.hits.get(gw) or 0)
        bank_gw = round(float(sol.bank.get(gw, 0)) / 10.0, 1)
        gw_xp_map = xp_matrix.get(gw, {})
        gw_expected = sum(float(gw_xp_map.get(el, 0.0)) for el in starters_gw)
        if cap_gw is not None:
            gw_expected += float(gw_xp_map.get(cap_gw, 0.0))
        if chip_gw == "bench_boost":
            gw_expected += sum(float(gw_xp_map.get(el, 0.0)) for el in bench_gw)
        bench_items = []
        clubs = Counter()
        for el in bench_gw:
            cand = by_id.get(el)
            club = cand.team if cand else "?"
            clubs[club] += 1
            bench_items.append({
                "element": el,
                "name": cand.name if cand else str(el),
                "team": club,
                "xp_gw": round(float(gw_xp_map.get(el, 0.0)), 2),
                "p_60": round(float(p60[el]), 3) if el in p60 else None,
            })
        max_same_club = max(clubs.values()) if clubs else 0
        return {
            "chip": chip_gw,
            "solver_objective": round(float(sol.objective), 2),
            "gw_expected_points": round(float(gw_expected), 2),
            "transfers_in": buys_gw,
            "transfers_out": sells_gw,
            "hits": hits_gw,
            "bank_after": bank_gw,
            "ft_after": int(max(1, min(5, state.free_transfers - len(buys_gw) + 1))),
            "bench_4": bench_items,
            "bench_shared_club_max": int(max_same_club),
        }

    scenarios = []
    for cap in transfer_caps:
        cap_cfg = replace(ocfg, current_transfer_limit=cap, max_hits_per_gw=0)
        hold_res = _run_one(clean_base, cap_cfg)
        bb_res = _run_one(bb_base, cap_cfg)
        if hold_res is None or bb_res is None:
            continue
        delta = round(bb_res["solver_objective"] - hold_res["solver_objective"], 2)
        scenarios.append({
            "transfer_cap": cap,
            "hold": hold_res,
            "bench_boost": bb_res,
            "solver_objective_delta_bb_minus_hold": delta,
            "metric_note": (
                "diferencial de objetivo MILP (incluye bench_weight en Hold; "
                "no equivale linealmente a puntos FPL esperados adicionales)"
            ),
        })

    sensitivity = []
    winners = set()
    for ft_val in ft_values:
        s_cfg = replace(ocfg, terminal_free_transfer_value=float(ft_val))
        h = _run_one(clean_base, s_cfg)
        b = _run_one(bb_base, s_cfg)
        if h is None or b is None:
            continue
        delta = round(b["solver_objective"] - h["solver_objective"], 2)
        winner = "bench_boost" if delta > 0 else "hold"
        winners.add(winner)
        sensitivity.append({
            "terminal_free_transfer_value": float(ft_val),
            "hold_objective": h["solver_objective"],
            "bb_objective": b["solver_objective"],
            "delta_bb_minus_hold": delta,
            "preferred": winner,
            "bb_transfers": len(b["transfers_in"]),
            "hold_transfers": len(h["transfers_in"]),
        })

    reasons: list[str] = []
    if not state_verified:
        reasons.append("estado privado no verificado (banco/FT/precios de venta pueden diferir)")
    if not scenarios or not sensitivity:
        return {
            "schema": "mova-bb-vs-hold-v1",
            "gw": state.gw,
            "verdict_stability": "evidencia insuficiente",
            "reasons": reasons + ["no hubo soluciones factibles para comparar BB y Hold"],
            "scenarios": scenarios,
            "sensitivity": sensitivity,
        }

    # Bajo BB todos los 15 puntuan, asi que el MILP no distingue titulares vs suplentes
    # dentro de la solucion BB; los 4 jugadores que BB activa son la banca de Hold.
    activated_bench = scenarios[-1]["hold"]["bench_4"]
    low_p60 = [
        item["name"] for item in activated_bench
        if item["p_60"] is not None and item["p_60"] < bench_p60_warning
    ]
    if low_p60:
        reasons.append(f"riesgo de minutos en banca (p_60 < {bench_p60_warning}): {', '.join(low_p60)}")
    if scenarios[-1]["hold"]["bench_shared_club_max"] >= 3:
        reasons.append(
            "alta correlación de portería a cero compartida en banca "
            f"({scenarios[-1]['hold']['bench_shared_club_max']} jugadores del mismo club)"
        )
    if len(winners) > 1:
        reasons.append("el ganador cambia según el valor asignado a conservar Free Transfers")

    if not state_verified:
        stability = "evidencia insuficiente"
    elif len(winners) > 1 or low_p60:
        stability = "decisión sensible"
    else:
        stability = "robust"

    return {
        "schema": "mova-bb-vs-hold-v1",
        "gw": state.gw,
        "verdict_stability": stability,
        "reasons": reasons,
        "scenarios": scenarios,
        "sensitivity": sensitivity,
    }
