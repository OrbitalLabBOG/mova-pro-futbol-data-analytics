"""Persistencia PostgreSQL y snapshots read-only del servicio analítico."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pandas as pd
from psycopg.types.json import Jsonb

from mova_fpl.ops.collector.contracts import canonical_bytes, write_atomic
from mova_fpl.postgres.store import connect
from mova_fpl.analytics.market import build_context


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


class AnalyticsStore:
    def __init__(self, config):
        self.config = config

    def latest_fpl_artifact(self, *, season: str | None = None,
                            as_of: datetime | None = None) -> dict | None:
        clauses = ["source_name='fpl_official'", "quality_status='valid'"]
        params: list = []
        if season is not None:
            clauses.append("season=%s")
            params.append(season)
        if as_of is not None:
            clauses.append("observed_at<=%s")
            params.append(as_of)
        sql = (
            "select * from raw.source_artifacts where "
            + " and ".join(clauses)
            + " order by observed_at desc limit 1"
        )
        with connect(self.config, autocommit=True) as con:
            return con.execute(sql, tuple(params)).fetchone()

    def settled_event_history(
        self, season: str, settled_gws: list[int], *, as_of: datetime,
    ) -> tuple[dict[int, dict], dict[str, dict]]:
        """Reconstruye el historial cerrado por GW en el corte `as_of` desde PG.

        Elige, por cada GW solicitada, el último `artifact_id` válido con
        `observed_at <= as_of` y preserva `stats`, `explain` y `payload`.
        """
        from mova_fpl.ops.collector.contracts import sha256_bytes

        history: dict[int, dict] = {}
        provenance: dict[str, dict] = {}
        if not settled_gws:
            return history, provenance
        with connect(self.config, autocommit=True) as con:
            for gw in sorted(set(int(item) for item in settled_gws)):
                chosen = con.execute(
                    """select l.artifact_id, max(l.observed_at) as observed_at
                    from analytics.fpl_event_live_observations l
                    join raw.source_artifacts a on a.artifact_id=l.artifact_id
                    where l.season=%s and l.event=%s and l.observed_at<=%s
                      and a.quality_status='valid'
                    group by l.artifact_id
                    order by max(l.observed_at) desc limit 1""",
                    (season, gw, as_of),
                ).fetchone()
                if not chosen:
                    continue
                rows = con.execute(
                    """select element, stats, explain, payload
                    from analytics.fpl_event_live_observations
                    where artifact_id=%s and season=%s and event=%s
                    order by element""",
                    (chosen["artifact_id"], season, gw),
                ).fetchall()
                elements = []
                for row in rows:
                    item = row.get("payload")
                    if isinstance(item, dict) and item.get("id") is not None:
                        elements.append(item)
                    else:
                        elements.append({
                            "id": int(row["element"]),
                            "stats": row.get("stats") or {},
                            "explain": row.get("explain") or [],
                        })
                if not elements:
                    continue
                doc = {"elements": elements}
                history[gw] = doc
                obs = chosen["observed_at"]
                provenance[str(gw)] = {
                    "artifact_id": chosen["artifact_id"],
                    "observed_at": obs.isoformat() if hasattr(obs, "isoformat") else str(obs),
                    "elements": len(elements),
                    "sha256": sha256_bytes(canonical_bytes(doc)),
                }
        return history, provenance

    def market_context(self, *, fpl_artifact_id: str, season: str, gw: int,
                       as_of: datetime) -> dict:
        """Odds más recientes conocidas al corte, unidas al fixture oficial."""
        with connect(self.config, autocommit=True) as con:
            odds_artifact = con.execute(
                """select artifact_id,observed_at from raw.source_artifacts
                where source_name='market_odds' and season=%s and observed_at<=%s
                order by observed_at desc limit 1""", (season, as_of),
            ).fetchone()
            fixtures = con.execute(
                """select f.fixture_id as fixture,f.kickoff_time,
                  h.name as home_team,a.name as away_team
                from analytics.fpl_fixture_observations f
                join analytics.fpl_team_observations h
                  on h.artifact_id=f.artifact_id and h.team_id=f.team_h
                join analytics.fpl_team_observations a
                  on a.artifact_id=f.artifact_id and a.team_id=f.team_a
                where f.artifact_id=%s and f.event=%s order by f.fixture_id""",
                (fpl_artifact_id, gw),
            ).fetchall()
            rows = [] if not odds_artifact else con.execute(
                """select provider_event_id,commence_time,home_team,away_team,
                  bookmaker_key,market_key,outcome_name,price,point
                from analytics.market_odds_observations where artifact_id=%s""",
                (odds_artifact["artifact_id"],),
            ).fetchall()
        context, quality = build_context(list(fixtures), list(rows))
        return {"artifact_id": odds_artifact["artifact_id"] if odds_artifact else None,
                "observed_at": odds_artifact["observed_at"] if odds_artifact else None,
                "context": context, "quality": quality}

    def save_projection(self, *, idempotency_key: str, season: str, gw: int,
                        variant: str, versions: dict, cutoff_at: str,
                        input_artifact_id: str, manifest: dict, rows: list[dict],
                        status: str, artifact_path: str, artifact_sha256: str) -> tuple[str, bool]:
        with connect(self.config) as con:
            existing = con.execute(
                "select batch_id from analytics.model_projection_batches "
                "where idempotency_key=%s", (idempotency_key,)
            ).fetchone()
            if existing:
                return existing["batch_id"], True
            batch_id = _id("projection")
            con.execute(
                """update analytics.model_projection_batches set status='superseded'
                where season=%s and target_gw=%s and variant=%s and status<>'superseded'""",
                (season, gw, variant),
            )
            con.execute(
                """insert into analytics.model_projection_batches(
                batch_id,idempotency_key,season,target_gw,variant,model_versions,cutoff_at,
                input_artifact_id,input_manifest,player_count,status,artifact_path,artifact_sha256)
                values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (batch_id, idempotency_key, season, gw, variant, Jsonb(versions), cutoff_at,
                 input_artifact_id, Jsonb(manifest), len(rows), status, artifact_path,
                 artifact_sha256),
            )
            values = [(
                batch_id, int(row["element"]), row.get("fixture_id"), row["player_name"],
                row["position"], row["team"], row.get("opponent_team"), float(row["xp"]),
                row.get("xp_sd"), float(row["p_play"]), float(row["p_60"]),
                Jsonb(row["components"]), Jsonb(row.get("context") or {}),
            ) for row in rows]
            with con.cursor() as cur:
                cur.executemany(
                    """insert into analytics.player_projections values(
                    %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", values,
                )
        return batch_id, False

    def projection_by_key(self, idempotency_key: str) -> dict | None:
        with connect(self.config, autocommit=True) as con:
            return con.execute(
                "select batch_id,player_count,variant from analytics.model_projection_batches "
                "where idempotency_key=%s", (idempotency_key,),
            ).fetchone()

    def pending_batches(self, season: str) -> list[dict]:
        with connect(self.config, autocommit=True) as con:
            return con.execute(
                """select b.* from analytics.model_projection_batches b
                where b.season=%s and b.status<>'superseded'
                order by b.target_gw,b.generated_at""", (season,),
            ).fetchall()

    def projection_frame(self, batch_id: str) -> pd.DataFrame:
        with connect(self.config, autocommit=True) as con:
            rows = con.execute(
                "select * from analytics.player_projections where batch_id=%s order by element",
                (batch_id,),
            ).fetchall()
        return pd.DataFrame(rows)

    def projection_explanation(self, batch_id: str, element: int) -> dict | None:
        """Return the sealed inputs and component decomposition for one prediction."""
        with connect(self.config, autocommit=True) as con:
            row = con.execute(
                """select b.batch_id,b.season,b.target_gw,b.variant,b.model_versions,
                  b.cutoff_at,b.generated_at,b.input_artifact_id,b.input_manifest,
                  b.artifact_path,b.artifact_sha256,p.element,p.fixture_id,p.player_name,
                  p.position,p.team,p.opponent_team,p.xp,p.xp_sd,p.p_play,p.p_60,
                  p.components,p.context
                from analytics.model_projection_batches b
                join analytics.player_projections p on p.batch_id=b.batch_id
                where b.batch_id=%s and p.element=%s""",
                (batch_id, int(element)),
            ).fetchone()
        return dict(row) if row else None

    def research_focus(self, *, squad: list[dict], batch_id: str | None,
                       candidate_limit: int = 10,
                       as_of: datetime | None = None) -> list[dict]:
        """Contexto público mínimo para orientar noticias hacia sujetos relevantes."""
        owned = {int(item["element"]): item for item in squad if item.get("element")}
        with connect(self.config, autocommit=True) as con:
            artifact = con.execute(
                "select artifact_id from raw.source_artifacts "
                "where source_name='fpl_official' and observed_at<=%s "
                "order by observed_at desc limit 1",
                (as_of or datetime.now(timezone.utc),),
            ).fetchone()
            if not artifact:
                return []
            projected = []
            if batch_id:
                projected = con.execute(
                    "select element,player_name,team,position,xp,p_play,p_60 "
                    "from analytics.player_projections where batch_id=%s "
                    "order by xp desc limit %s",
                    (batch_id, candidate_limit + len(owned)),
                ).fetchall()
            candidates = [row for row in projected if int(row["element"]) not in owned][
                :candidate_limit
            ]
            # The top-N query selects candidates, but must not erase projections
            # for owned players ranked below that cutoff.
            owned_projections = []
            if batch_id and owned:
                owned_projections = con.execute(
                    "select element,player_name,team,position,xp,p_play,p_60 "
                    "from analytics.player_projections where batch_id=%s "
                    "and element=any(%s)",
                    (batch_id, sorted(owned)),
                ).fetchall()
            projected_by_element = {
                int(row["element"]): row for row in [*projected, *owned_projections]
            }
            elements = sorted({*owned, *(int(row["element"]) for row in candidates)})
            if not elements:
                return []
            players = con.execute(
                """select p.element,p.web_name,p.team_id,p.element_type,p.status,p.chance_next,
                  p.news,t.name team_name,t.short_name team_short,
                  concat_ws(' ',nullif(p.payload->>'first_name',''),
                    nullif(p.payload->>'second_name','')) full_name
                from analytics.fpl_player_observations p
                join analytics.fpl_team_observations t
                  on t.artifact_id=p.artifact_id and t.team_id=p.team_id
                where p.artifact_id=%s and p.element=any(%s)""",
                (artifact["artifact_id"], elements),
            ).fetchall()
        by_element = {int(row["element"]): row for row in players}
        positions = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
        result = []
        for element in elements:
            player = by_element.get(element)
            if not player:
                continue
            owned_row = owned.get(element)
            projection = projected_by_element.get(element)
            reasons = []
            if owned_row:
                reasons.append("current_squad")
            if any(int(row["element"]) == element for row in candidates):
                reasons.append("top_projection_candidate")
            result.append({
                "element": element,
                "player_name": player.get("full_name") or player["web_name"],
                "web_name": player["web_name"],
                "team": player.get("team_name") or player.get("team_short"),
                "position": positions.get(int(player["element_type"]), "unknown"),
                "focus_reason": reasons,
                "squad_position": int(owned_row["position"]) if owned_row else None,
                "is_captain": bool(owned_row and owned_row.get("is_captain")),
                "is_vice_captain": bool(owned_row and owned_row.get("is_vice_captain")),
                "xp": float(projection["xp"]) if projection else None,
                "p_play": float(projection["p_play"])
                if projection and projection.get("p_play") is not None else None,
                "p_60": float(projection["p_60"])
                if projection and projection.get("p_60") is not None else None,
                "official_status": player.get("status"),
                "official_chance_next": player.get("chance_next"),
                "official_news": player.get("news") or None,
            })
        return sorted(
            result,
            key=lambda item: (
                0 if item["is_captain"] else 1 if "current_squad" in item["focus_reason"] else 2,
                item["squad_position"] or 99,
                -(item["xp"] or 0.0),
            ),
        )

    def research_world(self, *, as_of: datetime, target_gw: int) -> dict:
        """Compact official player catalog and changed public flags at one cutoff."""
        with connect(self.config, autocommit=True) as con:
            artifacts = con.execute(
                "select artifact_id,observed_at from raw.source_artifacts "
                "where source_name='fpl_official' and observed_at<=%s "
                "order by observed_at desc limit 2", (as_of,),
            ).fetchall()
            if not artifacts:
                return {"status": "missing", "catalog": [], "alerts": []}
            current = con.execute(
                "select p.element,p.web_name,p.team_id,t.short_name team,"
                "p.status,p.chance_next,p.news "
                "from analytics.fpl_player_observations p "
                "join analytics.fpl_team_observations t "
                "on t.artifact_id=p.artifact_id and t.team_id=p.team_id "
                "where p.artifact_id=%s order by p.element",
                (artifacts[0]["artifact_id"],),
            ).fetchall()
            fixtures = con.execute(
                "select f.event,f.kickoff_time,h.short_name home,a.short_name away "
                "from analytics.fpl_fixture_observations f "
                "join analytics.fpl_team_observations h "
                "on h.artifact_id=f.artifact_id and h.team_id=f.team_h "
                "join analytics.fpl_team_observations a "
                "on a.artifact_id=f.artifact_id and a.team_id=f.team_a "
                "where f.artifact_id=%s and f.event between %s and %s "
                "order by f.event,f.kickoff_time,f.fixture_id",
                (artifacts[0]["artifact_id"], target_gw, min(38, target_gw + 4)),
            ).fetchall()
            previous = {}
            if len(artifacts) > 1:
                previous = {int(row["element"]): row for row in con.execute(
                    "select element,status,chance_next,news "
                    "from analytics.fpl_player_observations where artifact_id=%s",
                    (artifacts[1]["artifact_id"],),
                ).fetchall()}
        alerts = []
        for row in current:
            old = previous.get(int(row["element"]))
            changed = bool(old and any(
                (row.get(key) or None) != (old.get(key) or None)
                for key in ("status", "chance_next", "news")
            ))
            if changed or (row.get("status") not in (None, "a") and row.get("news")):
                alerts.append({
                    "element": int(row["element"]), "name": row["web_name"],
                    "team": row["team"], "status": row.get("status"),
                    "chance_next": row.get("chance_next"),
                    "news": str(row.get("news") or "")[:180],
                    "changed": changed,
                })
        alerts.sort(key=lambda item: (
            not item["changed"],
            item["chance_next"] if item["chance_next"] is not None else 100,
            item["element"],
        ))
        return {
            "status": "ready", "artifact_id": artifacts[0]["artifact_id"],
            "observed_at": artifacts[0]["observed_at"].isoformat(),
            "catalog": [[int(row["element"]), row["web_name"], row["team"]]
                        for row in current],
            "fixtures": [[int(row["event"]), row["home"], row["away"],
                          row["kickoff_time"].isoformat() if row["kickoff_time"] else None]
                         for row in fixtures],
            "alerts": alerts[:80], "alerts_total": len(alerts),
            "alerts_truncated": len(alerts) > 80,
        }

    def actual_frame(self, season: str, gw: int) -> tuple[pd.DataFrame, str | None, bool]:
        with connect(self.config, autocommit=True) as con:
            checked = con.execute(
                """select data_checked, observed_at from analytics.fpl_event_observations
                where season=%s and event_id=%s order by observed_at desc limit 1""",
                (season, gw),
            ).fetchone()
            is_checked = bool(checked and checked["data_checked"])
            artifact = con.execute(
                """select l.artifact_id, max(l.observed_at) as observed_at
                from analytics.fpl_event_live_observations l
                join raw.source_artifacts a on a.artifact_id=l.artifact_id
                where l.season=%s and l.event=%s and a.quality_status='valid'
                group by l.artifact_id
                order by max(l.observed_at) desc limit 1""",
                (season, gw),
            ).fetchone()
            if not artifact:
                return pd.DataFrame(), None, is_checked
            rows = con.execute(
                """select element,total_points,minutes,stats from
                analytics.fpl_event_live_observations where artifact_id=%s and event=%s
                order by element""", (artifact["artifact_id"], gw),
            ).fetchall()
        return pd.DataFrame(rows), artifact["artifact_id"], bool(is_checked and len(rows) > 0)

    def approved_batch_for_gw(self, season: str, gw: int, *, variant: str = "baseline") -> dict | None:
        with connect(self.config, autocommit=True) as con:
            row = con.execute(
                """select * from analytics.model_projection_batches
                where season=%s and target_gw=%s and variant=%s and status='approved'
                order by generated_at desc limit 1""",
                (season, int(gw), variant),
            ).fetchone()
        return dict(row) if row else None

    def market_intel_inputs(self, *, fpl_artifact_id: str, season: str, gw: int,
                            as_of: datetime) -> dict:
        """Devuelve fixtures oficiales + primera y ultima captura de cuotas <= as_of."""
        with connect(self.config, autocommit=True) as con:
            fixtures = con.execute(
                """select f.fixture_id as fixture,f.kickoff_time,
                  h.name as home_team,a.name as away_team
                from analytics.fpl_fixture_observations f
                join analytics.fpl_team_observations h
                  on h.artifact_id=f.artifact_id and h.team_id=f.team_h
                join analytics.fpl_team_observations a
                  on a.artifact_id=f.artifact_id and a.team_id=f.team_a
                where f.artifact_id=%s and f.event=%s order by f.fixture_id""",
                (fpl_artifact_id, int(gw)),
            ).fetchall()
            latest_art = con.execute(
                """select artifact_id, observed_at from raw.source_artifacts
                where source_name='market_odds' and season=%s and observed_at<=%s
                  and quality_status='valid'
                order by observed_at desc limit 1""",
                (season, as_of),
            ).fetchone()
            latest_rows = [] if not latest_art else con.execute(
                """select provider_event_id,commence_time,home_team,away_team,
                  bookmaker_key,market_key,outcome_name,price,point
                from analytics.market_odds_observations where artifact_id=%s""",
                (latest_art["artifact_id"],),
            ).fetchall()
            event_ids = sorted({str(r["provider_event_id"]) for r in latest_rows})
            open_rows = []
            if event_ids:
                first_arts = con.execute(
                    """select distinct on (o.provider_event_id)
                      o.provider_event_id, o.artifact_id
                    from analytics.market_odds_observations o
                    join raw.source_artifacts a on a.artifact_id=o.artifact_id
                    where o.provider_event_id = any(%s) and a.observed_at<=%s
                      and a.quality_status='valid'
                    order by o.provider_event_id, a.observed_at asc""",
                    (event_ids, as_of),
                ).fetchall()
                pairs = [(r["provider_event_id"], r["artifact_id"]) for r in first_arts]
                if pairs:
                    art_ids = sorted({a for _, a in pairs})
                    raw_open = con.execute(
                        """select artifact_id,provider_event_id,commence_time,home_team,away_team,
                          bookmaker_key,market_key,outcome_name,price,point
                        from analytics.market_odds_observations
                        where artifact_id = any(%s) and provider_event_id = any(%s)""",
                        (art_ids, event_ids),
                    ).fetchall()
                    pair_set = set(pairs)
                    open_rows = [
                        r for r in raw_open
                        if (str(r["provider_event_id"]), r["artifact_id"]) in pair_set
                    ]
        return {
            "fixtures": [dict(r) for r in fixtures],
            "latest_artifact_id": latest_art["artifact_id"] if latest_art else None,
            "latest_observed_at": latest_art["observed_at"] if latest_art else None,
            "latest_rows": [dict(r) for r in latest_rows],
            "open_rows": [dict(r) for r in open_rows],
        }

    def scout_role_l5(self, season: str, before_gw: int, *, window: int = 5) -> dict[int, dict]:
        """Agrega telemetria L5 (DefCon, xGI, BPS) desde fpl_event_live_observations."""
        min_gw = max(1, int(before_gw) - int(window))
        max_gw = int(before_gw) - 1
        if max_gw < 1:
            return {}
        with connect(self.config, autocommit=True) as con:
            rows = con.execute(
                """with latest_per_gw as (
                  select distinct on (l.event) l.event, l.artifact_id
                  from analytics.fpl_event_live_observations l
                  join raw.source_artifacts a on a.artifact_id=l.artifact_id
                  where l.season=%s and l.event between %s and %s and a.quality_status='valid'
                  order by l.event, l.observed_at desc
                )
                select l.element, l.minutes, l.stats
                from analytics.fpl_event_live_observations l
                join latest_per_gw g on g.event=l.event and g.artifact_id=l.artifact_id
                where l.season=%s""",
                (season, min_gw, max_gw, season),
            ).fetchall()
        acc: dict[int, dict] = {}
        for r in rows:
            el = int(r["element"])
            mins = int(r.get("minutes") or 0)
            st = r.get("stats") or {}
            d = acc.setdefault(el, {"mins": 0, "apps": 0, "dc": 0, "dc_hits_10": 0, "dc_hits_12": 0,
                                    "xgi": 0.0, "goals": 0, "xg": 0.0, "bps": 0})
            if mins > 0:
                d["apps"] += 1
            d["mins"] += mins
            dc = int(st.get("defensive_contribution") or 0)
            d["dc"] += dc
            if dc >= 10:
                d["dc_hits_10"] += 1
            if dc >= 12:
                d["dc_hits_12"] += 1
            d["xgi"] += float(st.get("expected_goal_involvements") or 0.0)
            d["goals"] += int(st.get("goals_scored") or 0)
            d["xg"] += float(st.get("expected_goals") or 0.0)
            d["bps"] += int(st.get("bps") or 0)
        out: dict[int, dict] = {}
        for el, d in acc.items():
            m90 = d["mins"] / 90.0 if d["mins"] > 0 else 0.0
            apps = max(1, d["apps"])
            out[el] = {
                "l5_minutes": d["mins"],
                "l5_apps": d["apps"],
                "defcon90": round(d["dc"] / m90, 2) if m90 > 0 else 0.0,
                "defcon_hit10_rate": round(d["dc_hits_10"] / apps, 2),
                "defcon_hit12_rate": round(d["dc_hits_12"] / apps, 2),
                "xgi90": round(d["xgi"] / m90, 3) if m90 > 0 else 0.0,
                "g_minus_xg": round(d["goals"] - d["xg"], 2),
                "bps90": round(d["bps"] / m90, 1) if m90 > 0 else 0.0,
            }
        return out

    def scout_whoscored_l5(self, season: str) -> dict[str, dict]:
        """Agrega telemetria Opta L5 (toques en area y balon parado) desde whoscored_events si existe."""
        try:
            with connect(self.config, autocommit=True) as con:
                rows = con.execute(
                    """with recent_matches as (
                      select distinct match_id from analytics.whoscored_events
                      where season=%s order by match_id desc limit 50
                    )
                    select lower(player_name) as pname,
                      count(*) filter (where is_touch is true and x >= 83.0 and y between 21.1 and 78.9) as box_touches,
                      count(*) filter (where qualifiers::text ilike '%%CornerTaken%%') as corners,
                      count(*) filter (where qualifiers::text ilike '%%DirectFreekick%%') as fk_shots,
                      count(*) filter (where qualifiers::text ilike '%%Penalty%%' and event_type in ('Goal','SavedShot','MissedShots','ShotOnPost')) as pens,
                      count(distinct match_id) as matches
                    from analytics.whoscored_events
                    where season=%s and match_id in (select match_id from recent_matches)
                      and player_name is not null
                    group by 1""",
                    (season, season),
                ).fetchall()
            return {
                str(r["pname"]): {
                    "ws_matches": int(r["matches"] or 0),
                    "box_touches_per_match": round(int(r["box_touches"] or 0) / max(1, int(r["matches"] or 1)), 2),
                    "corners_taken": int(r["corners"] or 0),
                    "fk_shots": int(r["fk_shots"] or 0),
                    "pens_taken": int(r["pens"] or 0),
                }
                for r in rows
            }
        except Exception:
            return {}

    def reference_metrics(self, batch: dict, *, limit: int) -> list[dict]:
        with connect(self.config, autocommit=True) as con:
            rows = con.execute(
                """select metrics from (
                  select distinct on(e.gw) e.gw,e.metrics,e.evaluated_at
                  from analytics.model_evaluation_runs e
                  join analytics.model_projection_batches b on b.batch_id=e.batch_id
                  where e.season=%s and e.variant=%s and e.gw<%s
                    and e.settlement_status='final' and b.model_versions=%s
                  order by e.gw,e.evaluated_at desc
                ) latest order by gw desc limit %s""",
                (batch["season"], batch["variant"], batch["target_gw"],
                 Jsonb(batch["model_versions"]), max(limit, 20)),
            ).fetchall()
        return [row["metrics"] for row in reversed(rows)]

    def save_evaluation(self, *, idempotency_key: str, batch: dict, settlement: str,
                        metrics: dict, drift: dict, components: list[dict],
                        actual_artifact_id: str) -> tuple[str, bool]:
        with connect(self.config) as con:
            existing = con.execute(
                "select evaluation_id from analytics.model_evaluation_runs "
                "where idempotency_key=%s", (idempotency_key,)
            ).fetchone()
            if existing:
                return existing["evaluation_id"], True
            evaluation_id = _id("evaluation")
            con.execute(
                """insert into analytics.model_evaluation_runs(
                evaluation_id,idempotency_key,batch_id,season,gw,variant,settlement_status,
                sample_size,metrics,drift_status,drift,actual_artifact_id)
                values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (evaluation_id, idempotency_key, batch["batch_id"], batch["season"],
                 batch["target_gw"], batch["variant"], settlement,
                 metrics["sample_size"], Jsonb(metrics), drift["status"], Jsonb(drift),
                 actual_artifact_id),
            )
            values = [(evaluation_id, item["component"], item["predicted_total"],
                       item["actual_total"], item["bias"], item["relative_bias"], item["mae"])
                      for item in components]
            with con.cursor() as cur:
                cur.executemany(
                    "insert into analytics.model_evaluation_components values(%s,%s,%s,%s,%s,%s,%s)",
                    values,
                )
        return evaluation_id, False

    def status(self, *, limit: int = 100) -> dict:
        with connect(self.config, autocommit=True) as con:
            latest = con.execute(
                "select * from analytics.v_model_latest_scorecard order by evaluated_at desc limit %s",
                (limit,),
            ).fetchall()
            batches = con.execute(
                "select batch_id,season,target_gw,variant,model_versions,cutoff_at,generated_at,"
                "player_count,status from analytics.model_projection_batches "
                "order by generated_at desc limit %s", (limit,),
            ).fetchall()
            counts = con.execute(
                """select
                (select count(*) from analytics.model_projection_batches) projections,
                (select count(*) from analytics.model_evaluation_runs) evaluations,
                (select count(*) from analytics.model_evaluation_runs
                  where drift_status='alert') drift_alerts"""
            ).fetchone()
            inventory = con.execute(
                """select
                (select count(distinct event) from analytics.fpl_event_live_observations
                  where season=%s) fpl_live_gameweeks,
                (select count(*) from analytics.fpl_event_live_observations
                  where season=%s) fpl_live_player_rows,
                (select count(distinct provider_event_id)
                  from analytics.market_odds_observations where season=%s) odds_events,
                (select count(*) from analytics.whoscored_matches where season=%s) event_matches,
                (select count(*) from analytics.whoscored_events e join analytics.whoscored_matches m
                  on m.ws_match_id=e.ws_match_id where m.season=%s) whoscored_events""",
                (self.config.season,) * 5,
            ).fetchone()
        current_gw = max((int(row["gw"]) for row in latest
                          if row["season"] == self.config.season), default=None)
        current = [row for row in latest if current_gw is not None
                   and row["season"] == self.config.season and int(row["gw"]) == current_gw]
        overall = "alert" if any(row["drift_status"] == "alert" for row in current) else "healthy"
        return {
            "schema": "mova-analytics-service-status-v1",
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "status": overall, "counts": counts, "latest_scorecards": latest,
            "latest_projection_batches": batches,
            "data_inventory": inventory,
            "signals": {
                "fpl_official": {"mode": "active", "use": "projection_and_evaluation"},
                "market_odds": {"mode": "active_shadow_not_promoted",
                                "use": "odds_cs_shadow_scorecard"},
                "whoscored_events": {"mode": "rejected_by_experiment",
                                     "use": "research_only"},
            },
        }

    def model_release_shadow_gate(self, *, season: str, release: dict) -> dict:
        """Compara scorecards finales pareados del candidato y su baseline."""
        release_id = release["release_id"]
        variant = f"model_release_shadow:{release_id}"
        baseline = release["baseline_manifest"]["models"]
        with connect(self.config, autocommit=True) as con:
            candidates = con.execute(
                """select distinct on(e.gw) e.gw,e.evaluation_id,e.metrics,e.drift_status,
                  e.evaluated_at
                from analytics.model_evaluation_runs e
                where e.season=%s and e.variant=%s and e.settlement_status='final'
                order by e.gw,e.evaluated_at desc""", (season, variant),
            ).fetchall()
            baselines = con.execute(
                """select distinct on(e.gw) e.gw,e.evaluation_id,e.metrics,e.drift_status,
                  e.evaluated_at
                from analytics.model_evaluation_runs e
                join analytics.model_projection_batches b on b.batch_id=e.batch_id
                where e.season=%s and e.variant='baseline'
                  and e.settlement_status='final'
                  and b.model_versions->>'minutes'=%s
                  and b.model_versions->>'points'=%s
                order by e.gw,e.evaluated_at desc""",
                (season, baseline["minutes"]["version"], baseline["points"]["version"]),
            ).fetchall()
        baseline_by_gw = {int(row["gw"]): row for row in baselines}
        pairs = [(row, baseline_by_gw[int(row["gw"])]) for row in candidates
                 if int(row["gw"]) in baseline_by_gw]
        policy = release["promotion_policy"]

        def metric(row: dict, group: str, name: str) -> float | None:
            value = (row.get("metrics") or {}).get(group, {}).get(name)
            return float(value) if value is not None else None

        points = [(metric(candidate, "points", "mae"), metric(base, "points", "mae"))
                  for candidate, base in pairs]
        points = [(candidate, base) for candidate, base in points
                  if candidate is not None and base is not None]
        p60 = [(metric(candidate, "minutes", "p60_ece"),
                metric(base, "minutes", "p60_ece")) for candidate, base in pairs]
        p60 = [(candidate, base) for candidate, base in p60
               if candidate is not None and base is not None]
        candidate_mae = sum(item[0] for item in points) / len(points) if points else None
        baseline_mae = sum(item[1] for item in points) / len(points) if points else None
        mae_ratio = (candidate_mae / baseline_mae
                     if candidate_mae is not None and baseline_mae not in {None, 0} else None)
        candidate_p60 = sum(item[0] for item in p60) / len(p60) if p60 else None
        baseline_p60 = sum(item[1] for item in p60) / len(p60) if p60 else None
        p60_delta = (candidate_p60 - baseline_p60
                     if candidate_p60 is not None and baseline_p60 is not None else None)
        drift_alerts = sum(row["drift_status"] == "alert" for row, _ in pairs)
        checks = {
            "final_gameweeks": len(pairs) >= int(policy["min_final_gameweeks"]),
            "drift_alerts": drift_alerts <= int(policy["max_drift_alerts"]),
            "points_mae": mae_ratio is not None
            and mae_ratio <= float(policy["max_points_mae_ratio"]),
            "p60_ece": p60_delta is not None
            and p60_delta <= float(policy["max_p60_ece_delta"]),
        }
        status = "passed" if all(checks.values()) else (
            "insufficient" if not checks["final_gameweeks"] else "failed"
        )
        return {
            "schema": "mova-model-release-shadow-gate-v1",
            "status": status, "season": season, "release_id": release_id,
            "variant": variant, "policy": policy, "checks": checks,
            "final_gameweeks": len(pairs),
            "gameweeks": [int(candidate["gw"]) for candidate, _ in pairs],
            "drift_alerts": drift_alerts,
            "candidate_points_mae": candidate_mae,
            "baseline_points_mae": baseline_mae,
            "points_mae_ratio": mae_ratio,
            "candidate_p60_ece": candidate_p60,
            "baseline_p60_ece": baseline_p60,
            "p60_ece_delta": p60_delta,
            "candidate_evaluation_ids": [candidate["evaluation_id"]
                                         for candidate, _ in pairs],
            "baseline_evaluation_ids": [baseline["evaluation_id"]
                                        for _, baseline in pairs],
        }


