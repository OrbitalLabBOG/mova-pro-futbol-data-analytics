"""Punto de entrada único del control plane MOVA."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone

from mova_fpl.ops.api import serve
from mova_fpl.ops.backup import create_backup
from mova_fpl.ops.config import RuntimeConfig
from mova_fpl.ops.db import OpsDB, new_id, sha256_json
from mova_fpl.ops.logging import configure_logging
from mova_fpl.ops.operator import (
    build_doctor, build_safety, build_status, render_doctor, render_status,
)
from mova_fpl.ops.tick import LockBusy, TickRunner


def execution_stdin(fields: set[str]) -> dict:
    """Bounded host→worker transport; private state and lease token stay off argv."""
    try:
        raw = sys.stdin.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError()
        body = json.loads(raw)
        if not isinstance(body, dict) or set(body) != fields:
            raise ValueError()
        for key, value in body.items():
            if key == 'claim_token':
                if not isinstance(value, str) or not value.strip():
                    raise ValueError()
            elif not isinstance(value, dict):
                raise ValueError()
        return body
    except (ValueError, TypeError):
        raise SystemExit('invalid bounded execution input; contents withheld') from None


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="mova")
    root.add_argument("--log-level", default="INFO")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate")
    tick = commands.add_parser("tick")
    tick.add_argument("--force", action="store_true",
                      help="omite sólo la cadencia; conserva locks, gates y auditoría")
    tick.add_argument("--actor")
    tick.add_argument("--reason")
    tick.add_argument("--idempotency-key")
    commands.add_parser("serve")
    commands.add_parser("check")
    collect = commands.add_parser("collect", help="servicio autónomo de datos")
    collect.add_argument("source", choices=("all", "fpl", "odds", "schedule", "events"),
                         default="all", nargs="?")
    collect.add_argument("--force", action="store_true")
    collect.add_argument("--actor")
    collect.add_argument("--reason")
    collect.add_argument("--idempotency-key")
    data = commands.add_parser("data", help="estado y cobertura del data plane")
    data_commands = data.add_subparsers(dest="data_command", required=True)
    data_commands.add_parser("status")
    data_commands.add_parser("coverage")
    analytics = commands.add_parser("analytics", help="proyección, scorecards y drift")
    analytics_commands = analytics.add_subparsers(dest="analytics_command", required=True)
    analytics_run = analytics_commands.add_parser("run", help="proyecta y reconcilia jornadas cerradas")
    analytics_run.add_argument(
        "--with-legacy-closeout", action="store_true",
        help="habilita closeout y causal review heredados del harness (off por defecto)",
    )
    analytics_commands.add_parser("project", help="sella proyección pre-deadline")
    analytics_commands.add_parser("reconcile", help="evalúa GWs con data_checked")
    analytics_status = analytics_commands.add_parser("status", help="estado y scorecards")
    analytics_status.add_argument("--limit", type=int, default=20)
    model = commands.add_parser("model", help="train, predict, explain y evaluate tipados")
    model_commands = model.add_subparsers(dest="model_command", required=True)
    model_commands.add_parser("status", help="bundle activo e interfaces disponibles")
    model_train = model_commands.add_parser(
        "train", help="entrena un bundle candidato sin activarlo"
    )
    model_train.add_argument("--version", required=True)
    model_train.add_argument("--holdout", default="2025-26")
    model_train.add_argument("--architecture", choices=("baseline", "participation_v2", "v2"), default="baseline")
    model_explain = model_commands.add_parser(
        "explain", help="explica una proyección sellada por jugador"
    )
    model_explain.add_argument("--batch-id", required=True)
    model_explain.add_argument("--element", type=int, required=True)
    audited_model_commands = []
    for operation, help_text in (
        ("predict", "crea o reutiliza una proyección inmutable"),
        ("evaluate", "reconcilia scorecards finales pendientes"),
    ):
        audited_model_commands.append(model_commands.add_parser(operation, help=help_text))
    for command in [model_train, *audited_model_commands]:
        command.add_argument("--actor", required=True)
        command.add_argument("--reason", required=True)
        command.add_argument("--idempotency-key", required=True)
    review = commands.add_parser("review", help="settlement y feedback por gameweek")
    review_commands = review.add_subparsers(dest="review_command", required=True)
    review_gw = review_commands.add_parser("gw", help="cierra una GW asentada")
    review_gw.add_argument("--package", required=True, help="package manual versionado")
    review_gw.add_argument("--actor", required=True)
    review_gw.add_argument("--reason", required=True)
    review_gw.add_argument("--idempotency-key", required=True)
    review_status = review_commands.add_parser(
        "status", help="consulta settlement, feedback y propuestas"
    )
    review_status.add_argument("--gw", type=int, required=True)
    review_status.add_argument("--season")
    review_auto = review_commands.add_parser(
        "auto", help="clasifica causas sobre settlement + scorecard final"
    )
    review_auto.add_argument("--gw", type=int, required=True)
    review_auto.add_argument("--actor", required=True)
    review_auto.add_argument("--reason", required=True)
    review_auto.add_argument("--idempotency-key", required=True)
    review_settle_auto = review_commands.add_parser(
        "settle-auto", help="cierra una GW desde decisión y ejecución selladas"
    )
    review_settle_auto.add_argument("--gw", type=int, required=True)
    review_settle_auto.add_argument("--actor", required=True)
    review_settle_auto.add_argument("--reason", required=True)
    review_settle_auto.add_argument("--idempotency-key", required=True)
    improve = commands.add_parser(
        "improve", help="memoria, costos y gate de mejora continua"
    )
    improve_commands = improve.add_subparsers(dest="improve_command", required=True)
    improve_status = improve_commands.add_parser(
        "status", help="consulta propuestas, lecciones y uso/costo"
    )
    improve_status.add_argument("--season")
    improve_status.add_argument("--gw", type=int)
    transition = improve_commands.add_parser(
        "transition", help="evalúa una propuesta sin aplicar cambios al runtime"
    )
    transition.add_argument("--proposal-id", required=True)
    transition.add_argument("--to", choices=("testing", "accepted", "rejected"), required=True)
    transition.add_argument("--evidence", required=True)
    transition.add_argument("--actor", required=True)
    transition.add_argument("--reason", required=True)
    transition.add_argument("--idempotency-key", required=True)
    release = improve_commands.add_parser(
        "release", help="promueve bundles de modelos con shadow y rollback"
    )
    release_commands = release.add_subparsers(dest="release_command", required=True)
    release_commands.add_parser("status", help="estado, eventos y puntero activo")
    release_prepare = release_commands.add_parser(
        "prepare", help="sella un candidato ligado a una propuesta aceptada"
    )
    release_prepare.add_argument("--proposal-id", required=True)
    release_prepare.add_argument("--manifest", required=True)
    for command in (release_prepare,):
        command.add_argument("--actor", required=True)
        command.add_argument("--reason", required=True)
        command.add_argument("--idempotency-key", required=True)
    for operation in ("shadow", "promote", "rollback"):
        command = release_commands.add_parser(operation)
        command.add_argument("--release-id", required=True)
        command.add_argument("--actor", required=True)
        command.add_argument("--reason", required=True)
        command.add_argument("--idempotency-key", required=True)
    cost = commands.add_parser("cost", help="presupuestos y uso de inferencia")
    cost_commands = cost.add_subparsers(dest="cost_command", required=True)
    cost_report = cost_commands.add_parser("report", help="uso por GW y mes")
    cost_report.add_argument("--season")
    cost_report.add_argument("--gw", type=int)
    cost_report.add_argument("--month", help="mes UTC YYYY-MM")
    allowance = cost_commands.add_parser("allowance", help="registrar presupuesto adicional autorizado para un ciclo y mes")
    allowance.add_argument("--cycle-id", required=True)
    allowance.add_argument("--tokens", type=int, required=True)
    allowance.add_argument("--uses", type=int, default=0, help="usos adicionales de la campaña; no borra usos consumidos")
    allowance.add_argument("--actor", required=True)
    allowance.add_argument("--reason", required=True)
    allowance.add_argument("--idempotency-key", required=True)
    cost_overrun = cost_commands.add_parser(
        "overrun", help="transiciona la revisión durable de un overrun por job"
    )
    cost_overrun.add_argument("--reservation-id", required=True)
    cost_overrun.add_argument("--to", choices=("reviewed", "resolved", "waived"),
                              required=True)
    cost_overrun.add_argument(
        "--action", choices=("optimize_prompt", "reduce_scope", "adjust_limit",
                             "verified_followup", "accept_variance"), required=True,
    )
    cost_overrun.add_argument("--followup-reservation-id")
    cost_overrun.add_argument("--actor", required=True)
    cost_overrun.add_argument("--reason", required=True)
    cost_overrun.add_argument("--idempotency-key", required=True)
    harness = commands.add_parser(
        "harness", help="calidad, costo y autonomía del sistema agentic"
    )
    harness_commands = harness.add_subparsers(dest="harness_command", required=True)
    harness_commands.add_parser(
        "scorecard", help="evaluación read-only consolidada del harness"
    )
    harness_commands.add_parser(
        "workflow", help="estado y dependencias del ciclo agentic vigente"
    )
    strategy = commands.add_parser(
        "strategy", help="plan, manifiesto e investigación verificable"
    )
    strategy_commands = strategy.add_subparsers(dest="strategy_command", required=True)
    strategy_commands.add_parser("status", help="estado estratégico del ciclo vigente")
    strategy_commands.add_parser("prepare", help="sella el manifiesto del ciclo")
    plan = strategy_commands.add_parser("plan", help="activa un plan de temporada")
    plan.add_argument("--file", required=True)
    plan.add_argument("--actor", required=True)
    plan.add_argument("--reason", required=True)
    acceptance = strategy_commands.add_parser("acceptance", help="cohorte prospectiva ADR-011")
    acceptance.add_argument("operation", choices=("contract", "register", "amend", "status"))
    acceptance.add_argument("--file")
    acceptance.add_argument("--actor")
    acceptance.add_argument("--reason")
    acceptance.add_argument("--idempotency-key")
    acceptance.add_argument("--campaign", action="store_true", help="contrato prospectivo de campaña v2")
    research = strategy_commands.add_parser("research", help="opera la cola de investigación")
    research.add_argument("operation", choices=("due", "coverage", "enqueue", "experiment", "reconcile-experiment", "import", "resolve-conflict"))
    research.add_argument("--agent-version", action="append")
    research.add_argument("--run-id")
    research.add_argument("--conflict-id")
    research.add_argument("--cycle-id")
    research.add_argument("--document-id", action="append")
    research.add_argument("--force", action="store_true")
    research.add_argument("--actor")
    research.add_argument("--reason")
    research.add_argument("--idempotency-key")
    deliberate = strategy_commands.add_parser(
        "deliberate", help="opera Strategist + Critic sobre el último envelope"
    )
    deliberate.add_argument("operation", choices=("status", "enqueue", "import"))
    attempts = strategy_commands.add_parser(
        "attempts", help="importa y consulta recibos inmutables del worker"
    )
    attempts.add_argument("operation", choices=("status", "import", "authorize"))
    execute = commands.add_parser(
        "execute", help="plan de ejecución y preflight determinista"
    )
    execute_commands = execute.add_subparsers(dest="execute_command", required=True)
    execute_commands.add_parser("status", help="consulta planes y gates recientes")
    reconcile_execution=execute_commands.add_parser('reconcile-unchanged',help='resuelve incertidumbre R2 con dos estados autenticados intactos; no escribe FPL')
    reconcile_execution.add_argument('--execution-id',required=True)
    reconcile_execution.add_argument('--actor',required=True)
    reconcile_execution.add_argument('--reason',required=True)
    reconcile_execution.add_argument('--idempotency-key',required=True)
    rehearsal = execute_commands.add_parser(
        "rehearsal", help="registra evidencia sellada de un ensayo browser read-only"
    )
    rehearsal.add_argument("--file", required=True)
    rehearsal.add_argument("--actor", required=True)
    rehearsal.add_argument("--reason", required=True)
    rehearsal.add_argument("--idempotency-key", required=True)
    captaincy_probe = execute_commands.add_parser(
        "rehearsal-captaincy-probe",
        help="sella e importa un probe vivo sanitizado de capitanía",
    )
    captaincy_probe.add_argument("--source", required=True)
    captaincy_probe.add_argument("--cycle-id", required=True)
    captaincy_probe.add_argument("--actor", required=True)
    captaincy_probe.add_argument("--reason", required=True)
    captaincy_probe.add_argument("--idempotency-key", required=True)
    capability_probe = execute_commands.add_parser(
        "rehearsal-capability-probe",
        help="sella e importa un probe vivo sanitizado de lineup o R3",
    )
    capability_probe.add_argument("--source", required=True)
    capability_probe.add_argument("--cycle-id", required=True)
    capability_probe.add_argument("--capability", choices=("lineup", "r3"), required=True)
    capability_probe.add_argument("--actor", required=True)
    capability_probe.add_argument("--reason", required=True)
    capability_probe.add_argument("--idempotency-key", required=True)
    manual_verified = execute_commands.add_parser(
        "record-manual", help="registra una ejecución humana R2/A2 o R3/A3 ya verificada"
    )
    manual_verified.add_argument("--package", required=True)
    manual_verified.add_argument("--actor", required=True)
    manual_verified.add_argument("--reason", required=True)
    manual_verified.add_argument("--idempotency-key", required=True)
    manual_package = execute_commands.add_parser(
        "manual-package",
        help="ensambla y valida el paquete manual v2 para record-manual; no escribe FPL",
    )
    manual_package.add_argument("--gw", type=int, required=True)
    manual_package.add_argument("--season")
    manual_package.add_argument("--approved-by", required=True)
    manual_package.add_argument("--approved-at", required=True,
                                help="RFC3339 del OK explícito del owner")
    manual_package.add_argument("--operations", action="append", required=True,
                                help="lineup,captaincy,transfers,hits,chip")
    manual_package.add_argument("--pre-state", required=True,
                                help="snapshot privado sellado antes de aplicar")
    manual_package.add_argument("--post-state", required=True,
                                help="snapshot privado sellado después del reload")
    manual_package.add_argument("--evidence", required=True,
                                help="evidencia browser bajo MOVA_ARTIFACT_ROOT")
    manual_package.add_argument("--rationale", required=True)
    manual_package.add_argument("--started-at")
    manual_package.add_argument("--finished-at")
    manual_package.add_argument("--expires-at")
    manual_package.add_argument("--chip", choices=("wildcard", "freehit", "bboost", "3xc"))
    manual_package.add_argument("--hits", type=int)
    manual_package.add_argument("--out")
    manual_package.add_argument("--overwrite", action="store_true")
    preflight = execute_commands.add_parser(
        "preflight", help="sella el diff y evalúa autorización sin operar el browser"
    )
    preflight.add_argument("--actor", required=True)
    preflight.add_argument("--reason", required=True)
    preflight.add_argument("--idempotency-key", required=True)
    dispatch = execute_commands.add_parser("dispatch", help="prepare a bounded scheduled delivery")
    dispatch.add_argument("--actor", required=True)
    dispatch.add_argument("--reason", required=True)
    dispatch.add_argument("--check-only", action="store_true")
    dispatch.add_argument("--proof", action="store_true", help="requires a cycle-bound owner approval expiring within one hour")
    prepare_execution = execute_commands.add_parser(
        "prepare", help="reserva una ejecución apply-once autorizada"
    )
    prepare_execution.add_argument("--plan-id", required=True)
    prepare_execution.add_argument("--adapter", choices=("disabled", "browser"),
                                   default="disabled")
    prepare_execution.add_argument("--actor", required=True)
    prepare_execution.add_argument("--reason", required=True)
    prepare_execution.add_argument("--idempotency-key", required=True)
    claim_execution = execute_commands.add_parser(
        "claim", help="concede un lease único y emite el token sólo por stdout"
    )
    claim_execution.add_argument("--execution-id", required=True)
    claim_execution.add_argument("--actor", required=True)
    claim_execution.add_argument("--reason", required=True)
    claim_execution.add_argument("--lease-seconds", type=int, default=300)
    ui_plan = execute_commands.add_parser(
        "ui-plan", help="compila el plan DOM contra pre-state y probe sanitizado"
    )
    ui_plan.add_argument("--execution-id", required=True)
    ui_source = ui_plan.add_mutually_exclusive_group(required=True)
    ui_source.add_argument("--pre-state")
    ui_source.add_argument("--input-stdin", action="store_true")
    ui_plan.add_argument("--dom-probe")
    begin_execution = execute_commands.add_parser(
        "begin", help="marca el límite de write ambiguity después de validar pre-state"
    )
    begin_execution.add_argument("--execution-id", required=True)
    begin_execution.add_argument("--pre-state")
    begin_execution.add_argument("--actor", required=True)
    begin_execution.add_argument("--reason", required=True)
    begin_input = begin_execution.add_mutually_exclusive_group(required=True)
    begin_input.add_argument("--claim-token-stdin", action="store_true")
    begin_input.add_argument("--input-stdin", action="store_true")
    finalize_execution = execute_commands.add_parser(
        "finalize", help="verifica el GET post-reload y sella evidencia"
    )
    finalize_execution.add_argument("--execution-id", required=True)
    finalize_execution.add_argument("--post-state")
    finalize_execution.add_argument("--actor", required=True)
    finalize_execution.add_argument("--reason", required=True)
    finalize_input = finalize_execution.add_mutually_exclusive_group(required=True)
    finalize_input.add_argument("--claim-token-stdin", action="store_true")
    finalize_input.add_argument("--input-stdin", action="store_true")
    fail_execution = execute_commands.add_parser(
        "fail", help="cierra fallo pre-write o write ambiguo sin reintento"
    )
    fail_execution.add_argument("--execution-id", required=True)
    fail_execution.add_argument("--classification", choices=("failed", "ambiguous"),
                                required=True)
    fail_execution.add_argument("--error-code", required=True)
    fail_execution.add_argument("--error-detail", required=True)
    fail_execution.add_argument("--actor", required=True)
    fail_execution.add_argument("--reason", required=True)
    fail_execution.add_argument("--claim-token-stdin", action="store_true", required=True)
    tools = commands.add_parser("tools", help="catálogo de tools del modelo copiloto")
    tools.add_argument("--json", action="store_true", dest="as_json")
    week = commands.add_parser("week", help="brief y acta de la GW para el copiloto")
    week_commands = week.add_subparsers(dest="week_command", required=True)
    week_brief = week_commands.add_parser(
        "brief", help="brief read-only; nunca falla por datos faltantes"
    )
    week_brief.add_argument("--gw", type=int, required=True)
    week_brief.add_argument("--json", action="store_true", dest="as_json")
    week_brief.add_argument("--no-network", action="store_true",
                            help="omite los GET públicos a FPL")
    week_brief.add_argument("--no-acta", action="store_true", help="no corre el acta MILP")
    week_brief.add_argument("--chips", action="store_true",
                            help="deja que el planificador proponga chips en el acta")
    week_brief.add_argument("--horizon", type=int, default=3)
    week_brief.add_argument("--capture-private-state", action="store_true",
                            help="captura estado privado (--force) antes del brief")
    week_acta = week_commands.add_parser(
        "acta", help="acta MILP dry-run (sin traza); parsea solo --json-out"
    )
    week_acta.add_argument("--gw", type=int, required=True)
    week_acta.add_argument("--chips", action="store_true")
    week_acta.add_argument("--horizon", type=int, default=3)
    week_acta.add_argument("--capture-private-state", action="store_true",
                           help="captura estado privado (--force) antes del acta")
    week_acta.add_argument("--json", action="store_true", dest="as_json",
                           help="salida JSON (ya es el formato por defecto)")
    week_acta.add_argument("--timeout", type=int, default=None,
                           help="segundos máximos del subprocess cli.live (default 600)")
    for target in (week_brief, week_acta):
        target.add_argument("--private-state-path",
                            help="directorio sellado del snapshot (salida de private-state "
                                 "import); evita la ventana de cadencia")
        target.add_argument("--interventions", metavar="FILE",
                            help="JSON de research (mova-research-adjustments-v1)")
        target.add_argument("--intervention-from-notes", action="store_true",
                            help="research desde notas de la GW con research_adjustment")
    week_acta.add_argument("--require-private-state", action="store_true",
                           help="falla si no hay estado privado o está vencido")
    gw_cmd = commands.add_parser("gw", help="ciclo de GW: cierre con picks públicos")
    gw_commands = gw_cmd.add_subparsers(dest="gw_command", required=True)
    gw_close = gw_commands.add_parser(
        "close", help="cierra la GW con picks públicos + nota decision (sin settle-auto)")
    gw_close.add_argument("--gw", type=int, required=True)
    gw_close.add_argument("--actor", required=True)
    gw_close.add_argument("--reason", required=True)
    gw_close.add_argument("--idempotency-key", required=True)
    gw_close.add_argument("--dry-run", action="store_true",
                          help="calcula las métricas sin escribir el post_mortem")
    memory = commands.add_parser("memory", help="memoria del copiloto por GW")
    memory_commands = memory.add_subparsers(dest="memory_command", required=True)
    memory_read = memory_commands.add_parser(
        "read", help="notas, lecciones, deliberación, intervenciones y ejecuciones"
    )
    memory_read.add_argument("--gw", type=int, required=True)
    memory_read.add_argument("--season")
    memory_read.add_argument("--json", action="store_true", dest="as_json",
                             help="salida JSON (ya es el formato por defecto)")
    note = memory_commands.add_parser("note", help="notas append-only")
    note_commands = note.add_subparsers(dest="note_command", required=True)
    note_add = note_commands.add_parser("add", help="añade una nota auditada")
    note_add.add_argument("--gw", type=int, required=True)
    note_add.add_argument("--season")
    note_add.add_argument("--kind", required=True, choices=(
        "reason", "owner_preference", "hypothesis", "constraint", "post_mortem", "decision",
    ))
    note_add.add_argument("--text", required=True)
    note_add.add_argument("--source", choices=("owner", "assistant"), default="assistant")
    note_add.add_argument("--players-json", help="JSON inline o @ruta")
    note_add.add_argument("--supersedes", help="note_id que esta nota reemplaza")
    note_add.add_argument("--actor", required=True)
    note_add.add_argument("--reason", required=True)
    note_add.add_argument("--idempotency-key", required=True)
    note_add.add_argument("--json", action="store_true", dest="as_json",
                          help="salida JSON (ya es el formato por defecto)")
    note_list = note_commands.add_parser("list", help="lista notas")
    note_list.add_argument("--gw", type=int)
    note_list.add_argument("--season")
    note_list.add_argument("--kind", action="append")
    note_list.add_argument("--limit", type=int, default=200)
    note_list.add_argument("--json", action="store_true", dest="as_json",
                           help="salida JSON (ya es el formato por defecto)")
    ev = commands.add_parser("eval", help="auditoria dual post-GW (modelo vs manager)")
    ev_commands = ev.add_subparsers(dest="eval_command", required=True)
    ev_gw = ev_commands.add_parser("gw", help="evalua calibracion v2 y decisiones/fichajes de una GW")
    ev_gw.add_argument("--gw", type=int, required=True)
    ev_gw.add_argument("--season")
    ev_gw.add_argument("--json", action="store_true", dest="as_json")

    mkt = commands.add_parser("market", help="inteligencia de cuotas, movimiento y divergencia vs v2")
    mkt.add_argument("--gw", type=int, required=True)
    mkt.add_argument("--season")
    mkt.add_argument("--min-books", type=int, default=5)
    mkt.add_argument("--json", action="store_true", dest="as_json")

    sct = commands.add_parser("scout", help="radar multi-GW de jugadores, reemplazos y rol L5")
    sct.add_argument("--gw", type=int, required=True)
    sct.add_argument("--season")
    sct.add_argument("--horizon", type=int, default=4)
    sct.add_argument("--pos", choices=("GKP", "DEF", "MID", "FWD"))
    sct.add_argument("--max-price", type=float)
    sct.add_argument("--replace", help="element id o nombre del jugador saliente")
    sct.add_argument("--private-state-path", help="directorio private-state sellado")
    sct.add_argument("--top", type=int, default=20)
    sct.add_argument("--json", action="store_true", dest="as_json")

    chp = commands.add_parser("chips", help="matriz determinista de ventana y asignacion optima de chips")
    chp.add_argument("--gw", type=int, required=True)
    chp.add_argument("--season")
    chp.add_argument("--lookahead", type=int, default=6)
    chp.add_argument("--private-state-path", help="directorio private-state sellado")
    chp.add_argument("--json", action="store_true", dest="as_json")

    status = commands.add_parser("status", help="estado operativo consolidado")
    status.add_argument("--json", action="store_true", dest="as_json")
    cockpit = commands.add_parser(
        "cockpit", help="tablero read-only de funciones, costos y ciclo agentic"
    )
    cockpit.add_argument("--json", action="store_true", dest="as_json")
    cockpit.add_argument(
        "--watch", type=int, metavar="SECONDS",
        help="refresca la vista humana; mínimo 5 segundos",
    )
    triage = commands.add_parser(
        "triage", help="paquete read-only para diagnosticar un incidente"
    )
    triage.add_argument("--incident-id")
    triage.add_argument("--json", action="store_true", dest="as_json")
    commands.add_parser("safety", help="resumen read-only: ¿es seguro esperar?")
    alerts = commands.add_parser("alerts", help="entrega y reconocimiento de alertas")
    alert_commands = alerts.add_subparsers(dest="alerts_command", required=True)
    alert_commands.add_parser("status", help="estado sanitizado del outbox")
    alert_commands.add_parser("channel", help="estado sanitizado del canal externo")
    alert_test = alert_commands.add_parser(
        "test", help="live ping idempotente al destino externo configurado"
    )
    alert_test.add_argument("--actor", required=True)
    alert_test.add_argument("--reason", required=True)
    alert_test.add_argument("--idempotency-key", required=True)
    alert_commands.add_parser(
        "health", help="alerta única: fpl_official >6h unhealthy o disco <20 GiB"
    )
    alert_dispatch = alert_commands.add_parser("dispatch", help="entrega alertas vencidas")
    alert_dispatch.add_argument("--limit", type=int, default=20)
    alert_ack = alert_commands.add_parser("acknowledge", help="reconoce un incidente")
    alert_ack.add_argument("--incident-id", required=True)
    alert_ack.add_argument("--actor", required=True)
    alert_ack.add_argument("--reason", required=True)
    alert_retry = alert_commands.add_parser("retry", help="reabre un evento dead")
    alert_retry.add_argument("--outbox-id", required=True)
    alert_retry.add_argument("--actor", required=True)
    alert_retry.add_argument("--reason", required=True)
    maintenance = commands.add_parser("maintenance", help="mantenimiento seguro de artefactos")
    maintenance_commands = maintenance.add_subparsers(
        dest="maintenance_command", required=True
    )
    cleanup = maintenance_commands.add_parser(
        "cleanup", help="lista transitorios; sólo borra con --apply"
    )
    cleanup.add_argument("--older-than-seconds", type=int, default=86400)
    cleanup.add_argument("--apply", action="store_true")
    cleanup.add_argument("--actor")
    cleanup.add_argument("--reason")
    cleanup.add_argument("--idempotency-key")
    backup_cleanup = maintenance_commands.add_parser("backups", help="host-only bounded local backup retention")
    backup_cleanup.add_argument("--apply", action="store_true")
    backup_cleanup.add_argument("--actor")
    backup_cleanup.add_argument("--reason")
    backup_cleanup.add_argument("--idempotency-key")
    readiness = commands.add_parser(
        "readiness", help="gate consolidado de promoción de autonomía"
    )
    readiness.add_argument("--require-level", choices=("A0", "A1", "A2", "A3"))
    doctor = commands.add_parser("doctor", help="diagnóstico verificable del runtime")
    doctor.add_argument("--json", action="store_true", dest="as_json")
    doctor.add_argument("--no-network", action="store_true",
                        help="omite el GET de salud contra la API pública FPL")
    team_state = commands.add_parser("ingest-team-state")
    team_state.add_argument("--file", default="-", help="JSON sanitizado; '-' lee stdin")
    team_state.add_argument("--trigger", choices=("scheduled", "forced"),
                            default="scheduled")
    commands.add_parser("private-state-due")
    private_state = commands.add_parser(
        "private-state", help="estado privado del equipo on-demand (ADR-022)"
    )
    private_commands = private_state.add_subparsers(dest="private_state_command", required=True)
    private_capture = private_commands.add_parser(
        "capture", help="captura forzada vía collect-private-team-state.sh --force"
    )
    private_capture.add_argument("--force", action="store_true")
    private_capture.add_argument("--actor", required=True)
    private_capture.add_argument("--reason", required=True)
    private_capture.add_argument("--idempotency-key", required=True)
    private_import = private_commands.add_parser(
        "import", help="importa el equipo leído por el operador en el browser (JSON)"
    )
    private_import.add_argument("--file", default="-", help="JSON; '-' lee stdin")
    private_import.add_argument("--actor", required=True)
    private_import.add_argument("--reason", required=True)
    private_import.add_argument("--idempotency-key", required=True)
    incidents = commands.add_parser("incidents", help="mantenimiento de incidentes")
    incident_commands = incidents.add_subparsers(dest="incidents_command", required=True)
    close_obsolete = incident_commands.add_parser(
        "close-obsolete", help="cierra incidentes obsoletos del harness retirado (ADR-022)"
    )
    close_obsolete.add_argument("--actor", required=True)
    close_obsolete.add_argument("--reason", required=True)
    close_obsolete.add_argument("--idempotency-key", required=True)
    close_obsolete.add_argument("--dry-run", action="store_true")
    watchdog = commands.add_parser("watchdog")
    watchdog.add_argument("--max-age-seconds", type=int, default=1200)
    drill = commands.add_parser("drill", help="rehearsals herméticos de resiliencia")
    drill_commands = drill.add_subparsers(dest="drill_command", required=True)
    resilience = drill_commands.add_parser(
        "resilience", help="P0 scheduler, dedup, delivery y recovery"
    )
    resilience.add_argument("--actor", required=True)
    resilience.add_argument("--reason", required=True)
    resilience.add_argument("--idempotency-key", required=True)
    orchestration = drill_commands.add_parser(
        "orchestration",
        help="orden, fail-closed y deadline del grafo agentic sin IO externo",
    )
    orchestration.add_argument("--actor", required=True)
    orchestration.add_argument("--reason", required=True)
    orchestration.add_argument("--idempotency-key", required=True)
    alert_channel = drill_commands.add_parser(
        "alert-channel",
        help="payload, redacción y fallo del webhook sin IO externo",
    )
    alert_channel.add_argument("--actor", required=True)
    alert_channel.add_argument("--reason", required=True)
    alert_channel.add_argument("--idempotency-key", required=True)
    snapshot_drill = drill_commands.add_parser(
        "snapshot", help="rechazo hermético de snapshots alterados o inseguros"
    )
    snapshot_drill.add_argument("--actor", required=True)
    snapshot_drill.add_argument("--reason", required=True)
    snapshot_drill.add_argument("--idempotency-key", required=True)
    browser_drill = drill_commands.add_parser(
        "browser-failure",
        help="deriva DOM y guardado ambiguo en fixtures sin tocar FPL",
    )
    browser_drill.add_argument("--actor", required=True)
    browser_drill.add_argument("--reason", required=True)
    browser_drill.add_argument("--idempotency-key", required=True)
    host_drill = drill_commands.add_parser(
        "import-host", help="valida e importa evidencia allowlisted del host"
    )
    host_drill.add_argument("--file", required=True)
    host_drill.add_argument("--actor", required=True)
    host_drill.add_argument("--reason", required=True)
    host_drill.add_argument("--idempotency-key", required=True)
    host_drill.add_argument(
        "--scenario", choices=(
            "api_recovery", "postgres_recovery", "browser_recovery", "combined_recovery",
            "reboot_recovery",
            "offsite_restore",
        ),
        default="api_recovery",
    )
    host_status = drill_commands.add_parser(
        "host-status", help="consulta idempotencia antes de mutar un servicio host"
    )
    host_status.add_argument("--idempotency-key", required=True)
    host_status.add_argument(
        "--scenario", choices=(
            "api_recovery", "postgres_recovery", "browser_recovery", "combined_recovery",
            "reboot_recovery",
            "offsite_restore",
        ),
        default="api_recovery",
    )
    host_status.add_argument("--actor")
    host_status.add_argument("--reason")
    backup = commands.add_parser("backup")
    backup.add_argument("--retention-days", type=int, default=35, help="compatibility only; local deletion belongs to the bounded retention timer")
    backup.add_argument("--force", action="store_true",
                        help="crea captura adicional aunque exista backup en la hora")
    backup.add_argument("--actor")
    backup.add_argument("--reason")
    backup.add_argument("--idempotency-key")
    control = commands.add_parser("control")
    control.add_argument("key")
    control.add_argument("value", help="valor JSON, por ejemplo false o \"shadow\"")
    control.add_argument("--actor", required=True)
    control.add_argument("--reason", required=True)
    postgres = commands.add_parser("postgres", help="store PostgreSQL shadow HV1-02")
    postgres_commands = postgres.add_subparsers(dest="postgres_command", required=True)
    postgres_commands.add_parser("migrate", help="aplica migraciones inmutables")
    pg_import = postgres_commands.add_parser("import", help="importa snapshots SQLite")
    pg_import.add_argument("--actor", required=True)
    pg_import.add_argument("--reason", required=True)
    pg_import.add_argument("--idempotency-key", required=True)
    postgres_commands.add_parser("status", help="estado del store shadow")
    postgres_commands.add_parser("verify", help="revalida artefactos y conteos")
    postgres_commands.add_parser(
        "sync", help="import idempotente semanal del ciclo vigente"
    )
    pg_drill = postgres_commands.add_parser(
        "drill", help="ensaya cutover/rollback del read-path sin cambiar el writer"
    )
    pg_drill.add_argument("--actor", required=True)
    pg_drill.add_argument("--reason", required=True)
    pg_drill.add_argument("--idempotency-key", required=True)
    pg_roles = postgres_commands.add_parser(
        "roles", help="provisiona LOGIN app/readonly y verifica mínimos privilegios"
    )
    pg_roles.add_argument("--actor", required=True)
    pg_roles.add_argument("--reason", required=True)
    pg_roles.add_argument("--idempotency-key", required=True)
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    configure_logging(args.log_level)
    config = RuntimeConfig.from_env()
    if args.command != "doctor":
        config.validate()
    if args.command == "tools":
        from mova_fpl.ops.tools import catalog, render as render_tools

        payload = catalog(config.operating_model)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True)
              if args.as_json else render_tools(payload), end="" if not args.as_json else "\n")
        return 0

    if args.command == "private-state" and args.private_state_command == "import":
        from pathlib import Path
        from mova_fpl.ops.team_state import import_snapshot

        doc = json.loads(
            sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        )
        db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
        db.migrate()
        picks = doc.get("picks") if isinstance(doc, dict) else None
        element_types = None
        if picks and any("element_type" not in p and "pos" not in p for p in picks):
            from mova_fpl.ops.week_brief import PublicFPL

            boot = PublicFPL().bootstrap()  # GET público; solo para element_type
            element_types = {int(e["id"]): int(e["element_type"]) for e in boot["elements"]}

        def deadline_lookup(gw):
            cycle = db.cycle_row(config.season, gw)
            if cycle and cycle.get("deadline_at"):
                return cycle["deadline_at"]
            from mova_fpl.data.live import deadline
            from mova_fpl.ops.week_brief import PublicFPL

            return deadline(PublicFPL().bootstrap(), gw)

        payload = import_snapshot(config, db, doc, deadline_lookup=deadline_lookup,
                                  element_types=element_types, actor=args.actor,
                                  reason=args.reason, idempotency_key=args.idempotency_key)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
        return 0

    if args.command == "gw":
        from mova_fpl.ops.gw import UNSETTLED_EXIT, GWNotSettled, close_gw
        from mova_fpl.ops.week_brief import PublicFPL

        db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
        try:
            payload = close_gw(config, db, gw=args.gw, fetcher=PublicFPL(), actor=args.actor,
                               reason=args.reason, idempotency_key=args.idempotency_key,
                               write=not args.dry_run)
        except GWNotSettled as exc:
            print(json.dumps({"schema": "mova-gw-close-v1", "status": "unsettled",
                              "gw": args.gw, "detail": str(exc)}, ensure_ascii=False))
            return UNSETTLED_EXIT
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
        return 0

    if args.command == "private-state":
        from mova_fpl.ops.private_capture import capture

        payload = capture(actor=args.actor, reason=args.reason,
                          idempotency_key=args.idempotency_key, force=args.force)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0 if payload["status"] == "ok" else (payload.get("returncode") or 2)

    if args.command == "week":
        from mova_fpl.ops.week_brief import build_week_brief, render_week_brief, run_acta

        # Nunca crear ni migrar ops.db desde una lectura: sin archivo => db=None.
        db = (OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
              if config.ops_db.is_file() else None)
        capture_result = None
        if getattr(args, "capture_private_state", False):
            from mova_fpl.ops.private_capture import capture

            capture_result = capture(
                actor="mova-week", reason=f"capture previo a week {args.week_command} GW{args.gw}",
                idempotency_key=f"week-{args.week_command}:gw{args.gw}:capture", force=True,
            )
        from mova_fpl.ops import interventions as iv_mod

        research = None
        if args.interventions:
            research = iv_mod.load_file(args.interventions, gw=args.gw)
        if args.intervention_from_notes:
            research = iv_mod.merge_docs(
                iv_mod.doc_from_notes(db, season=config.season, gw=args.gw), research)
        options = {"private_state_path": args.private_state_path, "interventions": research}
        if args.week_command == "acta":
            if args.timeout:
                options["timeout"] = args.timeout
            payload = run_acta(config, db, gw=args.gw, horizon=args.horizon, chips=args.chips,
                               require_private_state=args.require_private_state, **options)
            if capture_result:
                payload["private_state_capture"] = capture_result
            print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
            return 0 if payload["status"] == "ok" else 2
        payload = build_week_brief(
            config, db, gw=args.gw, network=not args.no_network,
            run_acta_flag=not args.no_acta, chips=args.chips, horizon=args.horizon,
            acta_options=options,
        )
        if capture_result:
            payload["private_state_capture"] = capture_result
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
              if args.as_json else render_week_brief(payload), end="" if not args.as_json else "\n")
        return 0

    if args.command == "eval":
        from mova_fpl.analytics.tool_runner import run_eval_gw_tool
        from mova_fpl.ops.analytics_store import AnalyticsStore

        config.validate_postgres()
        db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
        payload = run_eval_gw_tool(
            store=AnalyticsStore(config), db=db,
            season=args.season or config.season, gw=args.gw, team_id=config.team_id,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=None if args.as_json else 2, default=str))
        return 0

    if args.command == "market":
        from mova_fpl.analytics.tool_runner import run_market_tool
        from mova_fpl.ops.analytics_store import AnalyticsStore

        config.validate_postgres()
        payload = run_market_tool(
            store=AnalyticsStore(config),
            season=args.season or config.season, gw=args.gw,
            min_books=args.min_books,
            minutes_version=config.analytics_minutes_version,
            points_version=config.analytics_points_version,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=None if args.as_json else 2, default=str))
        return 0

    if args.command == "scout":
        from mova_fpl.analytics.tool_runner import run_scout_tool
        from mova_fpl.ops.analytics_store import AnalyticsStore

        config.validate_postgres()
        payload = run_scout_tool(
            store=AnalyticsStore(config),
            season=args.season or config.season, gw=args.gw,
            horizon=args.horizon,
            minutes_version=config.analytics_minutes_version,
            points_version=config.analytics_points_version,
            position=args.pos, max_price=args.max_price,
            replace=args.replace, private_state_path=args.private_state_path,
            team_id=config.team_id, top_n=args.top,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=None if args.as_json else 2, default=str))
        return 0

    if args.command == "chips":
        from mova_fpl.analytics.tool_runner import run_chips_tool
        from mova_fpl.ops.analytics_store import AnalyticsStore

        config.validate_postgres()
        payload = run_chips_tool(
            store=AnalyticsStore(config),
            season=args.season or config.season, gw=args.gw,
            team_id=config.team_id, lookahead=args.lookahead,
            minutes_version=config.analytics_minutes_version,
            points_version=config.analytics_points_version,
            private_state_path=args.private_state_path,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=None if args.as_json else 2, default=str))
        return 0

    if args.command == "memory":
        from mova_fpl.ops.memory import add_note, list_notes, parse_players, read_memory

        db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
        season = args.season or config.season
        if args.memory_command == "read":
            payload = read_memory(db, season=season, gw=args.gw)
        elif args.note_command == "add":
            payload = add_note(
                db, season=season, gw=args.gw, kind=args.kind, text=args.text,
                players=parse_players(args.players_json), source=args.source,
                actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key, supersedes_note_id=args.supersedes,
            )
        else:
            payload = list_notes(db, season=season, gw=args.gw,
                                 kinds=tuple(args.kind or ()), limit=args.limit)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
        return 0

    if args.command == "execute" and args.execute_command == "manual-package":
        from pathlib import Path
        from mova_fpl.ops.manual_package import build_manual_package

        db = (OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
              if config.ops_db.is_file() else None)
        payload = build_manual_package(
            config, gw=args.gw, season=args.season, approved_by=args.approved_by,
            approved_at=args.approved_at, operations=args.operations,
            pre_state=Path(args.pre_state), post_state=Path(args.post_state),
            evidence=Path(args.evidence), rationale=args.rationale,
            started_at=args.started_at, finished_at=args.finished_at,
            expires_at=args.expires_at, chip=args.chip, hits=args.hits,
            out=Path(args.out) if args.out else None, overwrite=args.overwrite, db=db,
        )
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
        return 0

    if args.command == "postgres":
        from mova_fpl.postgres.importer import import_shadow, sync_shadow, verify_shadow
        from mova_fpl.postgres.store import migrate as postgres_migrate
        from mova_fpl.postgres.store import status as postgres_status

        config.validate_postgres()
        if args.postgres_command == "migrate":
            payload = postgres_migrate(config)
        elif args.postgres_command == "import":
            payload = import_shadow(
                config, actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        elif args.postgres_command == "status":
            payload = postgres_status(config)
        elif args.postgres_command == "sync":
            payload = sync_shadow(config)
        elif args.postgres_command == "drill":
            from mova_fpl.ops.postgres_cutover import run_cutover_drill

            db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
            payload = run_cutover_drill(
                config, db, actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        elif args.postgres_command == "roles":
            from mova_fpl.ops.postgres_roles import run_role_provision

            db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
            payload = run_role_provision(
                config, db, actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        else:
            payload = verify_shadow(config)
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return 1 if payload.get("status") in {"fail", "failed", "degraded"} else 0

    if args.command == "data":
        from mova_fpl.ops.collector.store import CollectorStore, publish_coverage

        config.validate_postgres()
        store = CollectorStore(config)
        payload = (store.coverage() if args.data_command == "coverage" else store.status())
        if args.data_command == "coverage":
            publish_coverage(config, payload)
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return 2 if payload.get("status") in {"degraded", "incomplete"} else 0

    if args.command == "analytics":
        from mova_fpl.ops.analytics_service import AnalyticsService
        from mova_fpl.ops.analytics_store import AnalyticsStore, publish_status

        config.validate_postgres()
        if args.analytics_command == "status":
            full = AnalyticsStore(config).status(limit=100)
            publish_status(config, full)
            payload = {**full,
                       "latest_scorecards": full["latest_scorecards"][:max(1, min(args.limit, 100))],
                       "latest_projection_batches": full["latest_projection_batches"][
                           :max(1, min(args.limit, 100))]}
        else:
            db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
            payload = AnalyticsService(config, db).run(
                args.analytics_command,
                with_legacy_closeout=bool(getattr(args, "with_legacy_closeout", False)),
            )
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return 2 if payload.get("status") in {"degraded", "alert", "partial_failure", "failed"} else 0

    if args.command == "model":
        from mova_fpl.ops.model_service import ModelOpsService

        db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
        service = ModelOpsService(config, db)
        if args.model_command == "status":
            config.validate_postgres()
            payload = service.status()
        elif args.model_command == "train":
            payload = service.train(
                version=args.version, holdout=args.holdout, actor=args.actor,
                reason=args.reason, idempotency_key=args.idempotency_key,
                architecture=args.architecture,
            )
        elif args.model_command == "explain":
            config.validate_postgres()
            payload = service.explain(batch_id=args.batch_id, element=args.element)
        else:
            config.validate_postgres()
            payload = getattr(service, args.model_command)(
                actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return 2 if payload.get("status") in {"degraded", "alert"} else 0

    if args.command == "review":
        db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
        if args.review_command == "status":
            payload = db.gameweek_review_status(args.season or config.season, args.gw)
        elif args.review_command == "auto":
            from mova_fpl.ops.causal_review import CausalReviewerService

            config.validate_postgres()
            payload = CausalReviewerService(config, db).run(
                gw=args.gw, actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        elif args.review_command == "settle-auto":
            from mova_fpl.ops.review import GameweekReviewService

            config.validate_postgres()
            payload = GameweekReviewService(config, db).run_autonomous(
                gw=args.gw, actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        else:
            from pathlib import Path
            from mova_fpl.ops.review import GameweekReviewService

            config.validate_postgres()
            payload = GameweekReviewService(config, db).run(
                package_path=Path(args.package), actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return 0

    if args.command == "improve":
        from pathlib import Path
        from mova_fpl.ops.improvement import ContinuousImprovementService

        db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
        service = ContinuousImprovementService(db)
        if args.improve_command == "status":
            payload = service.status(season=args.season, gw=args.gw)
        elif args.improve_command == "transition":
            payload = service.transition(
                proposal_id=args.proposal_id, to_status=args.to,
                evidence_path=Path(args.evidence), actor=args.actor,
                reason=args.reason, idempotency_key=args.idempotency_key,
            )
        else:
            from mova_fpl.ops.model_release import ModelReleaseService

            release = ModelReleaseService(config, db)
            if args.release_command == "status":
                payload = release.status()
            elif args.release_command == "prepare":
                payload = release.prepare(
                    proposal_id=args.proposal_id, manifest_path=Path(args.manifest),
                    actor=args.actor, reason=args.reason,
                    idempotency_key=args.idempotency_key,
                )
            else:
                payload = getattr(release, args.release_command)(
                    release_id=args.release_id, actor=args.actor, reason=args.reason,
                    idempotency_key=args.idempotency_key,
                )
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return 0

    if args.command == "cost":
        db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
        db.migrate()
        if args.cost_command == "allowance":
            payload = db.grant_agent_budget_allowance(cycle_id=args.cycle_id,tokens=args.tokens,uses=args.uses,
                actor=args.actor,reason=args.reason,idempotency_key=args.idempotency_key)
            print(json.dumps(payload, ensure_ascii=False))
            return 0
        if args.cost_command == "overrun":
            payload = db.transition_budget_overrun(
                args.reservation_id, to_status=args.to, action=args.action,
                followup_reservation_id=args.followup_reservation_id,
                actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
            print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
            return 0
        payload = db.cost_report(
            config.agent_budget_policy(), season=args.season or config.season,
            gw=args.gw, month=args.month,
        )
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return 2 if any(payload[key]["status"] == "exceeded"
                        for key in ("gameweek", "month")) else 0

    if args.command == "harness":
        db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
        if args.harness_command == "workflow":
            from mova_fpl.ops.orchestration import build_workflow

            payload = build_workflow(config, db)
            blocked = payload["verdict"] == "blocked"
        else:
            from mova_fpl.ops.harness_scorecard import build_scorecard

            payload = build_scorecard(config, db)
            blocked = payload["overall_status"] == "blocked"
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
        return 2 if blocked else 0

    if args.command == "strategy":
        from pathlib import Path
        from mova_fpl.ops.strategy import StrategicContextService

        db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
        service = StrategicContextService(config, db)
        if args.strategy_command == "status":
            payload = db.strategic_status()
        elif args.strategy_command == "prepare":
            payload = service.prepare()
        elif args.strategy_command == "plan":
            payload = service.activate_plan(
                json.loads(Path(args.file).read_text(encoding="utf-8")),
                actor=args.actor, reason=args.reason,
            )
        elif args.strategy_command == "acceptance":
            from mova_fpl.ops.research_acceptance import current_contract, register_cohort
            db.migrate()
            if args.operation == "contract":
                payload = current_contract(config, campaign=args.campaign)
            elif args.operation == "amend":
                from mova_fpl.ops.research_amendment import amend_cohort
                if not args.file:
                    raise ValueError("acceptance amend exige --file")
                payload = amend_cohort(db, config, json.loads(Path(args.file).read_text()),
                    actor=args.actor, reason=args.reason, idempotency_key=args.idempotency_key)
            elif args.operation == "register":
                if not args.file:
                    raise ValueError("acceptance register exige --file")
                payload = register_cohort(db, config,
                    json.loads(Path(args.file).read_text(encoding="utf-8")),
                    actor=args.actor, reason=args.reason, idempotency_key=args.idempotency_key)
            else:
                payload = db.research_acceptance(config)
        elif args.strategy_command == "deliberate":
            from mova_fpl.ops.deliberation import DecisionDeliberationService

            deliberation = DecisionDeliberationService(config, db)
            if args.operation == "status":
                payload = db.deliberation_status()
            elif args.operation == "enqueue":
                payload = deliberation.enqueue()
                print(json.dumps(payload, ensure_ascii=False, default=str))
                return 75 if payload.get("status") in {
                    "skipped", "accepted", "review_required", "blocked", "rejected"
                } else 0
            else:
                payload = deliberation.import_ready()
        elif args.strategy_command == "attempts":
            from mova_fpl.ops.agent_attempts import AgentAttemptService

            attempts = AgentAttemptService(config, db)
            if args.operation == "status":
                payload = attempts.status()
            elif args.operation == "authorize":
                payload = attempts.authorize_next()
                print(json.dumps(payload, ensure_ascii=False, default=str))
                return 0 if payload["status"] == "authorized" else 75
            else:
                payload = attempts.import_ready()
        elif args.operation == "due":
            payload = service.due()
            print(json.dumps(payload, ensure_ascii=False, default=str))
            return 0 if payload["due"] else 75
        elif args.operation == "reconcile-experiment":
            if not args.run_id or not re.fullmatch(r"research_[0-9a-f]{32}", args.run_id):
                raise ValueError("run-id experimental inválido")
            request_path = config.research_root / "quarantine" / f"{args.run_id}.request.json"
            request = json.loads(request_path.read_text())
            payload = db.release_undispatched_experiment(args.run_id, request,
                actor=args.actor, reason=args.reason)
        elif args.operation == "experiment":
            payload = service.enqueue_experiment(versions=args.agent_version or ["1.0.0", "1.1.0"],
                actor=args.actor, reason=args.reason, idempotency_key=args.idempotency_key)
        elif args.operation == "coverage":
            from mova_fpl.ops.research_campaign import progress
            payload = {**db.research_coverage(), "campaign": progress(config, db)}
        elif args.operation == "resolve-conflict":
            payload = db.resolve_research_conflict(
                args.conflict_id, cycle_id=args.cycle_id,
                document_ids=args.document_id, actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        elif args.operation == "enqueue":
            if args.force and not all((args.actor, args.reason, args.idempotency_key)):
                raise SystemExit(
                    "strategy research enqueue --force exige --actor, --reason "
                    "e --idempotency-key"
                )
            payload = service.enqueue(
                force=args.force, actor=args.actor or "mova-research",
                reason=args.reason, idempotency_key=args.idempotency_key,
                resume_run_id=args.run_id,
            )
            print(json.dumps(payload, ensure_ascii=False, default=str))
            return 75 if payload.get("status") == "skipped" else 0
        else:
            payload = service.import_ready()
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return 0

    if args.command == "execute":
        from pathlib import Path
        from mova_fpl.ops.execution import ExecutionService

        db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
        service = ExecutionService(config, db)
        if args.execute_command == "status":
            payload = service.status()
        elif args.execute_command == 'reconcile-unchanged':
            payload=service.reconcile_unchanged(execution_id=args.execution_id,actor=args.actor,
                reason=args.reason,idempotency_key=args.idempotency_key)
        elif args.execute_command == "rehearsal":
            payload = service.record_rehearsal(
                evidence_file=Path(args.file), actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        elif args.execute_command == "rehearsal-captaincy-probe":
            payload = service.record_captaincy_probe(
                source_file=Path(args.source), cycle_id=args.cycle_id, actor=args.actor,
                reason=args.reason, idempotency_key=args.idempotency_key,
            )
        elif args.execute_command == "rehearsal-capability-probe":
            payload = service.record_capability_probe(
                source_file=Path(args.source), cycle_id=args.cycle_id,
                capability=args.capability, actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        elif args.execute_command == "record-manual":
            from mova_fpl.ops.supervised import record

            payload = record(
                Path(args.package), actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        elif args.execute_command == "preflight":
            payload = service.preflight(
                actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        elif args.execute_command == "dispatch":
            from mova_fpl.ops.delivery import DeliveryService
            payload = DeliveryService(config, db).dispatch(
                actor=args.actor, reason=args.reason, check_only=args.check_only, proof=args.proof)
        elif args.execute_command == "prepare":
            payload = service.prepare(
                plan_id=args.plan_id, adapter=args.adapter, actor=args.actor,
                reason=args.reason, idempotency_key=args.idempotency_key,
            )
        elif args.execute_command == "claim":
            payload = service.claim(
                execution_id=args.execution_id, actor=args.actor, reason=args.reason,
                lease_seconds=args.lease_seconds,
            )
        elif args.execute_command == "ui-plan":
            if args.input_stdin:
                if args.dom_probe:
                    raise SystemExit('input-stdin cannot be combined with file inputs')
                state_input = execution_stdin({'pre_state', 'dom_probe'})
            else:
                if not args.dom_probe:
                    raise SystemExit('--dom-probe required with --pre-state')
                state_input = {'pre_state': json.loads(Path(args.pre_state).read_text(encoding='utf-8')),
                               'dom_probe': json.loads(Path(args.dom_probe).read_text(encoding='utf-8'))}
            payload = service.compile_ui_plan(
                execution_id=args.execution_id,
                pre_state=state_input['pre_state'], dom_probe=state_input['dom_probe'],
            )
        else:
            state_input = None
            if getattr(args, 'input_stdin', False):
                key = 'pre_state' if args.execute_command == 'begin' else 'post_state'
                if getattr(args, 'pre_state', None) or getattr(args, 'post_state', None):
                    raise SystemExit('input-stdin cannot be combined with file inputs')
                state_input = execution_stdin({'claim_token', key})
                claim_token = state_input['claim_token']
            else:
                if args.execute_command in {'begin', 'finalize'} and not (
                    getattr(args, 'pre_state', None) or getattr(args, 'post_state', None)):
                    raise SystemExit('state file required with claim-token-stdin')
                claim_token = sys.stdin.read().strip()
            if not claim_token:
                raise SystemExit("claim token requerido exclusivamente por stdin")
            if args.execute_command == "begin":
                payload = service.begin(
                    execution_id=args.execution_id, claim_token=claim_token,
                    pre_state=state_input['pre_state'] if state_input else json.loads(Path(args.pre_state).read_text(encoding="utf-8")),
                    actor=args.actor, reason=args.reason,
                )
            elif args.execute_command == "finalize":
                payload = service.finalize(
                    execution_id=args.execution_id, claim_token=claim_token,
                    post_state=state_input['post_state'] if state_input else json.loads(Path(args.post_state).read_text(encoding="utf-8")),
                    actor=args.actor, reason=args.reason,
                )
            else:
                payload = service.fail(
                    execution_id=args.execution_id, claim_token=claim_token,
                    ambiguous=args.classification == "ambiguous", actor=args.actor,
                    reason=args.reason, error_code=args.error_code,
                    error_detail=args.error_detail,
                )
        print(json.dumps(payload, ensure_ascii=False, default=str))
        if args.execute_command == 'dispatch':
            # Blocked/not-due is an expected scheduled observation, not a failed unit.
            return 0
        return 2 if payload.get("status") in {"ambiguous", "failed", "blocked"} else 0

    db = OpsDB(config.ops_db, minimum_version=config.sqlite_min_version)
    if args.command == "migrate":
        print(json.dumps({"applied": db.migrate(), "sqlite_version": db.sqlite_version}))
    elif args.command == "tick":
        if args.force and not all((args.actor, args.reason, args.idempotency_key)):
            raise SystemExit(
                "tick --force exige --actor, --reason y --idempotency-key"
            )
        try:
            print(json.dumps(TickRunner(config, db).run(
                force=args.force, actor=args.actor or "mova-ops", reason=args.reason,
                idempotency_key=args.idempotency_key,
            ), ensure_ascii=False, default=str))
        except LockBusy as exc:
            print(json.dumps({"status": "skipped", "reason": str(exc)}))
            return 75
    elif args.command == "collect":
        from mova_fpl.ops.collector.service import CollectorService

        if args.force and not all((args.actor, args.reason, args.idempotency_key)):
            raise SystemExit(
                "collect --force exige --actor, --reason y --idempotency-key"
            )
        try:
            payload = CollectorService(config, db).run(
                args.source, force=args.force, actor=args.actor or "mova-collector",
                reason=args.reason, idempotency_key=args.idempotency_key,
            )
            print(json.dumps(payload, ensure_ascii=False, default=str))
            if args.source == "all":
                try:  # ADR-022: única alerta ligera; nunca rompe el colector
                    from mova_fpl.ops.health_alert import run as run_health_alert
                    run_health_alert(config, db)
                except Exception:  # noqa: BLE001
                    pass
            return 2 if payload.get("status") == "degraded" else 0
        except LockBusy as exc:
            print(json.dumps({"status": "skipped", "reason": str(exc)}))
            return 75
    elif args.command == "serve":
        serve(config, db)
    elif args.command == "check":
        print(json.dumps({"integrity": db.quick_check(), "status": db.status()},
                         ensure_ascii=False, default=str))
    elif args.command == "status":
        payload = build_status(config, db)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
              if args.as_json else render_status(payload))
    elif args.command == "cockpit":
        from mova_fpl.ops.cockpit import build_cockpit, render_cockpit

        if args.watch is not None and args.watch < 5:
            raise SystemExit("cockpit --watch exige al menos 5 segundos")
        while True:
            payload = build_cockpit(config, db)
            output = (json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
                      if args.as_json else render_cockpit(payload))
            if args.watch is None:
                print(output)
                break
            print("\033[2J\033[H" + output, flush=True)
            try:
                time.sleep(args.watch)
            except KeyboardInterrupt:
                return 0
    elif args.command == "triage":
        from mova_fpl.ops.cockpit import build_triage, render_triage

        payload = build_triage(config, db, incident_id=args.incident_id)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
              if args.as_json else render_triage(payload))
    elif args.command == "safety":
        print(json.dumps(build_safety(config, db), ensure_ascii=False,
                         sort_keys=True, default=str))
    elif args.command == "alerts":
        db.migrate()
        if args.alerts_command == "status":
            payload = db.outbox_status()
        elif args.alerts_command == "channel":
            from mova_fpl.ops.alerts import channel_report
            payload = channel_report(config, db)
        elif args.alerts_command == "test":
            from mova_fpl.ops.alerts import live_ping
            payload = live_ping(
                config, db, actor=args.actor, reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        elif args.alerts_command == "health":
            from mova_fpl.ops.health_alert import run as run_health_alert
            payload = run_health_alert(config, db)
        elif args.alerts_command == "dispatch":
            from mova_fpl.ops.alerts import configured_sink, dispatch
            payload = dispatch(db, limit=args.limit, sink=configured_sink(config))
        elif args.alerts_command == "acknowledge":
            payload = db.acknowledge_incident(
                args.incident_id, actor=args.actor, reason=args.reason,
            )
        else:
            payload = db.retry_outbox(
                args.outbox_id, actor=args.actor, reason=args.reason,
            )
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
        if args.alerts_command == "test":
            return 0 if payload.get("status") in {"pass", "reused"} else 2
    elif args.command == "incidents":
        from mova_fpl.ops.incident_cleanup import close_obsolete

        db.migrate()
        print(json.dumps(close_obsolete(
            config, db, actor=args.actor, reason=args.reason,
            idempotency_key=args.idempotency_key, dry_run=args.dry_run,
        ), ensure_ascii=False, sort_keys=True, default=str))
    elif args.command == "maintenance":
        if args.maintenance_command == "backups":
            raise SystemExit("Use the root host mova facade for backup retention")
        from mova_fpl.ops.maintenance import cleanup

        if args.apply and not all((args.actor, args.reason, args.idempotency_key)):
            raise SystemExit(
                "maintenance cleanup --apply exige --actor, --reason y --idempotency-key"
            )
        if not args.apply:
            payload = cleanup(
                config.artifact_root, older_than_seconds=args.older_than_seconds,
            )
        else:
            correlation_id = new_id("corr")
            job_id, reused = db.start_job(
                "maintenance_cleanup", f"cleanup:{args.idempotency_key}", correlation_id,
            )
            if reused:
                payload = {"schema": "mova-maintenance-cleanup-v1", "status": "reused",
                           "job_id": job_id}
            else:
                try:
                    db.append_audit(
                        "maintenance_cleanup_requested", actor=args.actor, job_id=job_id,
                        subject_type="artifact_root", subject_id=str(config.artifact_root),
                        payload={"reason": args.reason,
                                 "older_than_seconds": args.older_than_seconds},
                    )
                    payload = cleanup(
                        config.artifact_root,
                        older_than_seconds=args.older_than_seconds, apply=True,
                    )
                except Exception as exc:
                    db.finish_job(job_id, "failed", error_code=type(exc).__name__,
                                  error_detail=str(exc)[:2000])
                    raise
                db.finish_job(job_id, "completed", output_sha256=sha256_json(payload),
                              metrics={key: payload[key] for key in (
                                  "candidate_count", "candidate_bytes", "removed_count",
                                  "removed_bytes",
                              )})
                payload["job_id"] = job_id
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
    elif args.command == "readiness":
        from mova_fpl.ops.readiness import LEVELS, build_readiness

        payload = build_readiness(config, db)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
        if args.require_level:
            observed = payload["activation"]["technical_eligible_level"]
            return 0 if LEVELS.index(observed) >= LEVELS.index(args.require_level) else 2
    elif args.command == "doctor":
        payload = build_doctor(config, db, network=not args.no_network)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
              if args.as_json else render_doctor(payload))
        return 1 if payload["summary"]["required_failures"] else 0
    elif args.command == "ingest-team-state":
        from pathlib import Path
        from mova_fpl.ops.team_state import ingest

        payload = json.loads(
            sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        )
        db.migrate()
        print(json.dumps(ingest(config, db, payload, trigger=args.trigger),
                         ensure_ascii=False, default=str))
    elif args.command == "private-state-due":
        from mova_fpl.ops.private_schedule import assess

        db.migrate()
        result = assess(config, db)
        print(json.dumps(result, ensure_ascii=False, default=str))
        if not result["due"]:
            return 75
    elif args.command == "watchdog":
        from mova_fpl.ops.watchdog import run
        from mova_fpl.ops.alerts import publish_channel_status

        try:
            payload = run(db, max_age_seconds=args.max_age_seconds, config=config)
            publish_channel_status(config)
        except Exception as exc:  # DB rota puede impedir persistir; journald conserva el fallo
            payload = {"schema": "mova-watchdog-v2", "status": "down",
                       "reason": "control_plane_unavailable",
                       "error_code": type(exc).__name__}
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
        if payload["status"] != "ok":
            return 1
    elif args.command == "drill":
        if args.drill_command == "host-status":
            if bool(args.actor) != bool(args.reason):
                raise ValueError("host-status actor y reason deben venir juntos")
            key = (
                f"host_recovery_drill:{args.scenario}:{args.idempotency_key}"
            )
            row = db.get_job_by_key(key)
            if not row and args.scenario == "api_recovery":
                # Compatibilidad con la única evidencia importada antes de
                # separar la identidad por escenario.
                row = db.get_job_by_key(
                    f"host_recovery_drill:{args.idempotency_key}"
                )
            if row and args.actor:
                identity = sha256_json({
                    "scenario": args.scenario, "actor": args.actor,
                    "reason": args.reason,
                    "idempotency_key": args.idempotency_key,
                })
                if row.get("input_sha256") not in (None, identity):
                    print(json.dumps({
                        "schema": "mova-host-drill-status-v1",
                        "status": "conflict", "scenario": args.scenario,
                        "error_code": "idempotency_identity_mismatch",
                    }, sort_keys=True))
                    return 2
            if not row:
                print(json.dumps({
                    "schema": "mova-host-drill-status-v1", "status": "due",
                    "scenario": args.scenario,
                }))
                return 75
            print(json.dumps({
                "schema": "mova-host-drill-status-v1", "status": row["status"],
                "scenario": args.scenario, "job_id": row["job_id"],
                "reused": row["status"] == "completed",
            }, sort_keys=True))
            return 0 if row["status"] == "completed" else 2
        correlation_id = new_id("corr")
        is_resilience = args.drill_command == "resilience"
        is_orchestration = args.drill_command == "orchestration"
        is_alert_channel = args.drill_command == "alert-channel"
        is_snapshot = args.drill_command == "snapshot"
        is_browser_failure = args.drill_command == "browser-failure"
        is_host = args.drill_command == "import-host"
        job_type = (
            "resilience_drill" if is_resilience else
            "orchestration_drill" if is_orchestration else
            "alert_channel_drill" if is_alert_channel else
            "snapshot_rejection_drill" if is_snapshot else
            "browser_failure_drill" if is_browser_failure else
            "host_recovery_drill"
        )
        schema = (
            "mova-resilience-drill-v1" if is_resilience else
            "mova-orchestration-drill-v1" if is_orchestration else
            "mova-alert-channel-drill-v1" if is_alert_channel else
            "mova-snapshot-rejection-drill-v1" if is_snapshot else
            "mova-browser-failure-drill-v1" if is_browser_failure else
            "mova-host-drill-v1"
        )
        scenario = (
            "scheduler_p0_recovery" if is_resilience else
            "agent_orchestration_deadline" if is_orchestration else
            "alert_channel_contract" if is_alert_channel else
            "snapshot_rejection" if is_snapshot else
            "dom_drift_ambiguous_save" if is_browser_failure else args.scenario
        )
        identity = sha256_json({
            "scenario": scenario, "actor": args.actor, "reason": args.reason,
            "idempotency_key": args.idempotency_key,
        })
        job_key = (f"{job_type}:{scenario}:{args.idempotency_key}" if is_host else
                   f"{job_type}:{args.idempotency_key}")
        job_id, reused = db.start_job(
            job_type, job_key, correlation_id, input_sha256=identity,
        )
        if reused:
            prior = db.get_job_by_key(job_key) or {}
            if prior.get("input_sha256") not in (None, identity):
                print(json.dumps({
                    "schema": schema, "status": "conflict",
                    "scenario": scenario,
                    "error_code": "idempotency_identity_mismatch",
                }, sort_keys=True))
                return 2
            prior_status = str(prior.get("status") or "unknown")
            print(json.dumps({"schema": schema, "status": (
                "reused" if prior_status == "completed" else prior_status
            ), "job_id": job_id}))
            if prior_status != "completed":
                return 2
        else:
            db.append_audit(
                f"{job_type}_requested", actor=args.actor,
                correlation_id=correlation_id, job_id=job_id,
                subject_type="drill", subject_id=scenario,
                payload={"reason": args.reason},
            )
            try:
                if is_resilience:
                    from mova_fpl.ops.watchdog import resilience_drill
                    payload = resilience_drill()
                elif is_orchestration:
                    from mova_fpl.ops.orchestration import orchestration_drill
                    payload = orchestration_drill()
                elif is_alert_channel:
                    from mova_fpl.ops.alerts import channel_drill
                    payload = channel_drill()
                elif is_snapshot:
                    from mova_fpl.ops.snapshot_drill import run as snapshot_rejection_drill
                    payload = snapshot_rejection_drill()
                elif is_browser_failure:
                    from mova_fpl.ops.browser_failure_drill import run as browser_failure_drill
                    payload = browser_failure_drill()
                else:
                    from pathlib import Path
                    from mova_fpl.ops.host_drill import import_evidence
                    payload = import_evidence(
                        config, Path(args.file), expected_scenario=scenario,
                    )
            except Exception as exc:
                db.finish_job(job_id, "failed", error_code=type(exc).__name__,
                              error_detail=str(exc)[:2000])
                raise
            result_status = "completed" if payload["status"] == "pass" else "failed"
            checks = payload["checks"]
            db.finish_job(
                job_id, result_status,
                output_sha256=payload.get("artifact_sha256") or sha256_json(payload),
                metrics={"scenario": payload.get("scenario") or "scheduler_p0_recovery",
                         "checks": len(checks), "passed": sum(checks.values()),
                         "revision": payload.get("revision"),
                         "evidence_finished_at": payload.get("finished_at"),
                         "downtime_seconds": payload.get("downtime_seconds")},
                error_code=None if result_status == "completed" else "DrillFailed",
            )
            print(json.dumps({"job_id": job_id, **payload}, ensure_ascii=False,
                             sort_keys=True, default=str))
            if result_status != "completed":
                return 1
    elif args.command == "backup":
        if args.force and not all((args.actor, args.reason, args.idempotency_key)):
            raise SystemExit(
                "backup --force exige --actor, --reason y --idempotency-key"
            )
        day = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")
        correlation_id = new_id("corr")
        job_key = (f"backup:forced:{args.idempotency_key}" if args.force
                   else f"backup:{day}")
        job_id, reused = db.start_job("backup", job_key, correlation_id)
        if reused:
            print(json.dumps({"status": "reused", "job_id": job_id}))
        else:
            try:
                if args.force:
                    db.append_audit(
                        "forced_backup_requested", actor=args.actor,
                        job_id=job_id, subject_type="backup", subject_id=job_id,
                        payload={"reason": args.reason,
                                 "idempotency_key": args.idempotency_key},
                    )
                result = create_backup(config, db, retention_days=args.retention_days)
            except Exception as exc:
                db.finish_job(job_id, "failed", error_code=type(exc).__name__,
                              error_detail=str(exc)[:2000])
                raise
            db.finish_job(job_id, "completed", output_sha256=sha256_json(result), metrics=result)
            print(json.dumps({"job_id": job_id, **result}, ensure_ascii=False, default=str))
    elif args.command == "control":
        value = json.loads(args.value)
        control_id = db.set_control(args.key, value, actor=args.actor, reason=args.reason)
        print(json.dumps({"control_id": control_id, "key": args.key, "value": value}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
