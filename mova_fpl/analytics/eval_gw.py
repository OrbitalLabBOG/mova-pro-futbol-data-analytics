"""Tool 1 (`mova eval gw`): Auditoria post-GW dual separando calibracion del modelo
de la auditoria de decisiones del owner (`mova-eval-gw-v1`)."""
from __future__ import annotations

import pandas as pd

from mova_fpl.analytics.drift import assess_drift
from mova_fpl.analytics.metrics import evaluate_gameweek
from mova_fpl.rules import get as get_rules

SCHEMA = "mova-eval-gw-v1"


def _top_surprises(predictions: pd.DataFrame, actual: pd.DataFrame, *, top_n: int = 5) -> dict:
    if predictions.empty or actual.empty:
        return {"positive": [], "negative": []}
    merged = predictions.merge(actual[["element", "total_points", "minutes"]], on="element", how="inner")
    if merged.empty:
        return {"positive": [], "negative": []}
    merged["error"] = merged["total_points"].astype(float) - merged["xp"].astype(float)
    merged["y_60"] = (merged["minutes"].astype(float) >= 60.0).astype(float)
    merged["shock_type"] = merged.apply(
        lambda r: "minutes_shock" if abs(float(r.get("p_60", 0.0)) - float(r["y_60"])) >= 0.6 else "outcome_variance",
        axis=1,
    )

    def _fmt(df: pd.DataFrame) -> list[dict]:
        return [
            {
                "element": int(r["element"]),
                "player_name": str(r.get("player_name") or r["element"]),
                "team": str(r.get("team") or ""),
                "position": str(r.get("position") or ""),
                "xp": round(float(r["xp"]), 2),
                "actual_points": int(r["total_points"]),
                "error": round(float(r["error"]), 2),
                "p_60": round(float(r.get("p_60", 0.0)), 3),
                "minutes": int(r["minutes"]),
                "classification": r["shock_type"],
            }
            for _, r in df.iterrows()
        ]

    pos = merged.sort_values("error", ascending=False).head(top_n)
    neg = merged.sort_values("error", ascending=True).head(top_n)
    return {"positive": _fmt(pos), "negative": _fmt(neg)}


def _audit_manager(
    *,
    picks_current: list[dict],
    picks_prev: list[dict],
    actual_by_el: dict[int, dict],
    names_by_el: dict[int, str],
    entry_history: dict | None,
    active_chip: str | None,
    decision_note: dict | None,
) -> dict:
    if not picks_current:
        return {
            "status": "missing_picks",
            "missing": ["picks_current"],
        }

    ordered = sorted(picks_current, key=lambda p: int(p["position"]))
    starters = [p for p in ordered if int(p["position"]) <= 11]
    bench = [p for p in ordered if int(p["position"]) > 11]

    def _pts(el: int) -> int:
        return int((actual_by_el.get(el) or {}).get("total_points", 0))

    def _mins(el: int) -> int:
        return int((actual_by_el.get(el) or {}).get("minutes", 0))

    gross_points = sum(_pts(int(p["element"])) * int(p.get("multiplier", 1)) for p in ordered)
    hits_cost = int((entry_history or {}).get("event_transfers_cost") or 0)
    official_net = int((entry_history or {}).get("points", gross_points)) - hits_cost
    bench_points = sum(_pts(int(p["element"])) for p in bench if int(p.get("multiplier", 0)) == 0)

    cap = next((p for p in ordered if p.get("is_captain")), None)
    vc = next((p for p in ordered if p.get("is_vice_captain")), None)
    cap_el = int(cap["element"]) if cap else None
    vc_el = int(vc["element"]) if vc else None

    # Oraculo legal simple sobre los 15 jugadores poseidos (sin violar 1 GKP + >=3 DEF)
    all_pts = sorted((_pts(int(p["element"])), int(p["element"])) for p in ordered)
    best_cap_pts, best_cap_el = max((_pts(int(p["element"])), int(p["element"])) for p in ordered)
    cap_mult = 3 if active_chip == "3xc" else 2
    cap_bonus_extra = cap_mult - 1
    actual_cap_pts = _pts(cap_el) if cap_el is not None else 0
    captain_regret = max(0, (best_cap_pts - actual_cap_pts) * cap_bonus_extra)

    # Transfers ledger (IN vs OUT comparando GW N vs GW N-1; hits deducidos UNA sola vez)
    transfers_ledger = None
    if picks_prev:
        prev_ids = {int(p["element"]) for p in picks_prev}
        curr_map = {int(p["element"]): p for p in ordered}
        curr_ids = set(curr_map)
        in_ids = sorted(curr_ids - prev_ids)
        out_ids = sorted(prev_ids - curr_ids)
        in_rows = [
            {
                "element": el,
                "name": names_by_el.get(el, str(el)),
                "actual_points": _pts(el),
                "minutes": _mins(el),
                "multiplier": int(curr_map[el].get("multiplier", 1)),
                "effective_points": _pts(el) * int(curr_map[el].get("multiplier", 1)),
            }
            for el in in_ids
        ]
        out_rows = [
            {
                "element": el,
                "name": names_by_el.get(el, str(el)),
                "actual_points": _pts(el),
                "minutes": _mins(el),
            }
            for el in out_ids
        ]
        gross_in = sum(r["actual_points"] for r in in_rows)
        gross_out = sum(r["actual_points"] for r in out_rows)
        eff_in = sum(r["effective_points"] for r in in_rows)
        transfers_ledger = {
            "count": len(in_ids),
            "hits_cost": hits_cost,
            "in": in_rows,
            "out": out_rows,
            "gross_player_delta": gross_in - gross_out,
            "effective_xi_delta": eff_in - gross_out,
            "net_delta_after_hits": (eff_in - gross_out) - hits_cost,
        }

    return {
        "status": "ok",
        "active_chip": active_chip,
        "official_gross_points": int((entry_history or {}).get("points", gross_points)),
        "recomputed_points": gross_points,
        "hits_cost": hits_cost,
        "official_net_points": official_net,
        "points_on_bench": bench_points,
        "captain": {
            "element": cap_el,
            "name": names_by_el.get(cap_el, str(cap_el)) if cap_el else None,
            "points": actual_cap_pts,
            "multiplier": cap_mult,
            "oracle_best_element": best_cap_el,
            "oracle_best_name": names_by_el.get(best_cap_el, str(best_cap_el)),
            "oracle_best_points": best_cap_pts,
            "captain_regret": captain_regret,
        },
        "vice_captain": {
            "element": vc_el,
            "name": names_by_el.get(vc_el, str(vc_el)) if vc_el else None,
            "points": _pts(vc_el) if vc_el else 0,
        },
        "transfers_ledger": transfers_ledger,
        "decision_note_id": (decision_note or {}).get("note_id"),
        "missing": ([] if picks_prev else ["picks_prev"]),
    }


