"""Servicio idempotente de proyección, reconciliación y drift por gameweek."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from mova_fpl.analytics import (
    assess_drift, evaluate_gameweek_for_season, project_snapshot, projection_signature,
)
from mova_fpl.data.snapshot import (
    load_element_summaries,
    load_event_history,
    load_snapshot,
)
from mova_fpl.ops.analytics_store import AnalyticsStore, publish_status
from mova_fpl.ops.collector.contracts import canonical_bytes, sha256_bytes, write_atomic
from mova_fpl.ops.db import new_id, sha256_json
from mova_fpl.ops.harness import Harness
from mova_fpl.ops.tick import exclusive_lock
from mova_fpl.postgres.store import migrate as postgres_migrate


def _sha(value: dict) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _next_event(boot: dict, now: datetime) -> dict | None:
    explicit = next((item for item in boot.get("events", []) if item.get("is_next")), None)
    candidates = [item for item in boot.get("events", [])
                  if datetime.fromisoformat(item["deadline_time"].replace("Z", "+00:00")) > now]
    return explicit or min(candidates, key=lambda item: item["deadline_time"], default=None)


class AnalyticsService:
    def __init__(self, config, db):
        self.config = config
        self.db = db
        self.store = AnalyticsStore(config)

    def run(self, action: str = "run", *, now: datetime | None = None,
            actor: str | None = None, reason: str | None = None,
            idempotency_key: str | None = None,
            with_legacy_closeout: bool = False) -> dict:
        if action not in {"run", "project", "reconcile"}:
            raise ValueError(f"acción analytics inválida: {action}")
        audit_values = (actor, reason, idempotency_key)
        if any(value is not None for value in audit_values) and not all(
            isinstance(value, str) and value.strip() for value in audit_values
        ):
            raise ValueError("actor, reason e idempotency_key deben venir juntos")
        current = now or datetime.now(timezone.utc)
        self.config.validate()
        self.config.validate_postgres()
        self.db.migrate()
        bucket = int(current.timestamp()) // 1800
        key = idempotency_key or f"analytics:{action}:{bucket}"
        correlation_id = new_id("corr")
        with exclusive_lock(self.config.analytics_lock_path):
            job_id, reused = self.db.start_job("model_analytics", key, correlation_id)
            if reused:
                existing = self.db.get_job_by_key(key) or {}
                if existing.get("status") == "completed":
                    self.db.resolve_incidents(
                        "Analytics service MOVA falló",
                        resolution=f"servicio recuperado por job exitoso {job_id}",
                        actor=actor or "mova-analytics",
                    )
                return {"status": "reused", "job_id": job_id}
            if actor is not None:
                self.db.append_audit(
                    "model_operation_requested", actor=actor,
                    correlation_id=correlation_id, job_id=job_id,
                    subject_type="model_operation", subject_id=action,
                    payload={"reason": reason, "idempotency_key": idempotency_key},
                )
            harness = Harness(self.db, job_id, correlation_id=correlation_id)
            try:
                harness.call("postgres_analytics_migrate", lambda: postgres_migrate(self.config))
                result: dict = {"status": "completed", "action": action, "phases": {}}
                phase_errors: dict[str, Exception] = {}

                if action in {"run", "project"}:
                    try:
                        proj = harness.call(
                            "analytics_project", lambda: self.project(current)
                        )
                        result["projection"] = proj
                        result["phases"]["project"] = proj.get("status", "completed")
                        if proj.get("status") in {"completed", "reused"}:
                            self.db.resolve_incidents(
                                "Analytics projection MOVA falló",
                                resolution=f"proyección recuperada por {job_id} (GW{proj.get('gw')})",
                                actor=actor or "mova-analytics",
                            )
                    except Exception as exc:
                        phase_errors["project"] = exc
                        result["projection"] = {
                            "status": "failed",
                            "error_code": type(exc).__name__,
                            "error": str(exc)[:1000],
                        }
                        result["phases"]["project"] = "failed"
                        self.db.open_incident_once(
                            "P2", "Analytics projection MOVA falló",
                            correlation_id=correlation_id, job_id=job_id,
                            detail={"error_code": type(exc).__name__,
                                    "error": str(exc)[:1000]},
                        )

                if action in {"run", "reconcile"}:
                    try:
                        rec = harness.call("analytics_reconcile", self.reconcile)
                        result["reconciliation"] = rec
                        result["phases"]["reconcile"] = rec.get("status", "completed")
                        self.db.resolve_incidents(
                            "Analytics reconcile MOVA falló",
                            resolution=f"reconciliación recuperada por {job_id}",
                            actor=actor or "mova-analytics",
                        )
                    except Exception as exc:
                        phase_errors["reconcile"] = exc
                        result["reconciliation"] = {
                            "status": "failed",
                            "error_code": type(exc).__name__,
                            "error": str(exc)[:1000],
                        }
                        result["phases"]["reconcile"] = "failed"
                        self.db.open_incident_once(
                            "P2", "Analytics reconcile MOVA falló",
                            correlation_id=correlation_id, job_id=job_id,
                            detail={"error_code": type(exc).__name__,
                                    "error": str(exc)[:1000]},
                        )

                state = self.store.status()
                state["last_run"] = result
                if with_legacy_closeout and action in {"run", "reconcile"} and "reconcile" not in phase_errors:
                    from mova_fpl.ops.review import GameweekReviewService

                    settlement_service = GameweekReviewService(self.config, self.db)
                    result["autonomous_closeouts"] = []
                    for gw in self.db.pending_autonomous_closeout_gws(self.config.season):
                        actual, _, checked = self.store.actual_frame(self.config.season, gw)
                        if actual.empty or not checked:
                            continue
                        try:
                            closeout = settlement_service.run_autonomous(
                                gw=gw, actor="mova-analytics",
                                reason="closeout automático posterior a settlement oficial",
                                idempotency_key=(
                                    f"autonomous-closeout:{self.config.season}:gw{gw}:v2"
                                ),
                            )
                            if (closeout.get("status") not in {"completed", "reused"}
                                    or self.db.gameweek_review_status(self.config.season, gw)["status"] != "closed"):
                                raise RuntimeError("closeout sin settlement durable")
                            self.db.resolve_incidents(
                                f"Closeout automático GW{gw} falló",
                                resolution=(
                                    f"closeout recuperado por {closeout.get('job_id', 'replay')}"
                                ),
                                actor="mova-analytics",
                            )
                        except Exception as exc:  # no invalida scorecards ya sellados
                            self.db.open_incident_once(
                                "P2", f"Closeout automático GW{gw} falló",
                                correlation_id=correlation_id,
                                detail={"error_code": type(exc).__name__,
                                        "error": str(exc)[:1000]},
                            )
                            closeout = {"status": "failed", "gw": gw,
                                        "error_code": type(exc).__name__}
                        result["autonomous_closeouts"].append(closeout)

                    from mova_fpl.ops.causal_review import CausalReviewerService

                    reviewer = CausalReviewerService(self.config, self.db)
                    result["causal_reviews"] = []
                    for gw in self.db.pending_causal_review_gws(self.config.season):
                        try:
                            causal = reviewer.run(
                                gw=gw, actor="mova-analytics",
                                reason="review causal posterior a scorecard final",
                                idempotency_key=f"causal:{self.config.season}:gw{gw}:v1",
                                analytics_state=state,
                            )
                        except Exception as exc:  # reviewer no invalida scorecards ya sellados
                            self.db.open_incident_once(
                                "P2", f"Causal review GW{gw} falló",
                                correlation_id=correlation_id,
                                detail={"error_code": type(exc).__name__,
                                        "error": str(exc)[:1000]},
                            )
                            causal = {"status": "failed", "gw": gw,
                                      "error_code": type(exc).__name__}
                        if causal.get("status") == "failed":
                            self.db.open_incident_once(
                                "P2", f"Causal review GW{gw} falló",
                                correlation_id=correlation_id,
                                detail={"job_id": causal.get("job_id"),
                                        "retry_exhausted": causal.get("retry_exhausted", False)},
                            )
                        result["causal_reviews"].append(causal)
                elif action in {"run", "reconcile"}:
                    result["autonomous_closeouts"] = []
                    result["causal_reviews"] = []

                if phase_errors:
                    result["status"] = (
                        "partial_failure" if len(phase_errors) < len(result["phases"])
                        else "failed"
                    )
                    state["last_run"] = result
                    publish_status(self.config, state)
                    result["analytics_status"] = state["status"]
                    first_phase, first_exc = next(iter(phase_errors.items()))
                    self.db.finish_job(
                        job_id, "failed",
                        error_code=type(first_exc).__name__,
                        error_detail=f"{first_phase}: {first_exc}"[:2000],
                        metrics=result,
                    )
                    if action != "run" or len(phase_errors) == len(result["phases"]):
                        raise first_exc
                    return {"job_id": job_id, "correlation_id": correlation_id, **result}

                state["last_run"] = result
                publish_status(self.config, state)
                result["analytics_status"] = state["status"]
                self.db.finish_job(job_id, "completed", output_sha256=sha256_json(result),
                                   metrics=result)
                self.db.resolve_incidents(
                    "Analytics service MOVA falló",
                    resolution=f"servicio recuperado por job exitoso {job_id}",
                    actor=actor or "mova-analytics",
                )
                return {"job_id": job_id, "correlation_id": correlation_id, **result}
            except Exception as exc:
                self.db.finish_job(job_id, "failed", error_code=type(exc).__name__,
                                   error_detail=str(exc)[:2000])
                self.db.open_incident_once(
                    "P2", "Analytics service MOVA falló", correlation_id=correlation_id,
                    job_id=job_id, detail={"error_code": type(exc).__name__,
                                           "error": str(exc)[:1000]},
                )
                raise

    def _latest_fpl_artifact(self, as_of: datetime) -> dict | None:
        try:
            return self.store.latest_fpl_artifact(
                season=self.config.season, as_of=as_of,
            )
        except TypeError:
            return self.store.latest_fpl_artifact()

    @staticmethod
    def _parse_utc(value) -> datetime:
        if isinstance(value, datetime):
            dt = value
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

    def _load_causal_from_data_service(
        self, *, directory: Path, artifact: dict, boot: dict, gw: int,
        as_of: datetime, deadline: datetime,
    ) -> tuple[dict[int, dict], dict, dict]:
        """Reconstruye el information set causal desde data-service (sin tick)."""
        manifest_path = directory / "manifest.json"
        artifact_manifest_sha = None
        completed_at = self._parse_utc(artifact["observed_at"])
        if manifest_path.is_file():
            manifest_bytes = manifest_path.read_bytes()
            artifact_manifest_sha = sha256_bytes(manifest_bytes)
            manifest = json.loads(manifest_bytes.decode("utf-8"))
            if manifest.get("completed_at"):
                completed_at = self._parse_utc(manifest["completed_at"])
            files_meta = manifest.get("files") or {}
            for required_name in ("bootstrap-static.json", "fixtures.json"):
                expected_sha = (files_meta.get(required_name) or {}).get("sha256")
                if expected_sha:
                    actual_sha = sha256_bytes((directory / required_name).read_bytes())
                    if actual_sha != expected_sha:
                        raise ValueError(
                            f"archivo {required_name} alterado respecto a manifest.json"
                        )
        if completed_at > as_of or completed_at >= deadline:
            raise ValueError(
                f"artefacto FPL fuera del corte predeadline (completed_at={completed_at.isoformat()})"
            )

        settled_gws = sorted(
            int(item["id"]) for item in boot.get("events", [])
            if int(item["id"]) < gw and item.get("data_checked")
        )
        event_history: dict[int, dict] = {}
        event_provenance: dict[str, dict] = {}
        if settled_gws and hasattr(self.store, "settled_event_history"):
            event_history, event_provenance = self.store.settled_event_history(
                self.config.season, settled_gws, as_of=as_of,
            )
        for past_gw in settled_gws:
            if past_gw in event_history:
                continue
            live_file = directory / f"event-live-gw{past_gw:02d}.json"
            if live_file.is_file():
                raw_bytes = live_file.read_bytes()
                event_history[past_gw] = json.loads(raw_bytes.decode("utf-8"))
                event_provenance[str(past_gw)] = {
                    "artifact_id": artifact["artifact_id"],
                    "observed_at": completed_at.isoformat(),
                    "sha256": sha256_bytes(raw_bytes),
                }
        missing_settled = [past_gw for past_gw in settled_gws if past_gw not in event_history]
        if missing_settled:
            raise FileNotFoundError(
                f"faltan event-live asentados en data-service para {self.config.season} "
                f"GWs {missing_settled}"
            )
        history_input = {
            "source": "data_service_causal",
            "artifact_id": artifact["artifact_id"],
            "completed_at": completed_at.isoformat(),
            "as_of": as_of.isoformat(),
            "manifest_sha256": artifact_manifest_sha,
            "payload_sha256": artifact.get("payload_sha256"),
            "settled_gws": sorted(event_history),
            "event_artifacts": event_provenance,
            "element_summaries": [],
        }
        return event_history, {}, history_input

    def project(self, now: datetime) -> dict:
        artifact = self._latest_fpl_artifact(now)
        if not artifact:
            return {"status": "skipped", "reason": "no_fpl_artifact"}
        directory = Path(artifact["artifact_path"])
        boot_path, fixtures_path = directory / "bootstrap-static.json", directory / "fixtures.json"
        if not boot_path.is_file() or not fixtures_path.is_file():
            raise FileNotFoundError("artifact FPL sin bootstrap-static.json o fixtures.json")
        boot = json.loads(boot_path.read_text(encoding="utf-8"))
        fixtures = json.loads(fixtures_path.read_text(encoding="utf-8"))
        event = _next_event(boot, now)
        if not event:
            return {"status": "skipped", "reason": "season_complete"}
        gw, cutoff = int(event["id"]), event["deadline_time"]
        deadline = self._parse_utc(cutoff)
        observed = self._parse_utc(artifact["observed_at"])
        if now >= deadline or observed >= deadline:
            return {"status": "skipped", "reason": "deadline_closed", "gw": gw}

        as_of = min(now, deadline)
        source_snapshot = self.db.latest_snapshot_for_event(self.config.season, gw)
        use_legacy_snapshot = False
        if source_snapshot:
            snap_observed = self._parse_utc(source_snapshot["captured_at"])
            if snap_observed <= as_of and snap_observed < deadline and snap_observed >= observed:
                use_legacy_snapshot = True

        if use_legacy_snapshot:
            source_directory = Path(source_snapshot["artifact_path"])
            manifest_path = source_directory / "manifest.json"
            if not manifest_path.is_file():
                raise FileNotFoundError("snapshot causal sin manifest.json")
            manifest_sha = sha256_bytes(manifest_path.read_bytes())
            if manifest_sha != source_snapshot["manifest_sha256"]:
                raise ValueError("manifest del snapshot causal alterado o corrupto")
            boot, fixtures, source_manifest = load_snapshot(source_directory)
            if (source_manifest.get("season") != self.config.season
                    or int(source_manifest.get("gw", -1)) != gw):
                raise ValueError("snapshot causal no corresponde a temporada/GW objetivo")
            event_history = load_event_history(source_directory, boot, gw)
            element_summaries = load_element_summaries(
                source_directory, boot, fixtures, event_history,
            )
            history_input = {
                "source": "legacy_tick_snapshot",
                "snapshot_id": source_snapshot["snapshot_id"],
                "captured_at": source_snapshot["captured_at"],
                "manifest_sha256": manifest_sha,
                "payload_sha256": source_snapshot["payload_sha256"],
                "settled_gws": sorted(event_history),
                "element_summaries": sorted(element_summaries),
            }
        else:
            event_history, element_summaries, history_input = (
                self._load_causal_from_data_service(
                    directory=directory, artifact=artifact, boot=boot,
                    gw=gw, as_of=as_of, deadline=deadline,
                )
            )

        from mova_fpl.ops.model_release import (
            resolve_active_model_bundle, verify_model_bundle,
        )

        active_bundle = resolve_active_model_bundle(self.config, self.db)
        active_minutes = active_bundle["models"]["minutes"]["version"]
        active_points = active_bundle["models"]["points"]["version"]

        output = self.config.analytics_root / "projections" / self.config.season / f"gw{gw:02d}"

        def identity(signature: dict, variant: str, extra: dict | None = None) -> dict:
            return {"input_artifact_id": artifact["artifact_id"],
                    "history_input": history_input,
                    "season": self.config.season, "gw": gw, "variant": variant,
                    **signature, **(extra or {})}

        def persist(projection: dict, variant: str, status: str,
                    identity_: dict) -> dict:
            idempotency_key = _sha(identity_)
            payload = {"schema": "mova-player-projections-v1", "identity": identity_,
                       "cutoff_at": cutoff, "generated_at": now.isoformat(),
                       "history": projection["history"],
                       "players": projection["rows"]}
            body = canonical_bytes(payload)
            path = output / f"{variant}-{idempotency_key[:12]}.json"
            write_atomic(path, body)
            batch_id, reused = self.store.save_projection(
                idempotency_key=idempotency_key, season=self.config.season, gw=gw,
                variant=variant, versions=projection["versions"], cutoff_at=cutoff,
                input_artifact_id=artifact["artifact_id"], manifest=identity_,
                rows=projection["rows"], status=status, artifact_path=str(path),
                artifact_sha256=sha256_bytes(body),
            )
            return {"status": "reused" if reused else "completed", "batch_id": batch_id,
                    "variant": variant, "players": len(projection["rows"])}

        def cached_or_project(variant: str, status: str, signature: dict,
                              extra: dict | None = None,
                              market_context: list[dict] | None = None) -> dict:
            identity_ = identity(signature, variant, extra)
            existing = self.store.projection_by_key(_sha(identity_))
            if existing:
                return {"status": "reused", "batch_id": existing["batch_id"],
                        "variant": variant, "players": existing["player_count"]}
            projection = project_snapshot(
                boot=boot, fixtures=fixtures, season=self.config.season, gw=gw,
                minutes_version=active_minutes,
                points_version=active_points,
                event_history=event_history,
                element_summaries=element_summaries,
                market_context=market_context,
            )
            return persist(projection, variant, status, identity_)

        market = self.store.market_context(
            fpl_artifact_id=artifact["artifact_id"], season=self.config.season,
            gw=gw, as_of=min(now, deadline),
        )
        quality = market["quality"]
        market_eligible = bool(
            market["artifact_id"]
            and quality["coverage_ratio"] >= 0.7
            and quality["minimum_bookmakers"] >= 5
        )
        if market_eligible:
            baseline_signature = projection_signature(
                active_minutes, active_points,
                market=True,
            )
            batches = [cached_or_project(
                "baseline", "approved", baseline_signature,
                {"market_artifact_id": market["artifact_id"],
                 "market_quality": quality},
                market_context=market["context"],
            )]
            odds_status = "promoted_baseline"
        else:
            baseline_signature = projection_signature(
                active_minutes, active_points,
                market=False,
            )
            batches = [cached_or_project("baseline", "approved", baseline_signature)]
            odds_status = "unavailable_or_incomplete"
        release_shadow = self.db.shadow_model_bundle_release()
        model_release_status = "inactive"
        if release_shadow:
            release_id = release_shadow["release_id"]
            variant = f"model_release_shadow:{release_id}"
            try:
                candidate = verify_model_bundle(
                    self.config, release_shadow["candidate_manifest"]
                )
                candidate_minutes = candidate["models"]["minutes"]["version"]
                candidate_points = candidate["models"]["points"]["version"]
                signature = projection_signature(
                    candidate_minutes, candidate_points, market=False
                )
                identity_ = identity(signature, variant, {"release_id": release_id})
                existing = self.store.projection_by_key(_sha(identity_))
                if existing:
                    batch = {"status": "reused", "batch_id": existing["batch_id"],
                             "variant": variant, "players": existing["player_count"]}
                else:
                    projection = project_snapshot(
                        boot=boot, fixtures=fixtures, season=self.config.season, gw=gw,
                        minutes_version=candidate_minutes,
                        points_version=candidate_points,
                        event_history=event_history,
                        element_summaries=element_summaries,
                    )
                    batch = persist(projection, variant, "shadow", identity_)
                batches.append(batch)
                model_release_status = "projected_shadow"
            except Exception as exc:  # el candidato nunca invalida el baseline productivo
                self.db.open_incident_once(
                    "P2", f"Shadow model release {release_id} falló",
                    detail={"error_code": type(exc).__name__,
                            "error": str(exc)[:1000], "gw": gw},
                )
                model_release_status = "failed_shadow"
        return {"status": "completed", "gw": gw, "batches": batches,
                "active_model_bundle": {"release_id": active_bundle.get("release_id"),
                                        "source": active_bundle["source"],
                                        "minutes": active_minutes,
                                        "points": active_points},
                "market": {"status": odds_status, "quality": quality,
                           "artifact_id": market["artifact_id"]},
                "history_input": history_input,
                "model_release_shadow": {"status": model_release_status,
                                         "release_id": (release_shadow or {}).get("release_id")},
                "events_signal": "rejected_by_experiment"}

    def reconcile(self) -> dict:
        evaluations = []
        for batch in self.store.pending_batches(self.config.season):
            actual, artifact_id, checked = self.store.actual_frame(
                batch["season"], batch["target_gw"]
            )
            if actual.empty or not checked or not artifact_id:
                evaluations.append({"batch_id": batch["batch_id"], "gw": batch["target_gw"],
                                    "status": "waiting_for_data_checked"})
                continue
            predictions = self.store.projection_frame(batch["batch_id"])
            evaluated = evaluate_gameweek_for_season(predictions, actual, batch["season"])
            references = self.store.reference_metrics(
                batch, limit=self.config.analytics_reference_gameweeks
            )
            drift = assess_drift(
                evaluated["metrics"], references,
                min_reference=self.config.analytics_reference_gameweeks,
            )
            evaluation_key = _sha({"batch_id": batch["batch_id"],
                                   "actual_artifact_id": artifact_id, "settlement": "final"})
            evaluation_id, reused = self.store.save_evaluation(
                idempotency_key=evaluation_key, batch=batch, settlement="final",
                metrics=evaluated["metrics"], drift=drift,
                components=evaluated["components"], actual_artifact_id=artifact_id,
            )
            incident_title = (f"Drift modelo FPL {batch['season']} GW{batch['target_gw']} "
                              f"{batch['variant']}")
            if drift["status"] == "alert":
                self.db.open_incident_once(
                    "P2", incident_title,
                    detail={"evaluation_id": evaluation_id, "variant": batch["variant"],
                            "reasons": drift["reasons"]},
                )
            elif drift["status"] in {"healthy", "watch"}:
                self.db.resolve_incidents(
                    incident_title, resolution=f"scorecard corregido {evaluation_id}: "
                    f"{drift['status']}"
                )
            evaluations.append({"evaluation_id": evaluation_id, "batch_id": batch["batch_id"],
                                "gw": batch["target_gw"], "status": "reused" if reused else "final",
                                "drift_status": drift["status"]})
        return {"status": "completed", "evaluations": evaluations,
                "evaluated": sum(item.get("status") == "final" for item in evaluations),
                "waiting": sum(item.get("status") == "waiting_for_data_checked"
                               for item in evaluations)}
