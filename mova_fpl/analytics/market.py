"""Contexto de odds pre-deadline para la variante defensiva en shadow."""

from __future__ import annotations

import copy
import re
import unicodedata

import numpy as np
import pandas as pd
from scipy.optimize import brentq, least_squares
from scipy.stats import poisson

from mova_fpl.models.points import PointsModel
from mova_fpl.models.points_v2 import PointsModelV2

MARKET_WEIGHT = 0.95  # seleccionado antes de holdout en el experimento versionado
MARKET_WEIGHT_DEF_V2 = 0.50
MARKET_WEIGHT_ATT_V2 = 0.25
DIXON_COLES_RHO_V2 = -0.10

_ALIASES = {
    "man city": "manchester city", "man utd": "manchester united",
    "man united": "manchester united", "spurs": "tottenham hotspur",
    "tottenham": "tottenham hotspur", "wolves": "wolverhampton wanderers",
    "wolverhampton": "wolverhampton wanderers", "nott m forest": "nottingham forest",
    "newcastle": "newcastle united", "west ham": "west ham united",
    "brighton": "brighton and hove albion",
    "leeds": "leeds united",
}


def canonical_team(value: str) -> str:
    text = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return _ALIASES.get(text, text)


def _devig(values) -> np.ndarray:
    inverse = 1.0 / np.asarray(values, dtype=float)
    return inverse / inverse.sum()


def _score_probabilities(home: float, away: float, max_goals: int = 12) -> np.ndarray:
    goals = np.arange(max_goals + 1)
    matrix = np.outer(poisson.pmf(goals, home), poisson.pmf(goals, away))
    one_x_two = np.array([np.tril(matrix, -1).sum(), np.trace(matrix),
                          np.triu(matrix, 1).sum()])
    one_x_two /= one_x_two.sum()
    over = 1.0 - poisson.cdf(2, home + away)
    return np.r_[one_x_two, over]


def infer_lambdas(p_1x2, p_over_25: float) -> tuple[float, float, float]:
    target = np.asarray(p_1x2, dtype=float)
    tilt = float(np.clip(target[0] - target[2], -.8, .8))
    x0 = np.array([2.7 * (.5 + .32 * tilt), 2.7 * (.5 - .32 * tilt)])

    def residual(x):
        predicted = _score_probabilities(float(x[0]), float(x[1]))
        return np.r_[predicted[:3] - target, predicted[3] - p_over_25]

    fit = least_squares(residual, np.clip(x0, .2, 4.5), bounds=(.05, 5.5),
                        xtol=1e-10, ftol=1e-10)
    return float(fit.x[0]), float(fit.x[1]), float(np.sqrt(np.mean(residual(fit.x) ** 2)))


