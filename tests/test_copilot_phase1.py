"""Pruebas de Fase 1 (Spec Validada con GPT-6.2 Astra): WP-1 + WP-2."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

import mova_fpl.ops.analytics_service as analytics_service_module
from mova_fpl.cli.live import _load_season_value_with_provenance
from mova_fpl.engine.chip_compare import compare_bench_boost
from mova_fpl.engine.season_value import SeasonValueModel, plan_season_value
from mova_fpl.engine.state import Candidate, State
from mova_fpl.rules.base import Position, Squad, SquadPlayer
from mova_fpl.ops.analytics_service import AnalyticsService
from mova_fpl.ops.collector.contracts import sha256_bytes
from mova_fpl.ops.config import RuntimeConfig
from mova_fpl.ops.db import OpsDB
from mova_fpl.optimizer.milp import OptimizerConfig
from mova_fpl.rules import get as get_rules


def _boot_and_fixtures(gw: int = 14):
    teams = [{"id": i, "name": f"T{i}", "short_name": f"T{i}"} for i in range(1, 21)]
    events = [
        {"id": g, "deadline_time": f"2026-10-{g:02d}T11:00:00Z",
         "finished": True, "data_checked": True}
        for g in range(1, gw)
    ]
    events.append({
        "id": gw, "deadline_time": "2026-12-05T11:00:00Z",
        "finished": False, "data_checked": False, "is_next": True,
    })
    boot = {
        "teams": teams, "events": events,
        "elements": [{
            "id": 1, "first_name": "Test", "second_name": "Player",
            "web_name": "Player", "team": 1, "element_type": 3,
            "now_cost": 55, "status": "a",
        }],
    }
    fixtures = [{
        "id": 200 + i, "event": gw, "team_h": i, "team_a": i + 10,
        "kickoff_time": "2026-12-05T15:00:00Z",
    } for i in range(1, 11)]
    return boot, fixtures


def test_wp1_projects_directly_from_data_service_without_tick_snapshot(tmp_path: Path, monkeypatch):
    boot, fixtures = _boot_and_fixtures(gw=14)
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    boot_b = json.dumps(boot).encode()
    fix_b = json.dumps(fixtures).encode()
    (raw_dir / "bootstrap-static.json").write_bytes(boot_b)
    (raw_dir / "fixtures.json").write_bytes(fix_b)
    manifest = {
        "schema": "mova-data-source-v1", "source": "fpl_official",
        "season": "2026-27",
        "started_at": "2026-12-03T14:59:00+00:00",
        "completed_at": "2026-12-03T15:00:00+00:00",
        "observed_at": "2026-12-03T15:00:00+00:00",
        "files": {
            "bootstrap-static.json": {"bytes": len(boot_b), "sha256": sha256_bytes(boot_b)},
            "fixtures.json": {"bytes": len(fix_b), "sha256": sha256_bytes(fix_b)},
        },
    }
    (raw_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    config = RuntimeConfig(
        ops_db=tmp_path / "ops.db", artifact_root=tmp_path / "artifacts",
        analytics_root=tmp_path / "analytics",
    )
    db = OpsDB(config.ops_db, enforce_version=False)
    db.migrate()
    # Sin fila en ops.source_snapshots (tick retirado)

    saved_keys: list[str] = []

    class FakeStore:
        def latest_fpl_artifact(self, *, season=None, as_of=None):
            assert season == "2026-27"
            assert as_of is not None
            return {
                "artifact_id": "art_ds_14", "artifact_path": str(raw_dir),
                "observed_at": datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc),
                "payload_sha256": "f" * 64,
            }

        def settled_event_history(self, season, settled_gws, *, as_of):
            hist = {g: {"elements": [{"id": 1, "stats": {"minutes": 90, "total_points": 5}, "explain": []}]}
                    for g in settled_gws}
            prov = {str(g): {"artifact_id": f"art_g{g}", "observed_at": as_of.isoformat(), "sha256": "a" * 64}
                    for g in settled_gws}
            return hist, prov

        def projection_by_key(self, key):
            return {"batch_id": "batch_reused", "player_count": 1, "variant": "baseline"} if key in saved_keys else None

        def save_projection(self, **kwargs):
            saved_keys.append(kwargs["idempotency_key"])
            return "batch_gw14", False

        def market_context(self, **_kwargs):
            return {"artifact_id": None, "context": [], "quality": {"coverage_ratio": 0.0, "minimum_bookmakers": 0}}

    monkeypatch.setattr(analytics_service_module, "project_snapshot", lambda **kw: {
        "rows": [{"element": 1, "player_name": "P", "position": "MID", "team": "T1",
                  "xp": 5.0, "p_play": 0.9, "p_60": 0.85, "components": {}}],
        "versions": {"minutes": "2.0.0", "points": "2.0.0", "projection_contract": "model-analytics-v2"},
        "history": {"state": "append_closed", "current": {"gws": list(range(1, 14))}},
    })
    monkeypatch.setattr(
        "mova_fpl.ops.model_release.resolve_active_model_bundle",
        lambda *_args: {"source": "env", "release_id": None,
                        "models": {"minutes": {"version": "2.0.0"}, "points": {"version": "2.0.0"}}},
    )

    svc = AnalyticsService(config, db)
    svc.store = FakeStore()
    now = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)
    r1 = svc.project(now)
    r2 = svc.project(now)

    assert r1["status"] == "completed"
    assert r1["gw"] == 14
    assert r1["history_input"]["source"] == "data_service_causal"
    assert r1["history_input"]["settled_gws"] == list(range(1, 14))
    assert r1["batches"][0]["status"] == "completed"
    # Gate Astra: replay idempotente del mismo manifiesto reutiliza batch
    assert r2["batches"][0]["status"] == "reused"


def test_wp1_rejects_capture_crossing_deadline(tmp_path: Path):
    boot, fixtures = _boot_and_fixtures(gw=14)
    raw_dir = tmp_path / "raw_late"
    raw_dir.mkdir()
    boot_b = json.dumps(boot).encode()
    fix_b = json.dumps(fixtures).encode()
    (raw_dir / "bootstrap-static.json").write_bytes(boot_b)
    (raw_dir / "fixtures.json").write_bytes(fix_b)
    # started_at antes del deadline, completed_at DESPUÉS del deadline (11:00Z)
    (raw_dir / "manifest.json").write_text(json.dumps({
        "started_at": "2026-12-05T10:59:50+00:00",
        "completed_at": "2026-12-05T11:00:05+00:00",
        "files": {
            "bootstrap-static.json": {"sha256": sha256_bytes(boot_b)},
            "fixtures.json": {"sha256": sha256_bytes(fix_b)},
        },
    }), encoding="utf-8")

    config = RuntimeConfig(ops_db=tmp_path / "ops.db", analytics_root=tmp_path / "analytics")
    db = OpsDB(config.ops_db, enforce_version=False)
    db.migrate()

    class LateStore:
        def latest_fpl_artifact(self, *, season=None, as_of=None):
            return {
                "artifact_id": "art_late", "artifact_path": str(raw_dir),
                "observed_at": datetime(2026, 12, 5, 10, 59, 50, tzinfo=timezone.utc),
            }

    svc = AnalyticsService(config, db)
    svc.store = LateStore()
    with pytest.raises(ValueError, match="fuera del corte predeadline"):
        svc.project(datetime(2026, 12, 5, 10, 59, 59, tzinfo=timezone.utc))


def test_wp1_isolates_project_failure_so_reconcile_still_runs(tmp_path: Path, monkeypatch):
    config = RuntimeConfig(
        ops_db=tmp_path / "ops.db", analytics_root=tmp_path / "analytics",
        analytics_lock_path=tmp_path / "analytics.lock",
    )
    monkeypatch.setattr(RuntimeConfig, "validate", lambda self: None)
    monkeypatch.setattr(RuntimeConfig, "validate_postgres", lambda self: None)
    monkeypatch.setattr(analytics_service_module, "postgres_migrate", lambda _cfg: {"applied": [], "latest": 28})
    db = OpsDB(config.ops_db, enforce_version=False)
    db.migrate()

    svc = AnalyticsService(config, db)
    monkeypatch.setattr(svc, "project", lambda _now: (_ for _ in ()).throw(FileNotFoundError("gw14 sin datos")))
    monkeypatch.setattr(svc, "reconcile", lambda: {"status": "completed", "evaluated": 1, "waiting": 0, "evaluations": []})
    monkeypatch.setattr(svc.store, "status", lambda: {"schema": "mova-analytics-service-status-v1", "status": "healthy"})

    out = svc.run("run", now=datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc))
    assert out["status"] == "partial_failure"
    assert out["phases"] == {"project": "failed", "reconcile": "completed"}
    assert out["reconciliation"]["evaluated"] == 1
    assert out["autonomous_closeouts"] == []
    with db.connect(readonly=True) as con:
        inc = con.execute(
            "SELECT status FROM incidents WHERE title='Analytics projection MOVA falló'"
        ).fetchone()
    assert inc is not None and inc["status"] == "open"


def test_wp2_provenance_and_verdict_evidence(tmp_path: Path):
    sv_path = tmp_path / "season-value-test.json"
    sv_path.write_text(json.dumps({
        "schema": "mova-season-value-shadow-v1",
        "season": "2026-27",
        "selected_for_execution": False,
        "models": {"minutes": {"version": "1.1.0"}, "points": {"version": "1.1.0"}},
        "season_value": {
            "version": "1.0.0",
            "metadata": {"train_seasons": ["2024-25", "2025-26"]},
            "samples": [{"season": "2025-26", "gw": g, "values": {"bench_boost": 8.0, "triple_captain": 6.0}}
                        for g in range(1, 39)],
        },
    }), encoding="utf-8")

    model, prov = _load_season_value_with_provenance("2026-27", planner_mode="auto", explicit_path=str(sv_path))
    assert model is not None
    assert prov["planner_effective"] == "bellman"
    assert prov["selected_for_execution"] is False
    assert len(prov["artifact_sha256"]) == 64
    assert prov["artifact_models"]["points"]["version"] == "1.1.0"

    none_model, none_prov = _load_season_value_with_provenance("2026-27", planner_mode="heuristic")
    assert none_model is None
    assert none_prov["fallback_reason"] == "explicit_heuristic_mode"


def test_wp2_bb_vs_hold_comparator_flags_sensitive_bench():
    rules = get_rules("2026-27")
    # Plantilla minima legal 15 jugadores (2 GKP, 5 DEF, 5 MID, 3 FWD)
    specs = (
        [(1, "GKP", "LEE", 5.0), (2, "GKP", "HUL", 4.5)]
        + [(3, "DEF", "LEE", 5.0), (4, "DEF", "LEE", 4.5), (5, "DEF", "ARS", 6.0),
           (6, "DEF", "LIV", 5.0), (7, "DEF", "BHA", 5.5)]
        + [(8, "MID", "LIV", 7.5), (9, "MID", "BOU", 6.5), (10, "MID", "NFO", 7.5),
           (11, "MID", "COV", 5.0), (12, "MID", "BHA", 5.0)]
        + [(13, "FWD", "MCI", 15.0), (14, "FWD", "BOU", 6.5), (15, "FWD", "AVL", 7.0)]
    )
    cands = tuple(
        Candidate(element=el, name=f"P{el}", position=Position[pos], team=tm, price=pr, xp=5.0)
        for el, pos, tm, pr in specs
    )
    squad = Squad(tuple(
        SquadPlayer(element=el, position=Position[pos], team=tm, price=pr, purchase_price=pr)
        for el, pos, tm, pr in specs
    ))
    xp_matrix = {
        14: {el: (3.2 if el in (1, 3, 4, 12) else 6.0 if el >= 13 else 5.0) for el, *_ in specs},
        15: {el: 4.0 for el, *_ in specs},
    }
    state = State(
        season="2026-27", gw=14, candidates=cands, squad=squad,
        free_transfers=2, bank=0.1, rules=rules.SQUAD,
        horizon_xp=xp_matrix, chips=rules.CHIPS, chips_used=(),
    )
    p60_map = {el: (0.45 if el == 4 else 0.90) for el, *_ in specs}
    report = compare_bench_boost(
        state, xp_matrix, OptimizerConfig(horizon=2, time_limit=10),
        p60_by_element=p60_map, state_verified=True,
    )
    assert report["schema"] == "mova-bb-vs-hold-v1"
    assert len(report["scenarios"]) == 3  # 0, 1, 2 FTs
    assert len(report["sensitivity"]) == 3  # 0.0, 1.5, 3.0 FT value
    assert report["verdict_stability"] in {"decisión sensible", "robust"}
    assert any("p_60" in r or "correlación" in r for r in report["reasons"])
