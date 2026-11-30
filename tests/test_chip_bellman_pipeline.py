"""Tests for Bellman chip planner wiring in cli/live.py and window pressure alerts in week_brief.py."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mova_fpl.cli.live import _load_season_value_model
from mova_fpl.engine.season_value import SeasonValueModel, plan_season_value
from mova_fpl.ops.week_brief import SECTIONS, acta_argv, derive_open_decisions
from mova_fpl.ops.config import RuntimeConfig


def _sample_sv_payload(train_season: str = "2024-25") -> dict:
    samples = []
    for gw in range(2, 20):
        samples.append({
            "season": train_season,
            "gw": gw,
            "values": {
                "bench_boost": 8.0 + (gw % 3),
                "free_hit": 5.0 + (gw % 4),
                "triple_captain": 6.5 + (gw % 3),
                "wildcard": 10.0 + (gw % 5),
            },
            "structure": {
                "bench_boost": 1.0,
                "free_hit": 1.0,
                "triple_captain": 1.0,
                "wildcard": 1.0,
            },
        })
    return {
        "schema": "mova-season-value-shadow-v1",
        "season": "2026-27",
        "season_value": {
            "version": "1.0.0",
            "samples": samples,
            "metadata": {
                "target_season": "2026-27",
                "train_seasons": [train_season],
            },
        },
    }


def test_load_season_value_model_auto_and_leakage_guard(tmp_path: Path):
    art = tmp_path / "season-value-1.0.0.json"
    art.write_text(json.dumps(_sample_sv_payload("2024-25")), encoding="utf-8")

    m = _load_season_value_model("2026-27", planner_mode="auto", explicit_path=str(art))
    assert isinstance(m, SeasonValueModel)
    assert len(m.samples) == 18

    # Heuristic mode disables Bellman
    assert _load_season_value_model("2026-27", planner_mode="heuristic", explicit_path=str(art)) is None

    # Leakage guard: reject artifact trained on target/future season
    future_art = tmp_path / "future.json"
    future_art.write_text(json.dumps(_sample_sv_payload("2026-27")), encoding="utf-8")
    assert _load_season_value_model("2026-27", planner_mode="auto", explicit_path=str(future_art)) is None

    # Missing file in bellman mode raises
    with pytest.raises(FileNotFoundError):
        _load_season_value_model("2026-27", planner_mode="bellman", explicit_path=str(tmp_path / "missing.json"))


def test_week_brief_emits_chips_window_pressure_and_passes_chip_planner(tmp_path: Path):
    sections = {name: {"status": "missing", "data": None} for name in SECTIONS}
    sections["snapshot"] = {"status": "ok", "data": {"season": "2026-27", "gw": 13}}
    sections["squad"] = {"status": "ok", "source": "private_state", "data": {
        "free_transfers": 4,
        "chips_available": ["3xc", "bboost", "freehit", "wildcard"],
        "players": [],
    }}
    sections["flags"] = {"status": "ok", "data": {"flagged": []}}
    sections["projections"] = {"status": "ok", "data": {"player_xp": {}}}
    sections["acta"] = {"status": "skipped", "data": {}}
    sections["research_signals"] = {"status": "ok", "data": {"conflicts": []}}
    items = derive_open_decisions(sections, gw=13)
    codes = {i["code"] for i in items}
    assert "chips_window_pressure" in codes
    item = next(i for i in items if i["code"] == "chips_window_pressure")
    assert item["detail"]["remaining_gws"] == 7
    assert item["detail"]["last_gw"] == 19

    # Also verify acta_argv includes --chip-planner auto when chips=True
    cfg = RuntimeConfig(season="2026-27")
    argv = acta_argv(cfg, gw=13, horizon=3, chips=True, versions={"minutes": "2.0.0", "points": "2.0.0"},
                     out_dir=tmp_path, private_state_dir=None)
    assert "--chips" in argv
    assert "--chip-planner" in argv
    assert argv[argv.index("--chip-planner") + 1] == "auto"