def build_context(fixtures: list[dict], odds_rows: list[dict]) -> tuple[list[dict], dict]:
    """Consenso devigged por bookmaker, unido a fixtures sin usar resultados."""
    events: dict[str, list[dict]] = {}
    for row in odds_rows:
        events.setdefault(str(row["provider_event_id"]), []).append(row)
    contexts = []
    for event_rows in events.values():
        sample = event_rows[0]
        books: dict[str, list[dict]] = {}
        for row in event_rows:
            books.setdefault(str(row["bookmaker_key"]), []).append(row)
        one_x_two = []
        totals_by_line: dict[float, list[float]] = {}
        for rows in books.values():
            h2h = {canonical_team(item["outcome_name"]): float(item["price"])
                   for item in rows if item["market_key"] == "h2h"}
            home = canonical_team(sample["home_team"])
            away = canonical_team(sample["away_team"])
            draw = h2h.get("draw")
            if home in h2h and away in h2h and draw:
                one_x_two.append(_devig([h2h[home], draw, h2h[away]]))
            by_pt: dict[float, dict[str, float]] = {}
            for item in rows:
                if item["market_key"] == "totals" and item.get("point") is not None:
                    pt = round(float(item["point"]), 2)
                    by_pt.setdefault(pt, {})[str(item["outcome_name"]).lower()] = float(item["price"])
            for pt, pair in by_pt.items():
                if "over" in pair and "under" in pair:
                    totals_by_line.setdefault(pt, []).append(_devig([pair["over"], pair["under"]])[0])
        if not one_x_two or not totals_by_line:
            continue
        p = np.mean(one_x_two, axis=0)
        if 2.5 in totals_by_line:
            chosen_line = 2.5
            lam_h, lam_a, fit = infer_lambdas(p, float(np.mean(totals_by_line[2.5])))
        else:
            chosen_line = max(totals_by_line, key=lambda pt: (len(totals_by_line[pt]), -abs(pt - 2.5)))
            lam_h, lam_a, fit = infer_dc_lambdas_for_line(
                p, float(np.mean(totals_by_line[chosen_line])), line=chosen_line,
            )
        kickoff = pd.Timestamp(sample["commence_time"])
        candidates = [fixture for fixture in fixtures
                      if abs((pd.Timestamp(fixture["kickoff_time"]) - kickoff).total_seconds()) <= 300
                      and canonical_team(fixture["home_team"]) == canonical_team(sample["home_team"])
                      and canonical_team(fixture["away_team"]) == canonical_team(sample["away_team"])]
        if len(candidates) != 1:
            continue
        contexts.append({"fixture": int(candidates[0]["fixture"]),
                         "lambda_home": lam_h, "lambda_away": lam_a,
                         "fit_rmse": fit, "bookmakers": len(one_x_two)})
    quality = {"fixtures": len(fixtures), "covered": len(contexts),
               "coverage_ratio": len(contexts) / len(fixtures) if fixtures else 0.0,
               "minimum_bookmakers": min((row["bookmakers"] for row in contexts), default=0),
               "max_fit_rmse": max((row["fit_rmse"] for row in contexts), default=None)}
    return contexts, quality


class MarketDefensePointsModel(PointsModel):
    """Reemplaza sólo lambda concedida; ataque y tasas individuales quedan intactos."""

    def __init__(self, base: PointsModel, context: list[dict], weight: float = MARKET_WEIGHT):
        self.__dict__ = copy.deepcopy(base.__dict__)
        self._market_weight = float(weight)
        self._market_context = {int(row["fixture"]): (float(row["lambda_home"]),
                                                       float(row["lambda_away"]))
                                for row in context}

    def _contexto_partido(self, roster, fuerza, equipos=None):
        multiplier, conceded = super()._contexto_partido(roster, fuerza, equipos)
        work = roster.reset_index(drop=True)
        fixtures = pd.to_numeric(work.get("fixture"), errors="coerce")
        homes = pd.to_numeric(work.get("was_home"), errors="coerce") == 1
        updated = conceded.copy()
        for fixture, (lambda_home, lambda_away) in self._market_context.items():
            in_fixture = fixtures == fixture
            home_mask = (in_fixture & homes).to_numpy()
            away_mask = (in_fixture & ~homes).to_numpy()
            updated[home_mask] = ((1 - self._market_weight) * conceded[home_mask]
                                  + self._market_weight * lambda_away)
            updated[away_mask] = ((1 - self._market_weight) * conceded[away_mask]
                                  + self._market_weight * lambda_home)
        return multiplier, np.clip(updated, .05, 5.5)


def power_devig(values) -> np.ndarray:
    """Power-method devigging: solve sum((1/o_i)^k) = 1 for k >= 1."""
    q = 1.0 / np.asarray(values, dtype=float)
    if q.sum() <= 1.0:
        return q / q.sum()
    try:
        k = brentq(lambda x: float(np.sum(q ** x) - 1.0), 1.0, 5.0)
        p = q ** k
        return p / p.sum()
    except ValueError:
        return q / q.sum()


def _dc_score_matrix(home: float, away: float, rho: float = DIXON_COLES_RHO_V2, max_goals: int = 10) -> np.ndarray:
    goals = np.arange(max_goals + 1)
    matrix = np.outer(poisson.pmf(goals, home), poisson.pmf(goals, away))
    matrix[0, 0] *= max(0.01, 1.0 - home * away * rho)
    matrix[0, 1] *= max(0.01, 1.0 + home * rho)
    matrix[1, 0] *= max(0.01, 1.0 + away * rho)
    matrix[1, 1] *= max(0.01, 1.0 - rho)
    total = matrix.sum()
    return matrix / total if total > 0 else matrix