def evaluate_gw_dual(
    *,
    season: str,
    gw: int,
    batch: dict | None,
    predictions: pd.DataFrame,
    actual: pd.DataFrame,
    data_checked: bool,
    reference_metrics: list[dict],
    picks_current: list[dict],
    picks_prev: list[dict],
    names_by_el: dict[int, str],
    entry_history: dict | None = None,
    active_chip: str | None = None,
    decision_note: dict | None = None,
) -> dict:
    """Ensambla auditoria dual `mova-eval-gw-v1`: calibracion del modelo vs auditoria owner."""
    if not data_checked or actual.empty:
        model_block: dict = {
            "status": "waiting_for_data_checked",
            "batch_id": (batch or {}).get("batch_id"),
        }
    elif batch is None or predictions.empty:
        model_block = {
            "status": "missing_sealed_projection",
            "batch_id": None,
        }
    else:
        evaluated = evaluate_gameweek(predictions, actual, get_rules(season).SCORING)
        drift = assess_drift(evaluated["metrics"], reference_metrics)
        merged_top = predictions.merge(actual[["element", "total_points"]], on="element", how="inner")
        top15_actual = (
            round(float(merged_top.sort_values("xp", ascending=False).head(15)["total_points"].mean()), 2)
            if not merged_top.empty else None
        )
        model_block = {
            "status": "ok",
            "batch_id": batch["batch_id"],
            "model_versions": batch.get("model_versions"),
            "cutoff_at": str(batch.get("cutoff_at") or ""),
            "metrics": evaluated["metrics"],
            "top15_xp_mean_actual": top15_actual,
            "drift": drift,
            "components": evaluated["components"],
            "top_surprises": _top_surprises(predictions, actual),
        }

    actual_by_el = (
        {int(r["element"]): {"total_points": int(r["total_points"]), "minutes": int(r["minutes"])}
         for _, r in actual.iterrows()}
        if not actual.empty else {}
    )
    manager_block = _audit_manager(
        picks_current=picks_current,
        picks_prev=picks_prev,
        actual_by_el=actual_by_el,
        names_by_el=names_by_el,
        entry_history=entry_history,
        active_chip=active_chip,
        decision_note=decision_note,
    )
    return {
        "schema": SCHEMA,
        "season": season,
        "gw": int(gw),
        "data_checked": bool(data_checked),
        "model_calibration": model_block,
        "manager_audit": manager_block,
    }
