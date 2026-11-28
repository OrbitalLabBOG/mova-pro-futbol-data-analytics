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
MARKET_WEIGHT_DEF_V2 = 0.75
MARKET_WEIGHT_ATT_V2 = 0.65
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
        one_x_two, totals = [], []
        for rows in books.values():
            h2h = {canonical_team(item["outcome_name"]): float(item["price"])
                   for item in rows if item["market_key"] == "h2h"}
            home = canonical_team(sample["home_team"])
            away = canonical_team(sample["away_team"])
            draw = h2h.get("draw")
            if home in h2h and away in h2h and draw:
                one_x_two.append(_devig([h2h[home], draw, h2h[away]]))
            line = {str(item["outcome_name"]).lower(): float(item["price"])
                    for item in rows if item["market_key"] == "totals"
                    and item.get("point") is not None and abs(float(item["point"]) - 2.5) < .01}
            if "over" in line and "under" in line:
                totals.append(_devig([line["over"], line["under"]])[0])
        if not one_x_two or not totals:
            continue
        p = np.mean(one_x_two, axis=0)
        lam_h, lam_a, fit = infer_lambdas(p, float(np.mean(totals)))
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
                lt[h_mask] = np.exp(w_a * np.log(max(lh, 0.1)) + (1.0 - w_a) * np.log(np.maximum(lt[h_mask], 0.1)))
                lo[h_mask] = np.exp(w_d * np.log(max(la, 0.1)) + (1.0 - w_d) * np.log(np.maximum(lo[h_mask], 0.1)))
                cs[h_mask] = np.clip(w_d * cs_h + (1.0 - w_d) * cs[h_mask], 0.01, 0.85)
            if a_mask.any():
                lt[a_mask] = np.exp(w_a * np.log(max(la, 0.1)) + (1.0 - w_a) * np.log(np.maximum(lt[a_mask], 0.1)))
                lo[a_mask] = np.exp(w_d * np.log(max(lh, 0.1)) + (1.0 - w_d) * np.log(np.maximum(lo[a_mask], 0.1)))
                cs[a_mask] = np.clip(w_d * cs_a + (1.0 - w_d) * cs[a_mask], 0.01, 0.85)
        return np.clip(lt, 0.1, 5.5), np.clip(lo, 0.05, 5.5), cs