def infer_dc_lambdas_for_line(
    p_1x2, p_over: float, line: float = 2.5, rho: float = DIXON_COLES_RHO_V2,
) -> tuple[float, float, float]:
    """Infiere (lam_h, lam_a, rmse) bajo Dixon-Coles para cualquier linea O/U publicada."""
    target = np.asarray(p_1x2, dtype=float)
    tilt = float(np.clip(target[0] - target[2], -0.8, 0.8))
    x0 = np.array([max(0.2, line * (0.5 + 0.30 * tilt)), max(0.2, line * (0.5 - 0.30 * tilt))])
    threshold = int(np.floor(float(line)))  # over 2.5 => total goals >= 3

    def residual(x):
        m = _dc_score_matrix(float(x[0]), float(x[1]), rho=rho)
        p_h = float(np.tril(m, -1).sum())
        p_d = float(np.trace(m))
        p_a = float(np.triu(m, 1).sum())
        g = np.arange(m.shape[0])
        tot = g[:, None] + g[None, :]
        p_ov = float(m[tot > threshold].sum())
        return np.array([p_h - target[0], p_d - target[1], p_a - target[2], p_ov - p_over])

    fit = least_squares(
        residual, np.clip(x0, 0.15, 4.8), bounds=(0.05, 5.5), xtol=1e-9, ftol=1e-9,
    )
    return float(fit.x[0]), float(fit.x[1]), float(np.sqrt(np.mean(residual(fit.x) ** 2)))


def _aggregate_event_odds(
    event_rows: list[dict], *, rho: float = DIXON_COLES_RHO_V2,
) -> dict | None:
    """Agrega cuotas de un evento usando power_devig por casa + Dixon-Coles multi-linea."""
    if not event_rows:
        return None
    sample = event_rows[0]
    home_canon = canonical_team(sample["home_team"])
    away_canon = canonical_team(sample["away_team"])
    books: dict[str, list[dict]] = {}
    for row in event_rows:
        books.setdefault(str(row["bookmaker_key"]), []).append(row)

    h2h_probs: list[np.ndarray] = []
    totals_by_line: dict[float, list[float]] = {}
    per_book_lams: list[tuple[float, float]] = []

    for rows in books.values():
        h2h = {
            canonical_team(item["outcome_name"]): float(item["price"])
            for item in rows
            if item["market_key"] == "h2h" and float(item["price"]) > 1.0
        }
        draw = h2h.get("draw")
        book_p1x2 = None
        if home_canon in h2h and away_canon in h2h and draw:
            book_p1x2 = power_devig([h2h[home_canon], draw, h2h[away_canon]])
            h2h_probs.append(book_p1x2)

        by_pt: dict[float, dict[str, float]] = {}
        for item in rows:
            if item["market_key"] == "totals" and item.get("point") is not None and float(item["price"]) > 1.0:
                pt = round(float(item["point"]), 2)
                by_pt.setdefault(pt, {})[str(item["outcome_name"]).lower()] = float(item["price"])
        best_pt = None
        if 2.5 in by_pt and "over" in by_pt[2.5] and "under" in by_pt[2.5]:
            best_pt = 2.5
        else:
            valid_pts = [pt for pt, vals in by_pt.items() if "over" in vals and "under" in vals]
            if valid_pts:
                best_pt = min(valid_pts, key=lambda pt: abs(pt - 2.5))
        if best_pt is not None:
            p_ov = float(power_devig([by_pt[best_pt]["over"], by_pt[best_pt]["under"]])[0])
            totals_by_line.setdefault(best_pt, []).append(p_ov)
            if book_p1x2 is not None and abs(best_pt - 2.5) < 0.01:
                lh_b, la_b, _ = infer_dc_lambdas_for_line(book_p1x2, p_ov, line=best_pt, rho=rho)
                per_book_lams.append((lh_b, la_b))

    if not h2h_probs or not totals_by_line:
        return {
            "books_h2h": len(h2h_probs),
            "books_totals": sum(len(v) for v in totals_by_line.values()),
            "eligible": False,
            "reason": "missing_h2h_or_totals",
        }
    chosen_line = 2.5 if 2.5 in totals_by_line else max(totals_by_line, key=lambda pt: len(totals_by_line[pt]))
    p_1x2 = np.mean(h2h_probs, axis=0)
    p_over = float(np.mean(totals_by_line[chosen_line]))
    lam_h, lam_a, fit_rmse = infer_dc_lambdas_for_line(p_1x2, p_over, line=chosen_line, rho=rho)
    mat = _dc_score_matrix(lam_h, lam_a, rho=rho)
    p_cs_h = float(mat[:, 0].sum())
    p_cs_a = float(mat[0, :].sum())
    p_2plus_h = float(mat[2:, :].sum())
    p_2plus_a = float(mat[:, 2:].sum())
    iqr_h = float(np.subtract(*np.percentile([x[0] for x in per_book_lams], [75, 25]))) if len(per_book_lams) >= 4 else 0.0
    iqr_a = float(np.subtract(*np.percentile([x[1] for x in per_book_lams], [75, 25]))) if len(per_book_lams) >= 4 else 0.0
    return {
        "books_h2h": len(h2h_probs),
        "books_totals": len(totals_by_line[chosen_line]),
        "totals_line": chosen_line,
        "lam_h_mkt": round(lam_h, 4),
        "lam_a_mkt": round(lam_a, 4),
        "p_cs_h_mkt": round(p_cs_h, 4),
        "p_cs_a_mkt": round(p_cs_a, 4),
        "p_2plus_h": round(p_2plus_h, 4),
        "p_2plus_a": round(p_2plus_a, 4),
        "p_home": round(float(p_1x2[0]), 4),
        "p_draw": round(float(p_1x2[1]), 4),
        "p_away": round(float(p_1x2[2]), 4),
        "iqr_lam": round(max(iqr_h, iqr_a), 4),
        "fit_rmse": round(fit_rmse, 5),
        "eligible": True,
        "reason": None,
    }


