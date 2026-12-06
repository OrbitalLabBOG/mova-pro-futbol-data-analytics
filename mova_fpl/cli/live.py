"""CLI: decision en vivo para una jornada de la temporada en curso (WP-007).

Ciclo completo: leer el estado publico -> proyectar -> optimizar -> emitir acta.
Cierra el objetivo primario de la iniciativa.

Esta CLI **no escribe en FPL** y no puede hacerlo: la unica primitiva de red del
paquete es un GET (REQ-S-002, verificado por tests/test_readonly_http.py). El
acta se entrega y una persona la introduce.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from mova_fpl.data import live
from mova_fpl.data.store import Store
from mova_fpl.engine.planner import PlannerConfig, plan
from mova_fpl.engine.policies import optimizer_config
from mova_fpl.engine.projection import fixture_horizon_projection, points_projection
from mova_fpl.engine.report import render
from mova_fpl.engine.runner import Config, decide
from mova_fpl.engine.simulator import _candidates
from mova_fpl.engine.state import State
from mova_fpl.engine.virtual_shadow import next_virtual_state, restore_virtual_state
from mova_fpl.models.registry import git_sha, load
from mova_fpl.optimizer.horizon import build_xp_matrix
from mova_fpl.rules import get as get_rules
from mova_fpl.trace import TraceWriter

ROOT = Path(__file__).resolve().parents[2]


def _dias(deadline: str | None, ahora: datetime) -> float | None:
    if not deadline:
        return None
    try:
        cierre = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (cierre - ahora).total_seconds() / 86400.0

#: temporada de la que se aprende para decidir en la siguiente
HISTORICO_HASTA = "2025-26"


def _fuente(team_id, snapshot_dir: str | None = None,
            private_team_state: str | None = None) -> str:
    base = "fantasy.premierleague.com/api (bootstrap-static + fixtures)"
    if snapshot_dir:
        base += f" · snapshot {snapshot_dir}"
    if team_id:
        base += " + estado publico del equipo"
    if private_team_state:
        base += " + estado autenticado sanitizado"
    return base + ", solo GET"


def _estado_equipo(args, boot, roster, rules) -> dict:
    """Plantilla, banco, libres y chips reales. Sin `--team-id`, arranque en frio."""
    team_id = args.team_id or os.environ.get("FPL_TEAM_ID")
    if not team_id:
        if args.chips:
            print("      ⚠️  sin --team-id no se sabe que chips quedan: se asumen los ocho")
        return {"squad": None, "bank": 0.0, "free_transfers": 1,
                "chips_used": (), "en_blanco": [], "ultima_gw": None,
                "current_picks": ()}

    if args.private_team_state:
        from mova_fpl.data.private_state import load as load_private

        payload, _ = load_private(Path(args.private_team_state), expected_team_id=int(team_id))
        estado = live.private_team_state(payload, int(team_id), args.gw, roster, rules, boot)
    else:
        estado = live.team_state(int(team_id), args.gw, roster, rules, boot)
    if estado["squad"] is None:
        print(f"      equipo {team_id}: sin jornadas jugadas todavia (arranque en frio)")
        return estado
    gastados = ", ".join(f"{u.chip}@GW{u.gw}" for u in estado["chips_used"]) or "ninguno"
    source = "API autenticada" if estado.get("source") == "authenticated_api" else "API pública"
    print(f"      equipo {team_id}: plantilla de la GW{estado['ultima_gw']} ({source}) · "
          f"banco £{estado['bank']:.1f}M · {estado['free_transfers']} libres")
    print(f"      chips gastados: {gastados}")
    if estado["en_blanco"]:
        print(f"      {len(estado['en_blanco'])} jugadores en jornada en blanco")
    return estado


def _projection_with_research(args, roster, project):
    """Proyecta xP aplicando, si hay, los ajustes de research ANTES de proyectar.

    `project(roster, disponibilidad) -> (xp, desglose)`. Sin `--interventions` es
    exactamente la proyeccion de siempre (una sola llamada, mismo roster). Con
    research: se proyecta crudo (solo para reportar el cambio por jugador), se
    sobrescribe `disponibilidad` con `p_play` y se vuelve a proyectar; ninguna de
    las dos cosas resuelve el MILP.
    """
    disponibilidad = roster["disponibilidad"].to_numpy()
    research = None
    if args.interventions:
        from mova_fpl.agent import research as research_mod

        research = research_mod.parse(
            json.loads(Path(args.interventions).read_text(encoding="utf-8")), gw=args.gw)
        if research.intervention.allow_chips and not args.chips:
            raise ValueError("allow_chips en research exige --chips")
        if research.is_empty():
            research = None
    if research is None:
        xp, desglose = project(roster, disponibilidad)
        return None, roster, xp, desglose, None
    elementos = roster["element"].astype(int).tolist()
    model_avail: dict = {}
    for element, value in zip(elementos, disponibilidad):
        model_avail.setdefault(element, float(value))
    xp_raw, _ = project(roster, disponibilidad)
    nueva = research_mod.apply_availability(research, elementos, disponibilidad)
    adjusted = roster.assign(disponibilidad=nueva)
    xp, desglose = project(adjusted, nueva)
    info = {"model_avail": model_avail,
            "raw_candidates": _candidates(adjusted, xp_raw),
            "xp_raw_by_el": {c.element: c.xp for c in _candidates(adjusted, xp_raw)}}
    return research, adjusted, xp, desglose, info


def _planner_chips(state, research) -> frozenset:
    """Chips que el planificador puede evaluar: disponibles menos los vetados.

    Sin research devuelve vacio (= todos, comportamiento de siempre). Con research,
    los vetados no se evaluan, asi el planificador cae al siguiente chip permitido
    en vez de a "sin chip".
    """
    if research is None or not research.intervention.block_chips:
        return frozenset()
    disponibles = set(state.chips_available(state.gw)) - set(research.intervention.block_chips)
    return frozenset(disponibles) or frozenset({"__ninguno__"})


def _load_season_value_with_provenance(
    season: str, *, planner_mode: str = "auto", explicit_path: str | None = None,
) -> tuple[object | None, dict]:
    """Carga SeasonValueModel (Bellman) con trazabilidad completa de artefacto y fallback."""
    import os

    base_prov = {
        "requested_mode": planner_mode,
        "planner_effective": "heuristic",
        "artifact_path": None,
        "artifact_sha256": None,
        "selected_for_execution": None,
        "artifact_models": None,
        "fallback_reason": None,
    }
    if planner_mode == "heuristic":
        base_prov["fallback_reason"] = "explicit_heuristic_mode"
        return None, base_prov

    candidates = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    else:
        art_root = os.environ.get("MOVA_ARTIFACT_ROOT")
        if art_root:
            candidates.append(Path(art_root) / "strategy" / "season-value-1.0.0.json")
        candidates.append(Path("/var/lib/mova-fpl/artifacts/strategy/season-value-1.0.0.json"))

    last_reason = "artifact_not_found"
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw_bytes = path.read_bytes()
            sha = hashlib.sha256(raw_bytes).hexdigest()
            payload = json.loads(raw_bytes.decode("utf-8"))
            raw = payload.get("season_value") if isinstance(payload, dict) else None
            if not isinstance(raw, dict) or not raw.get("samples"):
                last_reason = "missing_season_value_samples"
                continue
            train_seasons = (raw.get("metadata") or {}).get("train_seasons") or []
            if any(str(s) >= str(season) for s in train_seasons):
                last_reason = "non_causal_train_season"
                continue
            from mova_fpl.engine.season_value import SeasonValueModel
            model = SeasonValueModel(
                version=str(raw.get("version", "1.0.0")),
                samples=list(raw["samples"]),
                metadata=dict(raw.get("metadata") or {}),
            )
            return model, {
                "requested_mode": planner_mode,
                "planner_effective": "bellman",
                "artifact_path": str(path),
                "artifact_sha256": sha,
                "selected_for_execution": payload.get("selected_for_execution"),
                "artifact_models": payload.get("models"),
                "season_value_version": model.version,
                "fallback_reason": None,
            }
        except Exception as exc:
            if planner_mode == "bellman":
                raise
            last_reason = f"load_error:{type(exc).__name__}"
            return None, {**base_prov, "artifact_path": str(path), "fallback_reason": last_reason}

    if planner_mode == "bellman":
        raise FileNotFoundError("no se encontro artefacto season-value para --chip-planner bellman")
    return None, {**base_prov, "fallback_reason": last_reason}


def _load_season_value_model(season: str, *, planner_mode: str = "auto",
                             explicit_path: str | None = None):
    """Carga SeasonValueModel (Bellman) si esta disponible y es causal para `season`."""
    model, _ = _load_season_value_with_provenance(
        season, planner_mode=planner_mode, explicit_path=explicit_path,
    )
    return model


def _do_nothing_decision(state: State, picks: tuple[dict, ...]):
    """Representa literalmente el estado previo; no optimiza ni cambia C/V."""
    from mova_fpl.engine.state import Decision

    if state.squad is None or not picks:
        return None
    ordered = sorted(picks, key=lambda item: int(item.get("position", 0)))
    starters = tuple(int(item["element"]) for item in ordered if int(item["position"]) <= 11)
    bench = tuple(int(item["element"]) for item in ordered if int(item["position"]) > 11)
    captain = next((int(item["element"]) for item in ordered if item.get("is_captain")), None)
    vice = next((int(item["element"]) for item in ordered if item.get("is_vice_captain")), None)
    if len(starters) != 11 or len(bench) != 4 or captain is None or vice is None:
        return None
    xp = (state.horizon_xp or {}).get(
        state.gw, {candidate.element: candidate.xp for candidate in state.candidates}
    )
    expected = sum(float(xp.get(element, 0.0)) for element in starters)
    expected += float(xp.get(captain, 0.0))
    return Decision(
        season=state.season, gw=state.gw,
        squad_15=tuple(int(item["element"]) for item in ordered),
        starters=starters, captain=captain, vice_captain=vice,
        bench_order=bench, expected_points=round(expected, 2),
        total_cost=round(sum(player.price for player in state.squad.players), 1),
        bank_after=round(state.bank, 1), policy="do_nothing",
        notes=("estado exacto observado; cero cambios",),
    )


def _engine_violations(decision, state: State) -> list[dict]:
    """Aplica las reglas puras a cada candidato antes de entregarlo al harness."""
    from mova_fpl.rules.base import Squad, SquadPlayer
    from mova_fpl.rules.market import selling_price, squad_value
    from mova_fpl.rules.squad import validate_squad

    by_id = state.by_id()
    owned = {player.element: player for player in (state.squad.players if state.squad else ())}
    players = []
    for element in decision.squad_15:
        candidate = by_id.get(element)
        previous = owned.get(element)
        if candidate is None and previous is None:
            return [{"code": "UNKNOWN_PLAYER", "detail": f"element {element}"}]
        players.append(SquadPlayer(
            element=element,
            position=candidate.position if candidate else previous.position,
            team=candidate.team if candidate else previous.team,
            price=candidate.price if candidate else previous.price,
            purchase_price=previous.purchase_price if previous else None,
        ))
    squad = Squad(
        players=tuple(players), starters=decision.starters, captain=decision.captain,
        vice_captain=decision.vice_captain, bench_order=decision.bench_order,
        bank=decision.bank_after,
    )
    result = [
        {"code": item.code, "detail": item.detail}
        # El valor de mercado de una plantilla adquirida puede superar las 100M
        # por apreciacion. La asequibilidad se concilia abajo con precios de venta,
        # compras y banco, en vez de comparar precios actuales con el presupuesto
        # inicial.
        for item in validate_squad(squad, state.rules, check_budget=False)
    ]

    selected = set(decision.squad_15)
    previous_ids = set(owned)
    actual_in = selected - previous_ids
    actual_out = previous_ids - selected

    # Construir la plantilla inicial no es una transferencia: en cold start el
    # MILP declara entradas/salidas vacías por contrato.
    if state.squad is not None and decision.chip != "free_hit":
        declared_in = set(decision.transfers_in)
        declared_out = set(decision.transfers_out)
        if declared_in != actual_in or declared_out != actual_out:
            result.append({
                "code": "TRANSFER_DIFF",
                "detail": (
                    f"declarado in={sorted(declared_in)} out={sorted(declared_out)}; "
                    f"real in={sorted(actual_in)} out={sorted(actual_out)}"
                ),
            })

    selected_cost = round(sum(player.price for player in players), 1)
    if state.squad is None:
        expected_bank = round(float(state.rules["budget"]) - selected_cost, 1)
    elif decision.chip == "free_hit":
        available = squad_value(state.squad.players, use_selling_price=True) + state.bank
        expected_bank = round(available - selected_cost, 1)
    else:
        sale_proceeds = sum(
            selling_price(owned[element].purchase_price, owned[element].price)
            if owned[element].purchase_price is not None else owned[element].price
            for element in actual_out
        )
        purchase_cost = sum(by_id[element].price for element in actual_in if element in by_id)
        expected_bank = round(state.bank + sale_proceeds - purchase_cost, 1)

    if expected_bank < -1e-9 or decision.bank_after < -1e-9:
        result.append({
            "code": "BUDGET",
            "detail": (
                f"banco conciliado {expected_bank:.1f}M; "
                f"decision declara {decision.bank_after:.1f}M"
            ),
        })
    elif abs(expected_bank - decision.bank_after) > 0.05:
        result.append({
            "code": "BANK_RECONCILIATION",
            "detail": (
                f"banco conciliado {expected_bank:.1f}M != "
                f"declarado {decision.bank_after:.1f}M"
            ),
        })
    return result


def _candidate(key: str, label: str, decision, state: State) -> dict:
    return {
        "candidate_key": key,
        "label": label,
        "decision": decision.to_dict(),
        "violations": _engine_violations(decision, state),
    }


def _prior_virtual_states(path: str | None, expected_sha256: str | None,
                          *, season: str, gw: int,
                          strategy_key: str = "season_fixture_h3") -> tuple[dict | None, dict]:
    """Carga el ledger virtual previo; ausencia o brecha inicia una racha nueva."""
    if not path:
        return None, {"mode": "initialized_from_observed", "reason": "no_prior_state"}
    if not expected_sha256 or len(expected_sha256) != 64:
        raise ValueError("estado virtual previo sin SHA-256 esperado")
    raw = Path(path).read_bytes()
    observed_sha = hashlib.sha256(raw).hexdigest()
    if observed_sha != expected_sha256:
        raise ValueError("SHA-256 del envelope virtual previo no coincide")
    envelope = json.loads(raw)
    shadow = envelope.get("strategy_shadow") or {}
    next_state = shadow.get("next_state")
    if (shadow.get("strategy_key") != strategy_key or not next_state
            or str(shadow.get("season")) != str(season)
            or int(shadow.get("gw", 0)) != int(gw) - 1):
        return None, {
            "mode": "initialized_from_observed",
            "reason": "prior_state_missing_or_nonconsecutive",
            "prior_artifact_sha256": observed_sha,
        }
    return next_state, {
        "mode": "carried_from_previous",
        "reason": "consecutive_virtual_ledger",
        "prior_gw": int(gw) - 1,
        "prior_artifact_sha256": observed_sha,
        "prior_envelope_id": envelope.get("envelope_id"),
    }


def _build_strategy_shadow(*, season: str, gw: int, cfg: Config,
                           candidatos, fx: list, boot: dict, base_state: State,
                           historia, roster, modelos: dict,
                           prior_path: str | None = None,
                           prior_sha256: str | None = None,
                           uncertainty_artifact: str | None = None,
                           uncertainty_sha256: str | None = None) -> dict:
    """Construye dos trayectorias virtuales; ninguna puede ser seleccionada."""
    strategy_key = "season_fixture_h3"
    shadow_horizon = 3
    shadow_cfg = replace(cfg, horizon=shadow_horizon, chip_policy="none")
    previous, continuity = _prior_virtual_states(
        prior_path, prior_sha256, season=season, gw=gw,
    )
    control_base = base_state
    candidate_base = base_state
    if previous:
        control_base = restore_virtual_state(
            previous["control"], base_state=base_state, boot=boot,
            expected_strategy=strategy_key, expected_arm="control",
            expected_previous_gw=gw - 1,
        )
        candidate_base = restore_virtual_state(
            previous["candidate"], base_state=base_state, boot=boot,
            expected_strategy=strategy_key, expected_arm="candidate",
            expected_previous_gw=gw - 1,
        )

    control_matrix = build_xp_matrix(
        candidatos,
        live.team_schedule(fx, boot, gw, gw + shadow_horizon - 1),
        gw,
        shadow_horizon,
        decay=shadow_cfg.decay,
    )
    control_state = replace(
        control_base, chips_allowed={}, horizon_xp=control_matrix, horizon_sd={},
    )
    shadow_control = decide(gw, control_state, shadow_cfg)
    fixture_projection = fixture_horizon_projection(
        history=historia,
        roster=roster,
        modelos=modelos,
        season=season,
        gw=gw,
        horizon=shadow_horizon,
        schedule=live.fixture_schedule(fx, boot, gw, gw + shadow_horizon - 1),
        decay=shadow_cfg.decay,
        disponibilidad=roster["disponibilidad"].to_numpy(),
    )
    candidate_state = replace(
        candidate_base,
        chips_allowed={},
        horizon_xp=fixture_projection.horizon_xp,
        horizon_sd=fixture_projection.horizon_sd,
    )
    shadow_candidate = decide(gw, candidate_state, shadow_cfg)
    control_row = _candidate(
        "shadow_control_h3", "Control causal: xP del rival actual repetido",
        shadow_control, control_state,
    )
    candidate_row = _candidate(
        "shadow_season_fixture_h3", "Candidato causal: rival y localía por fixture",
        shadow_candidate, candidate_state,
    )
    projections = {
        "control_horizon_xp": control_matrix,
        "candidate_horizon_xp": fixture_projection.horizon_xp,
        "candidate_horizon_sd": fixture_projection.horizon_sd,
    }
    if uncertainty_artifact:
        if not uncertainty_sha256:
            raise ValueError("calibrador discreto sin SHA-256 esperado")
        from mova_fpl.engine.discrete_uncertainty import shadow_distribution
        projections["candidate_current_distribution"] = shadow_distribution(
            fixture_projection.current_detail,
            artifact_path=Path(uncertainty_artifact),
            artifact_sha256=uncertainty_sha256,
        )
    return {
        "schema": "mova-strategy-shadow-v1",
        "experiment_id": "EXP-MOVA-2026-003",
        "strategy_key": strategy_key,
        "season": season,
        "gw": int(gw),
        "status": "shadow_only",
        "selected_for_execution": False,
        "virtual_trajectory": True,
        "trajectory": continuity,
        "horizon": shadow_horizon,
        "decay": shadow_cfg.decay,
        "chips": "disabled_in_both_arms",
        "controlled_variable": "future_fixture_opponent_and_home_context",
        "information_set": "single_predeadline_player_state_with_published_future_schedule",
        "control": control_row,
        "candidate": candidate_row,
        "comparison": {
            "fingerprint_changed": (
                shadow_control.fingerprint() != shadow_candidate.fingerprint()
            ),
            "current_gw_expected_points_delta": round(
                shadow_candidate.expected_points - shadow_control.expected_points, 2,
            ),
            "control_transfers": len(shadow_control.transfers_in),
            "candidate_transfers": len(shadow_candidate.transfers_in),
            "control_hits": shadow_control.hits,
            "candidate_hits": shadow_candidate.hits,
        },
        "projections": projections,
        "next_state": {
            "control": next_virtual_state(
                shadow_control, state=control_state, boot=boot,
                strategy_key=strategy_key, arm="control",
            ),
            "candidate": next_virtual_state(
                shadow_candidate, state=candidate_state, boot=boot,
                strategy_key=strategy_key, arm="candidate",
            ),
        },
    }


def build_parser() -> argparse.ArgumentParser:
    """Parser público: `mova tools` valida sus argv contra él (anti-drift)."""
    ap = argparse.ArgumentParser(description="Decision en vivo de una gameweek FPL")
    ap.add_argument("--season", default="2026-27")
    ap.add_argument("--gw", type=int, required=True)
    ap.add_argument("--policy", default="milp")
    ap.add_argument("--horizon", type=int, default=3)
    ap.add_argument("--top-k", type=int, default=0, help="0 = sin recorte de mercado")
    ap.add_argument("--version", default="1.0.0")
    ap.add_argument("--minutes-version", default="1.0.0")
    ap.add_argument(
        "--history-state",
        choices=("append_closed", "previous_only"),
        default="append_closed",
        help=(
            "append_closed incorpora event-live asentado de la temporada actual; "
            "previous_only reproduce explícitamente el comportamiento legado"
        ),
    )
    ap.add_argument(
        "--snapshot-dir",
        help="directorio inmutable creado por mova_fpl.cli.collect_live; evita drift de API",
    )
    ap.add_argument("--team-id", type=int, default=None,
                    help="numero del equipo (el de la URL /entry/<ID>/). "
                         "Sin el, la decision se toma desde cero. "
                         "Tambien se lee de la variable FPL_TEAM_ID")
    ap.add_argument(
        "--private-team-state",
        help="directorio de snapshot autenticado sanitizado; prevalece sobre reconstrucción pública",
    )
    ap.add_argument(
        "--interventions",
        help="JSON mova-research-adjustments-v1 (p_play/xp_multiplier/vetos/chips); "
             "ajusta entradas antes de proyectar, sin solves MILP adicionales",
    )
    ap.add_argument("--delivery-scope", choices=("lineup-v1",))
    ap.add_argument("--chips", action="store_true",
                    help="deja que el planificador proponga chips (exige --team-id)")
    ap.add_argument("--chip-planner", choices=("auto", "window", "bellman", "heuristic"), default="auto",
                    help="motor de timing de chips: auto usa WindowAssignmentPlanner determinista v2.2")
    ap.add_argument("--season-value-artifact",
                    help="ruta opcional al JSON mova-season-value-shadow-v1 para Bellman")
    ap.add_argument("--lookahead", type=int, default=6,
                    help="jornadas de calendario que el planificador considera anunciadas")
    ap.add_argument("--dry-run", action="store_true",
                    help="no persiste la decision en la traza")
    ap.add_argument("--out", help="ruta del acta; por defecto outputs/fpl/{season}/gwNN_decision.md")
    ap.add_argument(
        "--json-out",
        help="bundle máquina de baseline, do_nothing y alternativa; no reemplaza el acta",
    )
    ap.add_argument(
        "--strategy-shadow",
        choices=("season_fixture_h3", "season_value_v2"),
        help=(
            "añade un contrafactual no ejecutable del proyector fixture-a-fixture; "
            "no cambia selected_candidate_key"
        ),
    )
    ap.add_argument("--season-value-shadow-manifest")
    ap.add_argument("--season-value-shadow-sha256")
    ap.add_argument(
        "--strategy-shadow-state",
        help="envelope de la GW anterior con el ledger virtual de ambos brazos",
    )
    ap.add_argument(
        "--strategy-shadow-state-sha256",
        help="SHA-256 esperado del archivo indicado por --strategy-shadow-state",
    )
    ap.add_argument(
        "--strategy-shadow-uncertainty-artifact",
        help="NPZ sin pickle del calibrador discreto, usado solo en shadow",
    )
    ap.add_argument(
        "--strategy-shadow-uncertainty-sha256",
        help="SHA-256 esperado del calibrador discreto",
    )
    ap.add_argument(
        "--as-of",
        help="timestamp UTC sellado para replay; por defecto usa el reloj actual",
    )
    return ap


def main() -> None:
    ap = build_parser()
    args = ap.parse_args()
    if args.delivery_scope and args.chips:
        ap.error('bounded lineup delivery cannot enable chips')

    t0 = time.time()
    emitida = (
        datetime.fromisoformat(args.as_of.replace("Z", "+00:00")).astimezone(timezone.utc)
        if args.as_of else datetime.now(timezone.utc)
    )

    print(f"[1/5] Leyendo estado publico de FPL (solo GET)...")
    if args.snapshot_dir:
        from mova_fpl.cli.collect_live import load_snapshot
        from mova_fpl.data.snapshot import load_element_summaries, load_event_history
        snapshot_path = Path(args.snapshot_dir)
        boot, fx, _ = load_snapshot(snapshot_path)
        event_history = (
            load_event_history(snapshot_path, boot, args.gw)
            if args.history_state == "append_closed" else {}
        )
        element_summaries = (
            load_element_summaries(snapshot_path, boot, fx, event_history)
            if args.history_state == "append_closed" else {}
        )
    else:
        boot, fx = live.bootstrap(), live.fixtures()
        event_history = (
            {gw: live.event_live(gw) for gw in live.settled_gws(boot, args.gw)}
            if args.history_state == "append_closed" else {}
        )
        element_summaries = (
            {element: live.element_summary(element)
             for element in live.historical_team_mismatches(boot, fx, event_history)}
            if args.history_state == "append_closed" else {}
        )
    tope = args.gw + max(1, args.horizon) - 1
    roster = live.roster(boot, fx, args.season, args.gw)
    calendario = live.team_schedule(fx, boot, args.gw, tope)
    equipos = live.teams(boot)
    limite = live.deadline(boot, args.gw)
    print(f"      {len(roster)} jugadores · {roster['team'].nunique()} clubes · "
          f"deadline {limite}")
    lesionados = int((roster["disponibilidad"] < 1.0).sum())
    print(f"      {lesionados} con el parte medico tocado (lesion, duda, sancion)")

    print(f"[2/5] Cargando estado causal y modelos...")
    store = Store()
    previous_history = store.as_of(HISTORICO_HASTA, 39)
    current_quality = {"rows": 0, "gws": []}
    if args.history_state == "append_closed":
        current_history, current_quality = live.closed_history(
            boot, fx, event_history, args.season, args.gw,
            element_summaries=element_summaries,
        )
        historia = pd.concat([previous_history, current_history], ignore_index=True)
    else:
        historia = previous_history
    modelos = {"minutes": load("minutes", args.minutes_version),
               "points": load("points", args.version)}
    temporadas_modelo = sorted(set(modelos["minutes"].metadata.get("temporadas", ()))
                               | set(modelos["points"].metadata.get("temporadas", ())))
    print(f"      {len(previous_history):,} filas de {HISTORICO_HASTA} + "
          f"{current_quality['rows']:,} filas actuales asentadas "
          f"({current_quality['gws']}) · modelos ajustados con "
          f"{len(temporadas_modelo)} temporadas")

    print(f"[3/5] Proyectando xP por componentes...")
    research, roster, xp, desglose, rinfo = _projection_with_research(
        args, roster,
        lambda r, disp: points_projection(historia, r, modelos, args.season,
                                          con_desglose=True, equipos=equipos,
                                          disponibilidad=disp))
    candidatos = _candidates(roster, xp)
    print(f"      {len(candidatos)} candidatos · xP maximo {float(xp.max()):.2f}")

    print(f"[4/5] Optimizando (politica {args.policy}, horizonte {args.horizon})...")
    rules_mod = get_rules(args.season)
    cfg = Config(policy=args.policy, projector="points", model_version=args.version,
                 horizon=args.horizon, top_k=args.top_k, time_limit=600,
                 chip_policy="planner" if args.chips else "none",
                 structure_lookahead=args.lookahead,
                 transfer_penalty=1.0 if str(args.version).startswith("2.") else 0.0,
                 max_hits=0 if args.delivery_scope else 2,
                 current_transfer_limit=0 if args.delivery_scope else None)

    fixture_sched = live.fixture_schedule(fx, boot, args.gw, tope)
    horizon_sd = None
    horizon_projection_mode = "fallback_repeated"
    if not fixture_sched.empty and hasattr(modelos["points"], "prepare_history"):
        from mova_fpl.engine.projection import fixture_horizon_projection

        fproj = fixture_horizon_projection(
            history=historia, roster=roster, modelos=modelos,
            season=args.season, gw=args.gw, horizon=tope - args.gw + 1,
            decay=cfg.decay, schedule=fixture_sched,
            disponibilidad=roster["disponibilidad"].to_numpy(),
        )
        matriz = fproj.horizon_xp
        horizon_sd = fproj.horizon_sd
        horizon_projection_mode = "fixture_by_fixture"
    else:
        matriz = build_xp_matrix(candidatos, calendario, args.gw, tope - args.gw + 1)

    equipo = _estado_equipo(args, boot, roster, rules_mod.SQUAD)
    base_state = State(
        season=args.season, gw=args.gw, candidates=candidatos,
        squad=equipo["squad"], free_transfers=equipo["free_transfers"],
        bank=equipo["bank"], rules=rules_mod.SQUAD, horizon_xp=matriz,
        horizon_sd=horizon_sd,
        chips=rules_mod.CHIPS if args.chips else None,
        chips_used=equipo["chips_used"],
        schedule=live.team_schedule(fx, boot, args.gw,
                                    args.gw + args.lookahead) if args.chips else {},
    )
    raw_matriz = None
    if research is not None:
        from mova_fpl.agent import contract, research as research_mod

        raw_matriz = build_xp_matrix(rinfo["raw_candidates"], calendario, args.gw,
                                     tope - args.gw + 1)
        # p_play ya esta en la proyeccion; aqui van multiplicadores, vetos y chips.
        base_state = contract.apply(base_state, research.intervention)
        matriz = base_state.horizon_xp
        print(f"      research: {contract.describe(research.intervention)}")
    estado = base_state

    veredicto = None
    planner_provenance = None
    bb_vs_hold = None
    if args.chips:
        solo = _planner_chips(estado, research)
        ocfg_chip = optimizer_config(cfg, len(matriz))
        planner_mode = getattr(args, "chip_planner", "auto")
        if planner_mode in {"auto", "window"} and horizon_projection_mode == "fixture_by_fixture":
            from mova_fpl.engine.chip_matrix import plan_window_assignment
            # Los chips de un solo uso (TC/FH/BB) se comparan sobre xP sin descuento
            # de horizonte de transferencias (cfg.decay=0.84); BB aplica su propia
            # friccion leve (0.98/GW) dentro de build_chips_matrix.
            decay_val = float(cfg.decay) if 0.0 < float(cfg.decay) <= 1.0 else 1.0
            matriz_chips = {
                int(g): {
                    el: float(val) / (decay_val ** max(0, int(g) - int(args.gw)))
                    for el, val in xpm.items()
                }
                for g, xpm in matriz.items()
            }
            veredicto = plan_window_assignment(estado, matriz_chips, solo=solo)
            planner_provenance = {
                "requested_mode": planner_mode,
                "planner_effective": "window_assignment",
                "artifact_path": None,
                "artifact_sha256": None,
                "selected_for_execution": True,
                "artifact_models": {"minutes": args.minutes_version, "points": args.version},
                "fallback_reason": None,
            }
        else:
            sv_model, planner_provenance = _load_season_value_with_provenance(
                args.season,
                planner_mode=planner_mode,
                explicit_path=getattr(args, "season_value_artifact", None),
            )
            if sv_model is not None:
                from mova_fpl.engine.season_value import plan_season_value
                veredicto = plan_season_value(estado, matriz, ocfg_chip, sv_model, solo=solo)
            else:
                pcfg = PlannerConfig(enabled=True, structure_lookahead=args.lookahead, solo=solo)
                veredicto = plan(estado, matriz, ocfg_chip, pcfg)
        print(f"      {veredicto.as_note()}")
        if "bench_boost" in estado.chips_available(args.gw):
            from mova_fpl.engine.chip_compare import compare_bench_boost
            p60_map = (
                dict(zip(desglose["element"].astype(int), desglose["p_60"].astype(float)))
                if "p_60" in desglose.columns else {}
            )
            bb_vs_hold = compare_bench_boost(
                estado, matriz, ocfg_chip,
                p60_by_element=p60_map,
                state_verified=bool(args.private_team_state),
            )
        chip = veredicto.chip
        if chip and chip not in solo and solo:  # defensa: jamas un chip vetado
            chip = None
        if chip:
            # union con lo ya permitido (allow_chips), no reemplazo
            permitido = frozenset(estado.chips_allowed.get(args.gw, ())) | {chip}
            estado = replace(estado, chips_allowed={**estado.chips_allowed,
                                                    args.gw: permitido})

    decision = decide(args.gw, estado, cfg)

    print(f"[5/5] Componiendo el acta...")
    det = desglose.set_index("element", drop=False)
    from mova_fpl.data.snapshot import event_context
    acta = render(decision, roster, det.loc[list(decision.squad_15)].reset_index(drop=True), {
        "season": args.season, "emitida": emitida.isoformat(timespec="seconds"),
        "deadline": limite, "policy": args.policy, "horizon": args.horizon,
        "v_minutes": args.minutes_version, "v_points": args.version, "git_sha": git_sha(),
        "rules": rules_mod.SQUAD, "dias_al_deadline": _dias(limite, emitida),
        "fuente": _fuente(args.team_id, args.snapshot_dir, args.private_team_state),
        "chip_verdict": veredicto, "chips_used": equipo["chips_used"],
        "catalogo_chips": rules_mod.CHIPS if args.chips else None,
        "equipo": equipo,
        "event_context": event_context(boot, fx, args.gw),
        # _engine_violations reconcilia compras/ventas con el precio FPL de
        # venta. El valor de mercado de una plantilla poseida no esta limitado
        # al presupuesto inicial aunque haya apreciado por encima de 100M.
        "check_budget": equipo.get("squad") is None,
    })

    destino = Path(args.out) if args.out else (
        ROOT / "outputs" / "fpl" / args.season / f"gw{args.gw:02d}_decision.md")
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_text(acta.texto, encoding="utf-8")

    if args.json_out:
        no_chip_state = replace(base_state, chips_allowed={})
        # Sin --chips `estado` ya es este mismo estado: reutiliza la solucion.
        no_chip = (decision if not args.chips and not base_state.chips_allowed
                   else decide(args.gw, no_chip_state, cfg))
        owned = frozenset(
            player.element for player in (base_state.squad.players if base_state.squad else ())
        )
        hold = decide(
            args.gw,
            # lock_in y lock_out sobre el mismo jugador hacen el MILP infactible:
            # el vetado se queda fuera del lock_in y el hold puede venderlo.
            replace(no_chip_state, lock_in=owned - frozenset(no_chip_state.lock_out)),
            cfg,
        ) if owned else no_chip
        do_nothing = _do_nothing_decision(
            base_state, tuple(equipo.get("current_picks") or ())
        ) or hold
        alternative = no_chip if no_chip.fingerprint() != decision.fingerprint() else hold
        event = event_context(boot, fx, args.gw)
        report_sha = hashlib.sha256(destino.read_bytes()).hexdigest()
        payload = {
            "schema": "mova-live-decision-candidates-v1",
            "season": args.season,
            "gw": args.gw,
            "selected_candidate_key": "milp_baseline",
            "candidates": [
                _candidate("do_nothing", "Estado observado sin cambios", do_nothing, base_state),
                _candidate("milp_baseline", "MILP + planner vigente", decision, estado),
                _candidate(
                    "primary_alternative",
                    "MILP sin chip" if alternative is no_chip else "Conservar plantilla y optimizar XI",
                    alternative,
                    no_chip_state,
                ),
            ],
            "team_state": {
                "source": equipo.get("source"),
                "fingerprint": equipo.get("fingerprint"),
                "free_transfers": equipo.get("free_transfers"),
                "bank": equipo.get("bank"),
                "squad_size": len(equipo["squad"].players) if equipo.get("squad") else 0,
                "chips_available": list(equipo.get("chips_available") or ()),
            },
            "event_context": event,
            "engine": {
                "delivery_scope": args.delivery_scope,
                "policy": args.policy,
                "horizon": args.horizon,
                "horizon_projection_mode": horizon_projection_mode,
                "points_model_version": args.version,
                "minutes_model_version": args.minutes_version,
                "history_state": args.history_state,
                "previous_history_rows": int(len(previous_history)),
                "current_history": current_quality,
                "git_sha": git_sha(),
            },
            "chip_planner": planner_provenance,
            "chip_verdict": (
                {
                    "gw": veredicto.gw,
                    "chip": veredicto.chip,
                    "value": round(float(veredicto.value), 2),
                    "threshold": round(float(veredicto.threshold), 2),
                    "reason": veredicto.reason,
                    "candidates": {k: round(float(v), 2) for k, v in veredicto.candidates.items()},
                    "evidence": veredicto.evidence,
                } if veredicto is not None else None
            ),
            "bb_vs_hold": bb_vs_hold,
            "report_artifact": {"path": str(destino), "sha256": report_sha},
        }
        if research is not None:
            names = {c.element: c.name for c in candidatos}
            xp_final = (base_state.horizon_xp or {}).get(
                args.gw, {c.element: c.xp for c in candidatos})
            xp_before = (raw_matriz or {}).get(args.gw, rinfo["xp_raw_by_el"])
            payload["interventions"] = {
                "schema": "mova-research-report-v1",
                "applied": research.intervention.to_dict(),
                "p_play": {str(k): v for k, v in sorted(research.p_play.items())},
                "extra_milp_solves": 0,
                "adjustments": research_mod.adjustment_report(
                    research, names=names, model_availability=rinfo["model_avail"],
                    xp_raw=xp_before, xp_final=xp_final),
                "plan_rescore": {
                    "note": "misma decision (milp_baseline) puntuada con xP crudo vs con "
                            "research; es cambio de proyeccion, NO ganancia de decision",
                    "expected_points_raw_xp": round(
                        research_mod.rescore(decision, xp_before), 2),
                    "expected_points_research_xp": round(
                        research_mod.rescore(decision, xp_final), 2),
                },
            }
        if args.strategy_shadow == "season_value_v2":
            from mova_fpl.cli.season_value_shadow import build_shadow
            try:
                payload["strategy_shadow"] = build_shadow(
                    season=args.season, gw=args.gw, cfg=cfg, fx=fx, boot=boot,
                    base_state=base_state, history=historia, roster=roster, models=modelos,
                    manifest_path=args.season_value_shadow_manifest,
                    manifest_sha256=args.season_value_shadow_sha256,
                    prior_path=args.strategy_shadow_state,
                    prior_sha256=args.strategy_shadow_state_sha256,
                )
            except Exception as exc:
                payload["strategy_shadow"] = {
                    "schema": "mova-strategy-shadow-v1", "experiment_id": "EXP-MOVA-2026-021",
                    "strategy_key": "season_value_v2", "status": "invalid",
                    "season": args.season, "gw": args.gw, "selected_for_execution": False,
                    "virtual_trajectory": True,
                    "error": {"type": type(exc).__name__, "detail": str(exc)[:500]},
                }
        elif args.strategy_shadow == "season_fixture_h3":
            try:
                payload["strategy_shadow"] = _build_strategy_shadow(
                    season=args.season, gw=args.gw, cfg=cfg,
                    candidatos=candidatos, fx=fx, boot=boot, base_state=base_state,
                    historia=historia, roster=roster, modelos=modelos,
                    prior_path=args.strategy_shadow_state,
                    prior_sha256=args.strategy_shadow_state_sha256,
                    uncertainty_artifact=args.strategy_shadow_uncertainty_artifact,
                    uncertainty_sha256=args.strategy_shadow_uncertainty_sha256,
                )
            except Exception as exc:  # noqa: BLE001 - shadow no derriba la decisión vigente
                payload["strategy_shadow"] = {
                    "schema": "mova-strategy-shadow-v1",
                    "experiment_id": "EXP-MOVA-2026-003",
                    "strategy_key": "season_fixture_h3",
                    "season": args.season,
                    "gw": int(args.gw),
                    "status": "invalid",
                    "selected_for_execution": False,
                    "virtual_trajectory": True,
                    "error": {"type": type(exc).__name__, "detail": str(exc)[:500]},
                }
        json_path = Path(args.json_out)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    if not args.dry_run:
        run_id = f"{args.season}-live-{args.policy}-h{args.horizon}"
        trace = TraceWriter()
        trace.start_run(run_id, args.season, "named", args.policy, args.horizon, 0,
                        {"live": True, "deadline": limite, "git_sha": git_sha()})
        trace.record_gw(run_id, decision, None, train_rows=len(historia), state="committed")
        print(f"      traza: {run_id} en estado committed")

    seg = time.time() - t0
    print(f"\n{'=' * 68}")
    print(f"  ACTA {args.season} GW{args.gw} · {'VALIDA' if acta.valida else 'INVALIDA'}")
    print(f"  xP del once (con capitan): {decision.expected_points:.1f}")
    if decision.chip:
        print(f"  CHIP: {decision.chip}")
    print(f"  coste £{acta.total:.1f}M · banco £{acta.banco:.1f}M")
    if not acta.valida:
        for v in acta.violaciones:
            print(f"    !! {v.code}: {v.detail}")
    print(f"  ciclo completo: {seg:.1f} s")
    print(f"{'=' * 68}")
    try:
        print(f"  {destino.relative_to(ROOT)}")
    except ValueError:                    # --out fuera del repo: se imprime entera
        print(f"  {destino}")


if __name__ == "__main__":
    main()
