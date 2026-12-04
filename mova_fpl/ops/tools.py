"""Catálogo estático de tools del modelo copiloto (v2.2 Analytics-as-a-Tool): `mova tools [--json]`.

Cada entrada describe un comando existente que el asistente puede invocar en una
sesión de GW. `argv` es un ejemplo concreto que parsea con el CLI real (lo
verifica `tests/test_tools_catalog.py`); `inputs` documenta los parámetros.
Ningún comando del CLI es `write-fpl`: esa clase solo la tiene la skill externa
`fpl-web-ops`, y solo con OK explícito del owner sobre un plan concreto.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

SCHEMA = "mova-tools-v1"
SIDE_EFFECTS = ("read", "write-memory", "write-fpl")
ENTRYPOINTS = ("mova", "python -m mova_fpl.cli.live", "skill")
AUDIT = (
    {"name": "--actor", "required": True},
    {"name": "--reason", "required": True},
    {"name": "--idempotency-key", "required": True},
)


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    argv: tuple[str, ...]
    summary: str
    side_effect: str
    output_schema: str | None
    needs_vps_data: bool = True
    inputs: tuple[dict, ...] = field(default_factory=tuple)
    entrypoint: str = "mova"
    notes: str | None = None

    def to_dict(self) -> dict:
        out = asdict(self)
        out["argv"] = list(self.argv)
        out["inputs"] = [dict(item) for item in self.inputs]
        out["command"] = (["mova", *self.argv] if self.entrypoint == "mova" else
                          ["python", "-m", "mova_fpl.cli.live", *self.argv]
                          if self.entrypoint.startswith("python") else [])
        return out


GW = {"name": "--gw", "type": "int", "required": True}

TOOLS: tuple[Tool, ...] = (
    # --- Analítica y decisión semanal (6) ---
    Tool("week.brief", ("week", "brief", "--gw", "14", "--json"),
         "Brief de la GW: ciclo, plantilla, flags, acta, razones y memoria. Nunca falla.",
         "read", "mova-week-brief-v1",
         inputs=(GW, {"name": "--json", "type": "flag"}, {"name": "--no-network", "type": "flag"},
                 {"name": "--no-acta", "type": "flag"}, {"name": "--chips", "type": "flag"},
                 {"name": "--horizon", "type": "int", "default": 3},
                 {"name": "--private-state-path"}, {"name": "--interventions"},
                 {"name": "--intervention-from-notes", "type": "flag"})),
    Tool("scout", ("scout", "--gw", "14", "--horizon", "4", "--json"),
         "Radar multi-GW de jugadores, reemplazos con selling_price y telemetría L5 (DefCon + WhoScored).",
         "read", "mova-scout-v1",
         inputs=(GW, {"name": "--horizon", "type": "int", "default": 4},
                 {"name": "--pos", "choices": ["GKP", "DEF", "MID", "FWD"]},
                 {"name": "--max-price", "type": "float"}, {"name": "--replace", "type": "str"},
                 {"name": "--private-state-path"}, {"name": "--top", "type": "int", "default": 20},
                 {"name": "--json", "type": "flag"})),
    Tool("market", ("market", "--gw", "14", "--json"),
         "Inteligencia de cuotas (power devig + Dixon-Coles), movimiento apertura->cierre y divergencia vs v2.",
         "read", "mova-market-intel-v1",
         inputs=(GW, {"name": "--min-books", "type": "int", "default": 5},
                 {"name": "--json", "type": "flag"})),
    Tool("chips", ("chips", "--gw", "14", "--lookahead", "6", "--json"),
         "Matriz determinista chip x GW en la ventana activa y asignación óptima sin colisiones.",
         "read", "mova-chips-matrix-v1",
         inputs=(GW, {"name": "--lookahead", "type": "int", "default": 6},
                 {"name": "--private-state-path"}, {"name": "--json", "type": "flag"})),
    Tool("acta.dry_run", ("week", "acta", "--gw", "14", "--horizon", "3", "--json"),
         "Acta MILP en dry-run (sin traza) con candidatos y comparador BB vs Hold.", "read",
         "mova-acta-dry-run-v1",
         inputs=(GW, {"name": "--json", "type": "flag"}, {"name": "--chips", "type": "flag"},
                 {"name": "--horizon", "type": "int", "default": 3},
                 {"name": "--private-state-path"}, {"name": "--interventions"},
                 {"name": "--intervention-from-notes", "type": "flag"},
                 {"name": "--require-private-state", "type": "flag"})),
    Tool("acta.commit", ("--season", "2026-27", "--gw", "14", "--horizon", "3", "--top-k", "30",
                         "--team-id", "3609854"),
         "Acta MILP que persiste la traza committed en trace.db.", "write-memory",
         "mova-live-decision-candidates-v1", entrypoint="python -m mova_fpl.cli.live",
         inputs=(GW, {"name": "--chips", "type": "flag"}, {"name": "--json-out"})),
    # --- Evaluación y memoria (6) ---
    Tool("eval.gw", ("eval", "gw", "--gw", "13", "--json"),
         "Auditoría dual post-GW: calibración del modelo separada de auditoría del owner (IN vs OUT neto).",
         "read", "mova-eval-gw-v1",
         inputs=(GW, {"name": "--json", "type": "flag"})),
    Tool("gw.close",
         ("gw", "close", "--gw", "13", "--actor", "julian", "--reason", "cierre GW13",
          "--idempotency-key", "gw-close:gw13"),
         "Cierra una GW finished+data_checked con picks públicos, puntos oficiales y nota decision.",
         "write-memory", "mova-gw-close-v1",
         inputs=(GW, {"name": "--dry-run", "type": "flag"}, *AUDIT)),
    Tool("private_state.import",
         ("private-state", "import", "--file", "/tmp/team-snapshot.json", "--actor", "julian",
          "--reason", "equipo leído del browser", "--idempotency-key", "private-import:gw14:1"),
         "Importa el equipo real leído en el browser (picks, bank, FT, chips) y lo sella.",
         "write-memory", "mova-private-import-v1",
         inputs=({"name": "--file", "default": "-"}, *AUDIT)),
    Tool("memory.read", ("memory", "read", "--gw", "14", "--json"),
         "Lee notas, lecciones y contexto consolidado de una GW.", "read", "mova-memory-v1",
         inputs=(GW, {"name": "--json", "type": "flag"})),
    Tool("memory.note.add",
         ("memory", "note", "add", "--gw", "14", "--kind", "decision",
          "--text", "XI aprobado", "--source", "owner", "--players-json", '{"captain": 1}',
          "--actor", "julian", "--reason", "OK en chat",
          "--idempotency-key", "note:gw14:decision:1", "--json"),
         "Añade una nota append-only (reason, owner_preference, hypothesis, constraint, post_mortem, decision).",
         "write-memory", "mova-strategy-note-v1",
         inputs=(GW, {"name": "--kind", "required": True,
                      "choices": ["reason", "owner_preference", "hypothesis", "constraint",
                                  "post_mortem", "decision"]},
                 {"name": "--text", "required": True},
                 {"name": "--source", "choices": ["owner", "assistant"]},
                 {"name": "--players-json", "type": "json|@file"}, {"name": "--supersedes"},
                 *AUDIT, {"name": "--json", "type": "flag"})),
    Tool("memory.note.list", ("memory", "note", "list", "--gw", "14", "--json"),
         "Lista notas registradas por GW/kind.", "read", "mova-strategy-note-v1",
         inputs=({"name": "--gw", "type": "int"}, {"name": "--kind"},
                 {"name": "--json", "type": "flag"})),
    # --- Operación base (9) ---
    Tool("tools", ("tools", "--json"), "Este catálogo curado (v2.2 Analytics-as-a-Tool).", "read",
         SCHEMA, needs_vps_data=False),
    Tool("status", ("status", "--json"), "Estado operativo consolidado.", "read",
         "mova-fpl-operator-v1"),
    Tool("safety", ("safety",), "¿Es seguro esperar? Autoridad y alertas.", "read",
         "mova-safety-summary-v1"),
    Tool("doctor", ("doctor", "--json", "--no-network"), "Diagnóstico verificable.", "read",
         "operator-doctor-v1", inputs=({"name": "--no-network", "type": "flag"},)),
    Tool("collect", ("collect", "fpl", "--force", "--actor", "julian", "--reason", "brief",
                     "--idempotency-key", "collect:gw14:1"),
         "Fuerza una recolección pública auditada (fpl, odds, schedule, events).", "write-memory",
         None, inputs=({"name": "source", "choices": ["all", "fpl", "odds", "schedule", "events"]}, *AUDIT)),
    Tool("analytics.project", ("analytics", "project"),
         "Sella proyección pre-deadline desde data-service.", "write-memory", None),
    Tool("analytics.reconcile", ("analytics", "reconcile"),
         "Evalúa GWs con data_checked.", "write-memory", None),
    Tool("model.status", ("model", "status"), "Bundle activo e interfaces disponibles.", "read", None),
    Tool("model.explain", ("model", "explain", "--batch-id", "batch_x", "--element", "1"),
         "Explica la proyección sellada de un jugador.", "read", None,
         inputs=({"name": "--batch-id", "required": True},
                 {"name": "--element", "type": "int", "required": True})),
    Tool("fpl-web-ops", (), "Aplica en fantasy.premierleague.com un plan ya aprobado por el "
         "owner y produce evidencia pre/post.", "write-fpl", None, entrypoint="skill",
         notes=".claude/skills/fpl-web-ops; solo con OK explícito de Julián"),
)


def catalog(operating_model: str | None = None) -> dict:
    return {
        "schema": SCHEMA,
        "operating_model": operating_model,
        "side_effects": list(SIDE_EFFECTS),
        "flow": ["eval.gw", "market", "scout", "chips", "week.brief", "acta.dry_run",
                 "owner_validation", "fpl-web-ops", "memory.note.add", "gw.close"],
        "gw_cycle": ["private_state.import", "market", "scout", "chips", "acta.dry_run", "gw.close"],
        "tools": [tool.to_dict() for tool in TOOLS],
    }


def render(payload: dict) -> str:
    lines = [f"MOVA tools · operating_model={payload['operating_model']}", ""]
    width = max(len(tool["name"]) for tool in payload["tools"])
    for tool in payload["tools"]:
        command = " ".join(tool["command"]) or f"skill {tool['name']}"
        lines.append(f"{tool['name']:<{width}}  [{tool['side_effect']:<12}] {command}")
        lines.append(f"{'':<{width}}  {tool['summary']}")
    return "\n".join(lines) + "\n"