def build_market_intel(
    fixtures: list[dict],
    latest_odds_rows: list[dict],
    *,
    open_odds_rows: list[dict] | None = None,
    model_lambdas: dict[int, dict] | None = None,
    min_books_h2h: int = 5,
    min_books_totals: int = 2,
    max_fit_rmse: float = 0.025,
    gw: int | None = None,
    season: str = "2026-27",
) -> dict:
    """Construye contrato `mova-market-intel-v1` con elegibilidad por fixture,
    movimiento apertura->cierre y divergencias directas contra PointsModelV2."""
    def _group_by_event(rows: list[dict]) -> dict[str, list[dict]]:
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            grouped.setdefault(str(row["provider_event_id"]), []).append(row)
        return grouped

    latest_events = _group_by_event(latest_odds_rows)
    open_events = _group_by_event(open_odds_rows or [])
    model_map = model_lambdas or {}

    def _match_event(fixture: dict, events_map: dict[str, list[dict]]) -> tuple[str | None, list[dict]]:
        fk = pd.Timestamp(fixture["kickoff_time"])
        fh = canonical_team(fixture["home_team"])
        fa = canonical_team(fixture["away_team"])
        matches = []
        for eid, erows in events_map.items():
            sample = erows[0]
            if (
                abs((pd.Timestamp(sample["commence_time"]) - fk).total_seconds()) <= 3600
                and canonical_team(sample["home_team"]) == fh
                and canonical_team(sample["away_team"]) == fa
            ):
                matches.append((eid, erows))
        return matches[0] if len(matches) == 1 else (None, [])

    eligible_list: list[dict] = []
    ineligible_list: list[dict] = []

    for fx in fixtures:
        fid = int(fx["fixture"])
        eid, erows = _match_event(fx, latest_events)
        if not eid:
            ineligible_list.append({
                "fixture": fid, "home_team": fx["home_team"], "away_team": fx["away_team"],
                "reason": "no_odds_event_matched",
            })
            continue
        agg = _aggregate_event_odds(erows)
        if not agg or not agg.get("eligible"):
            ineligible_list.append({
                "fixture": fid, "home_team": fx["home_team"], "away_team": fx["away_team"],
                "reason": (agg or {}).get("reason", "incomplete_markets"),
            })
            continue
        if agg["books_h2h"] < min_books_h2h or agg["books_totals"] < min_books_totals:
            ineligible_list.append({
                "fixture": fid, "home_team": fx["home_team"], "away_team": fx["away_team"],
                "reason": f"low_bookmakers(h2h={agg['books_h2h']},totals={agg['books_totals']})",
            })
            continue
        if agg["fit_rmse"] > max_fit_rmse:
            ineligible_list.append({
                "fixture": fid, "home_team": fx["home_team"], "away_team": fx["away_team"],
                "reason": f"high_fit_rmse({agg['fit_rmse']:.4f})",
            })
            continue

        # Movimiento apertura -> ultimo snapshot
        delta_open_h = None
        delta_open_a = None
        if eid in open_events:
            open_agg = _aggregate_event_odds(open_events[eid])
            if open_agg and open_agg.get("eligible"):
                delta_open_h = round(agg["lam_h_mkt"] - open_agg["lam_h_mkt"], 4)
                delta_open_a = round(agg["lam_a_mkt"] - open_agg["lam_a_mkt"], 4)

        # Contraste directo contra PointsModelV2 si esta disponible
        v2 = model_map.get(fid)
        d_lam_h = d_lam_a = d_cs_h = d_cs_a = None
        div_flag = False
        if v2:
            d_lam_h = round(agg["lam_h_mkt"] - float(v2["lam_h_v2"]), 4)
            d_lam_a = round(agg["lam_a_mkt"] - float(v2["lam_a_v2"]), 4)
            d_cs_h = round(agg["p_cs_h_mkt"] - float(v2["p_cs_h_v2"]), 4)
            d_cs_a = round(agg["p_cs_a_mkt"] - float(v2["p_cs_a_v2"]), 4)
            div_flag = bool(
                max(abs(d_cs_h), abs(d_cs_a)) >= 0.06
                or max(abs(d_lam_h), abs(d_lam_a)) >= 0.25
            )

        eligible_list.append({
            "fixture": fid,
            "kickoff_time": str(fx["kickoff_time"]),
            "home_team": fx["home_team"],
            "away_team": fx["away_team"],
            **{k: v for k, v in agg.items() if k not in {"eligible", "reason"}},
            "delta_lam_h_open_to_latest": delta_open_h,
            "delta_lam_a_open_to_latest": delta_open_a,
            "delta_lam_h_mkt_minus_v2": d_lam_h,
            "delta_lam_a_mkt_minus_v2": d_lam_a,
            "delta_cs_h_mkt_minus_v2": d_cs_h,
            "delta_cs_a_mkt_minus_v2": d_cs_a,
            "divergence_flag": div_flag,
        })

    eligible_list.sort(key=lambda item: (-max(item["p_cs_h_mkt"], item["p_cs_a_mkt"]), item["fixture"]))
    return {
        "schema": "mova-market-intel-v1",
        "season": season,
        "gw": gw,
        "coverage": {
            "fixtures_total": len(fixtures),
            "eligible_fixtures": len(eligible_list),
            "coverage_ratio": round(len(eligible_list) / len(fixtures), 4) if fixtures else 0.0,
            "ineligible_fixtures": ineligible_list,
        },
        "fixtures": eligible_list,
    }
    return matrix / matrix.sum()