def publish_status(config, state: dict) -> None:
    write_atomic(config.analytics_root / "status.json", canonical_bytes(state))


def read_status(config) -> dict:
    payload = json.loads((config.analytics_root / "status.json").read_text(encoding="utf-8"))
    if payload.get("schema") != "mova-analytics-service-status-v1":
        raise ValueError("snapshot del analytics service inválido")
    return payload


def prometheus(state: dict) -> str:
    scorecards = state.get("latest_scorecards") or []
    head = scorecards[0] if scorecards else {}
    current = [row for row in scorecards if row.get("season") == head.get("season")
               and row.get("gw") == head.get("gw")]
    lines = [f'mova_analytics_service_up {1 if state.get("status") != "unavailable" else 0}']
    for item in current or [head]:
        metrics = item.get("metrics") or {}
        points, minutes, cs = (metrics.get("points") or {}, metrics.get("minutes") or {},
                               metrics.get("clean_sheet") or {})
        labels = (f'season="{item.get("season", "none")}",gw="{item.get("gw", 0)}",'
                  f'variant="{item.get("variant", "none")}"')
        values = {
            "mova_model_sample_size": metrics.get("sample_size"),
            "mova_model_points_mae": points.get("mae"),
            "mova_model_points_rmse": points.get("rmse"),
            "mova_model_points_spearman": points.get("spearman"),
            "mova_model_points_relative_bias": points.get("relative_bias"),
            "mova_model_play_ece": minutes.get("play_ece"),
            "mova_model_p60_ece": minutes.get("p60_ece"),
            "mova_model_clean_sheet_brier": cs.get("brier"),
        }
        lines.append(f'mova_model_drift_alert{{{labels}}} '
                     f'{1 if item.get("drift_status") == "alert" else 0}')
        lines.extend(f'{name}{{{labels}}} {value}' for name, value in values.items()
                     if value is not None)
        for component in metrics.get("components") or []:
            component_label = str(component["component"]).replace('"', '\\"')
            component_labels = f'{labels},component="{component_label}"'
            for suffix in ("predicted_total", "actual_total", "bias", "relative_bias", "mae"):
                value = component.get(suffix)
                if value is not None:
                    lines.append(f'mova_model_component_{suffix}{{{component_labels}}} {value}')
    return "\n".join(lines) + "\n"