def infer_dixon_coles_lambdas(
    p_1x2, p_over_25: float, *, rho: float = DIXON_COLES_RHO_V2
) -> tuple[float, float, float, float, float]:
    """Infer (lambda_home, lambda_away, p_cs_home, p_cs_away, fit_rmse) under Dixon-Coles."""
    target = np.asarray(p_1x2, dtype=float)
    tilt = float(np.clip(target[0] - target[2], -0.8, 0.8))
    x0 = np.clip([2.7 * (0.5 + 0.32 * tilt), 2.7 * (0.5 - 0.32 * tilt)], 0.25, 4.0)

    def residual(x):
        m = _dc_score_matrix(float(x[0]), float(x[1]), rho=rho)
        p_h = float(np.tril(m, -1).sum())
        p_d = float(np.trace(m))
        p_a = float(np.triu(m, 1).sum())
        p_o = float(1.0 - sum(m[i, j] for i in range(3) for j in range(3) if i + j <= 2))
        return np.array([p_h - target[0], p_d - target[1], p_a - target[2], p_o - p_over_25])

    fit = least_squares(residual, x0, bounds=(0.1, 5.0), xtol=1e-8, ftol=1e-8)
    lh, la = float(fit.x[0]), float(fit.x[1])
    m = _dc_score_matrix(lh, la, rho=rho)
    cs_h = float(m[:, 0].sum())
    cs_a = float(m[0, :].sum())
    rmse = float(np.sqrt(np.mean(residual(fit.x) ** 2)))
    return lh, la, cs_h, cs_a, rmse


class MarketDixonColesPointsModel(PointsModelV2):
    """Two-sided (attack + defense) pre-deadline Dixon-Coles market odds adapter for PointsModelV2."""

    def __init__(
        self,
        base: PointsModelV2,
        context: list[dict],
        *,
        weight_def: float = MARKET_WEIGHT_DEF_V2,
        weight_att: float = MARKET_WEIGHT_ATT_V2,
        rho: float = DIXON_COLES_RHO_V2,
    ):
        self.__dict__ = copy.deepcopy(base.__dict__)
        self._market_weight_def = float(weight_def)
        self._market_weight_att = float(weight_att)
        self._dc_rho = float(rho)
        self._market_context: dict[int, tuple[float, float, float, float]] = {}
        for row in context:
            lh = float(row["lambda_home"])
            la = float(row["lambda_away"])
            if "p_cs_home" in row and "p_cs_away" in row:
                cs_h, cs_a = float(row["p_cs_home"]), float(row["p_cs_away"])
            else:
                m = _dc_score_matrix(lh, la, rho=self._dc_rho)
                cs_h, cs_a = float(m[:, 0].sum()), float(m[0, :].sum())
            self._market_context[int(row["fixture"])] = (lh, la, cs_h, cs_a)

    def _apply_market_override(
        self,
        roster: pd.DataFrame,
        lam_team: np.ndarray,
        lam_opp: np.ndarray,
        p_cs_full: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        lt = lam_team.copy()
        lo = lam_opp.copy()
        cs = p_cs_full.copy()
        work = roster.reset_index(drop=True)
        fixtures = pd.to_numeric(work.get("fixture"), errors="coerce")
        homes = pd.to_numeric(work.get("was_home"), errors="coerce") == 1
        w_a, w_d = self._market_weight_att, self._market_weight_def
        for fid, (lh, la, cs_h, cs_a) in self._market_context.items():
            in_fix = fixtures == fid
            h_mask = (in_fix & homes).to_numpy()
            a_mask = (in_fix & ~homes).to_numpy()
            if h_mask.any():
                lt[h_mask] = w_a * max(lh, 0.1) + (1.0 - w_a) * np.maximum(lt[h_mask], 0.1)
                lo[h_mask] = np.exp(w_d * np.log(max(la, 0.1)) + (1.0 - w_d) * np.log(np.maximum(lo[h_mask], 0.1)))
                cs[h_mask] = np.clip(w_d * cs_h + (1.0 - w_d) * cs[h_mask], 0.01, 0.85)
            if a_mask.any():
                lt[a_mask] = w_a * max(la, 0.1) + (1.0 - w_a) * np.maximum(lt[a_mask], 0.1)
                lo[a_mask] = np.exp(w_d * np.log(max(lh, 0.1)) + (1.0 - w_d) * np.log(np.maximum(lo[a_mask], 0.1)))
                cs[a_mask] = np.clip(w_d * cs_a + (1.0 - w_d) * cs[a_mask], 0.01, 0.85)
        return np.clip(lt, 0.1, 5.5), np.clip(lo, 0.05, 5.5), cs
