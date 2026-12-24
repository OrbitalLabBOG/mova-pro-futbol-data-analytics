"""Points v2.2: Hierarchical Time-Decayed Rates, Price Priors, xG Team Strength,
Team-Goal Allocation, Gamma-Poisson CS, Fixture DefCon, and Match-Level Bonus Conservation.

Implements the exact PointsModel public interface (.fit, .prepare_history, .project) so it
plugs seamlessly into points_projection, fixture_horizon_projection, and project_snapshot.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from scipy.stats import nbinom

from mova_fpl.models.cleansheet import CleanSheetModel, esperanza_division
from mova_fpl.models.defcon import DefConModel
from mova_fpl.models.features.points_features import normaliza_posicion
from mova_fpl.models.points import COMPONENTES, PointsModel
from mova_fpl.rules.base import Position

NOMBRE = "points"
VERSION_V2 = "2.0.0"


def esperanza_division_nb(lam: np.ndarray, divisor: int, alpha: float) -> np.ndarray:
    """Exact E[floor(X / divisor)] under Negative Binomial(mean=lam, disp=alpha).

    Consistent with Gamma-Poisson clean-sheet probability (1 + lam/alpha)^(-alpha).
    """
    arr = np.maximum(np.asarray(lam, dtype=float), 0.0)
    if alpha <= 0.0 or not np.isfinite(alpha):
        return esperanza_division(arr, divisor)
    p = alpha / (alpha + np.maximum(arr, 1e-9))
    k = np.arange(0, 16, dtype=float)[:, None]
    pmf = nbinom.pmf(k, alpha, p[None, :])
    return np.where(arr <= 1e-9, 0.0, np.sum((k // int(divisor)) * pmf, axis=0))


def simulate_match_bonus_mc(
    bps_base_per90: np.ndarray,
    exp_g: np.ndarray,
    exp_a: np.ndarray,
    p_play: np.ndarray,
    p60: np.ndarray,
    lam_team: np.ndarray,
    lam_opp: np.ndarray,
    pos_arr: np.ndarray,
    team_arr: np.ndarray,
    *,
    cs_alpha: float = 8.0,
    target_per_match: float = 6.20,
    n_sims: int = 400,
    base_sigma: float = 6.5,
    seed: int = 42,
) -> np.ndarray:
    """Deterministic-seed vectorized Monte Carlo Top-3 BPS bonus simulator for one fixture.

    Models match-level coupling (team NegBin goals -> simultaneous clean sheets and
    discrete goal/assist BPS spikes) so E[Top3(BPS)] captures Jensen convexity.
    """
    m = len(bps_base_per90)
    if m == 0:
        return np.zeros(0, dtype=float)
    rng = np.random.default_rng(seed)

    uniq_teams = list(dict.fromkeys(team_arr))
    team_goals: dict[str, np.ndarray] = {}
    team_opp_goals: dict[str, np.ndarray] = {}
    if len(uniq_teams) == 2:
        t0, t1 = uniq_teams[0], uniq_teams[1]
        i0 = int(np.where(team_arr == t0)[0][0])
        i1 = int(np.where(team_arr == t1)[0][0])
        lam0 = max(0.05, float(lam_team[i0]))
        lam1 = max(0.05, float(lam_team[i1]))
        g0 = rng.poisson(rng.gamma(cs_alpha, lam0 / cs_alpha, size=n_sims))
        g1 = rng.poisson(rng.gamma(cs_alpha, lam1 / cs_alpha, size=n_sims))
        team_goals[t0], team_opp_goals[t0] = g0, g1
        team_goals[t1], team_opp_goals[t1] = g1, g0
    else:
        for t in uniq_teams:
            it = int(np.where(team_arr == t)[0][0])
            lt = max(0.05, float(lam_team[it]))
            lo = max(0.05, float(lam_opp[it]))
            team_goals[t] = rng.poisson(rng.gamma(cs_alpha, lt / cs_alpha, size=n_sims))
            team_opp_goals[t] = rng.poisson(rng.gamma(cs_alpha, lo / cs_alpha, size=n_sims))

    u = rng.random((m, n_sims))
    played = u < p_play[:, None]
    played60 = u < p60[:, None]
    min_frac = np.where(played60, 85.0 / 90.0, np.where(played, 25.0 / 90.0, 0.0))

    p_safe = np.maximum(p_play, 1e-4)
    g_cond = np.maximum(exp_g / p_safe, 0.0)
    a_cond = np.maximum(exp_a / p_safe, 0.0)

    g_bps_w = np.where(pos_arr == "FWD", 24.0, np.where(pos_arr == "MID", 18.0, 12.0))
    is_def_gk = np.isin(pos_arr, ["GKP", "GK", "DEF"])
    cs_prob_approx = (1.0 + np.maximum(lam_opp, 0.0) / cs_alpha) ** (-cs_alpha)
    mu_base90 = np.clip(
        bps_base_per90
        - (g_bps_w * g_cond + 9.0 * a_cond + np.where(is_def_gk, 12.0 * cs_prob_approx - 4.0 * lam_opp, 0.0)),
        4.0,
        32.0,
    )

    goals_draw = np.zeros((m, n_sims), dtype=float)
    for t in uniq_teams:
        idx_t = np.where(team_arr == t)[0]
        gt = team_goals[t]
        w = (g_cond[idx_t, None] + 1e-4) * played[idx_t]
        w_sum = w.sum(axis=0, keepdims=True)
        max_g = int(gt.max()) if len(gt) > 0 else 0
        if max_g > 0 and len(idx_t) > 0:
            probs = np.where(w_sum > 0, w / np.maximum(w_sum, 1e-9), 1.0 / len(idx_t))
            cdf = np.cumsum(probs, axis=0)
            cdf[-1, :] = 1.0
            for k in range(max_g):
                active_s = gt > k
                if not active_s.any():
                    break
                r_u = rng.random(int(active_s.sum()))
                picks = np.clip((cdf[:, active_s] < r_u[None, :]).sum(axis=0), 0, len(idx_t) - 1)
                goals_draw[idx_t[picks], np.where(active_s)[0]] += 1.0

    assists_draw = np.zeros((m, n_sims), dtype=float)
    for t in uniq_teams:
        idx_t = np.where(team_arr == t)[0]
        lt = max(0.2, float(lam_team[idx_t[0]]))
        scale_t = np.clip(team_goals[t] / lt, 0.0, 4.0)
        lam_a_sim = np.minimum(a_cond[idx_t, None] * scale_t[None, :], 2.5) * played[idx_t]
        assists_draw[idx_t] = rng.poisson(lam_a_sim)

    cs_bps = np.zeros((m, n_sims), dtype=float)
    gc_bps = np.zeros((m, n_sims), dtype=float)
    for t in uniq_teams:
        idx_t = np.where(team_arr == t)[0]
        opp_g = team_opp_goals[t]
        def_mask = is_def_gk[idx_t][:, None]
        cs_bps[idx_t] = np.where(def_mask & played60[idx_t] & (opp_g[None, :] == 0), 12.0, 0.0)
        gc_bps[idx_t] = np.where(def_mask & played[idx_t], -4.0 * opp_g[None, :] * min_frac[idx_t], 0.0)

    noise = rng.normal(0.0, base_sigma, size=(m, n_sims)) * np.sqrt(np.maximum(min_frac, 0.0))
    bps_total = mu_base90[:, None] * min_frac + g_bps_w[:, None] * goals_draw + 9.0 * assists_draw + cs_bps + gc_bps + noise
    bps_total = np.where(played, bps_total, -1e6)

    bonus_pts = np.zeros((m, n_sims), dtype=float)
    k_top = min(3, m)
    top_idx = np.argpartition(-bps_total, k_top - 1, axis=0)[:k_top, :]
    top_vals = np.take_along_axis(bps_total, top_idx, axis=0)
    order = np.argsort(-top_vals, axis=0)
    sorted_idx = np.take_along_axis(top_idx, order, axis=0)
    sim_arange = np.arange(n_sims)
    if k_top >= 1:
        bonus_pts[sorted_idx[0], sim_arange] = 3.0
    if k_top >= 2:
        bonus_pts[sorted_idx[1], sim_arange] = 2.0
    if k_top >= 3:
        bonus_pts[sorted_idx[2], sim_arange] = 1.0

    bonus_pts = np.where(played, bonus_pts, 0.0)
    mean_bon = bonus_pts.mean(axis=1)
    total_bon = float(mean_bon.sum())
    if total_bon > 1e-6:
        mean_bon = mean_bon * (float(target_per_match) / total_bon)
    return mean_bon

_RATE_SPECS = (
    ("goals_scored", "g90"),
    ("assists", "a90"),
    ("expected_goals", "xg90"),
    ("expected_assists", "xa90"),
    ("defensive_contribution", "defcon90"),
    ("bps", "bps90"),
    ("yellow_cards", "yc90"),
    ("red_cards", "rc90"),
    ("saves", "saves90"),
    ("penalties_saved", "ps90"),
    ("own_goals", "og90"),
)


@dataclass
class PointsModelV2(PointsModel):
    """Champion Points v2.2 engine with hierarchical recency, xG strength, and match conservation."""

    name: str = NOMBRE
    version: str = VERSION_V2
    half_life_gw: float = 20.0
    other_season_gamma: float = 0.70
    other_team_kappa: float = 0.50
    omega_goals: float = 0.20
    k_attack: float = 9.0
    k_defcon: float = 4.0
    k_cards: float = 14.0
    k_team: float = 6.0
    team_prior_gamma: float = 0.60
    use_price_prior: bool = True
    use_xg_team_strength: bool = True
    use_match_bonus: bool = True
    use_fixture_defcon: bool = True
    defcon_beta: float = 0.20
    bonus_gamma: float = 1.25
    bonus_target_per_match: float = 6.20
    cs_alpha: float = 8.0
    card_scale: float = 1.0
    use_negbin_conceded: bool = True
    use_mc_bonus: bool = True
    mc_bonus_weight: float = 0.50
    mc_bonus_sims: int = 400

    # Learned global parameters (strictly from training seasons)
    minutos_parcial: float = 25.0
    minutos_completo: float = 85.0
    finishing: dict = field(default_factory=dict)
    creating: dict = field(default_factory=dict)
    price_priors: dict = field(default_factory=dict)
    pos_priors: dict = field(default_factory=dict)
    promoted_att: float = 0.80
    promoted_def: float = 1.22
    defcon: DefConModel = field(default_factory=DefConModel)
    cleansheet: CleanSheetModel = field(default_factory=CleanSheetModel)
    metadata: dict = field(default_factory=dict)

    def fit(self, df: pd.DataFrame) -> "PointsModelV2":
        if df.empty:
            self.metadata = {"filas_ajuste": 0, "architecture": "v2_hierarchical_recency"}
            return self

        work = df.copy()
        work["position"] = normaliza_posicion(work["position"]).fillna("MID")
        work["minutes"] = pd.to_numeric(work["minutes"], errors="coerce").fillna(0.0)
        played = work[work["minutes"] > 0].copy()

        mins = played["minutes"].astype(float)
        p_part, p_full = mins[mins < 60], mins[mins >= 60]
        if len(p_part) > 100:
            self.minutos_parcial = float(p_part.mean())
        if len(p_full) > 100:
            self.minutos_completo = float(p_full.mean())

        self.finishing = {}
        self.creating = {}
        for pos in ("GKP", "DEF", "MID", "FWD"):
            sub = played[played["position"] == pos]
            if "expected_goals" in sub.columns and "goals_scored" in sub.columns:
                xg = pd.to_numeric(sub["expected_goals"], errors="coerce")
                gs = pd.to_numeric(sub["goals_scored"], errors="coerce")
                m_xg = xg.notna() & gs.notna()
                self.finishing[pos] = (
                    float(np.clip(gs[m_xg].sum() / max(float(xg[m_xg].sum()), 1.0), 0.7, 1.4))
                    if xg[m_xg].sum() > 30
                    else 1.0
                )
            else:
                self.finishing[pos] = 1.0
            if "expected_assists" in sub.columns and "assists" in sub.columns:
                xa = pd.to_numeric(sub["expected_assists"], errors="coerce")
                ass = pd.to_numeric(sub["assists"], errors="coerce")
                m_xa = xa.notna() & ass.notna()
                self.creating[pos] = (
                    float(np.clip(ass[m_xa].sum() / max(float(xa[m_xa].sum()), 1.0), 0.7, 2.5))
                    if xa[m_xa].sum() > 30
                    else 1.0
                )
            else:
                self.creating[pos] = 1.0

        recent_seasons = sorted(played["season"].astype(str).unique())[-3:]
        rec = played[played["season"].astype(str).isin(recent_seasons)].copy()
        rec["n90"] = rec["minutes"] / 90.0
        rec["price"] = pd.to_numeric(rec.get("value", 50.0), errors="coerce").fillna(50.0) / 10.0

        self.pos_priors = {}
        self.price_priors = {}
        for pos in ("GKP", "DEF", "MID", "FWD"):
            sub = rec[rec["position"] == pos]
            self.pos_priors[pos] = {}
            self.price_priors[pos] = {}
            for raw_c, r_name in _RATE_SPECS:
                if raw_c not in sub.columns:
                    self.pos_priors[pos][r_name] = 0.0
                    continue
                v = pd.to_numeric(sub[raw_c], errors="coerce")
                valid = v.notna()
                if valid.sum() > 50:
                    n_v = sub.loc[valid, "n90"]
                    self.pos_priors[pos][r_name] = float(v[valid].sum() / max(float(n_v.sum()), 1.0))
                    if r_name in ("g90", "a90", "xg90", "xa90", "bps90") and "player_key" in sub.columns:
                        sv = sub.loc[valid].assign(_val=v[valid])
                        agg = sv.groupby(["player_key", "season"]).agg(
                            val=("_val", "sum"), n90=("n90", "sum"), price=("price", "mean")
                        )
                        agg = agg[agg["n90"] >= 3.0]
                        if len(agg) >= 20:
                            y = (agg["val"] / agg["n90"]).to_numpy()
                            x = agg["price"].to_numpy()
                            w = agg["n90"].to_numpy()
                            xm = float(np.average(x, weights=w))
                            ym = float(np.average(y, weights=w))
                            denom = float(np.sum(w * (x - xm) ** 2))
                            slope = float(np.sum(w * (x - xm) * (y - ym)) / denom) if denom > 1e-6 else 0.0
                            self.price_priors[pos][r_name] = (xm, ym, max(0.0, slope))
                else:
                    self.pos_priors[pos][r_name] = 0.0

        seasons = sorted(work["season"].astype(str).unique())
        prom_atts, prom_defs = [], []
        if {"team", "was_home", "team_h_score", "team_a_score"}.issubset(work.columns):
            for i in range(1, len(seasons)):
                s_cur, s_prev = seasons[i], seasons[i - 1]
                t_prev = set(work.loc[work["season"].astype(str) == s_prev, "team"].astype(str).unique())
                cur = work[work["season"].astype(str) == s_cur].drop_duplicates(["gw", "fixture", "team"])
                if cur.empty:
                    continue
                lh = pd.to_numeric(cur["was_home"], errors="coerce") == 1
                gf = np.where(lh, pd.to_numeric(cur["team_h_score"], errors="coerce"),
                              pd.to_numeric(cur["team_a_score"], errors="coerce"))
                ga = np.where(lh, pd.to_numeric(cur["team_a_score"], errors="coerce"),
                              pd.to_numeric(cur["team_h_score"], errors="coerce"))
                cur = cur.assign(_gf=gf, _ga=ga).dropna(subset=["_gf", "_ga"])
                if cur.empty:
                    continue
                lg_mean = float(cur["_gf"].mean()) or 1.35
                for team_name, grp in cur.groupby("team"):
                    if str(team_name) not in t_prev and len(grp) >= 20:
                        prom_atts.append(float(grp["_gf"].mean() / lg_mean))
                        prom_defs.append(float(grp["_ga"].mean() / lg_mean))
        if prom_atts:
            self.promoted_att = float(np.mean(prom_atts))
            self.promoted_def = float(np.mean(prom_defs))

        self.defcon = DefConModel().fit(work)
        self.metadata = {
            "architecture": "v2_hierarchical_recency",
            "filas_ajuste": int(len(df)),
            "temporadas": seasons,
            "minutos_parcial": round(self.minutos_parcial, 1),
            "minutos_completo": round(self.minutos_completo, 1),
            "defcon_sin_datos": bool(self.defcon.sin_datos),
            "definicion": self.finishing,
            "creacion": self.creating,
            "promoted_att": round(self.promoted_att, 3),
            "promoted_def": round(self.promoted_def, 3),
        }
        return self

    def _season_team_stats(self, sub: pd.DataFrame):
        if sub.empty or not {"gw", "fixture", "team"}.issubset(sub.columns):
            return {}, {}, 1.38, 1.09, 0.91, {}
        matches = sub.drop_duplicates(["season", "gw", "fixture", "team"]).copy()
        lh = pd.to_numeric(matches.get("was_home", 0.5), errors="coerce") == 1
        gf_col = np.where(
            lh,
            pd.to_numeric(matches.get("team_h_score", np.nan), errors="coerce"),
            pd.to_numeric(matches.get("team_a_score", np.nan), errors="coerce"),
        )
        ga_col = np.where(
            lh,
            pd.to_numeric(matches.get("team_a_score", np.nan), errors="coerce"),
            pd.to_numeric(matches.get("team_h_score", np.nan), errors="coerce"),
        )
        matches = matches.assign(_gf=gf_col, _ga=ga_col)

        if self.use_xg_team_strength and "expected_goals" in sub.columns:
            xg_for = sub.groupby(["season", "gw", "fixture", "team"])["expected_goals"].apply(
                lambda s: pd.to_numeric(s, errors="coerce").sum(min_count=1)
            ).reset_index(name="_xgf")
            matches = matches.merge(xg_for, on=["season", "gw", "fixture", "team"], how="left")
            opp_xg = xg_for.rename(columns={"team": "_opp_t", "_xgf": "_xga"})
            # Pair team with opponent within same fixture
            fix_teams = matches[["season", "gw", "fixture", "team"]].merge(
                opp_xg, on=["season", "gw", "fixture"], how="left"
            )
            fix_teams = fix_teams[fix_teams["team"] != fix_teams["_opp_t"]].drop_duplicates(
                ["season", "gw", "fixture", "team"]
            )
            matches = matches.merge(
                fix_teams[["season", "gw", "fixture", "team", "_xga"]],
                on=["season", "gw", "fixture", "team"], how="left",
            )
            matches["_eff_f"] = np.where(
                matches["_xgf"].notna() & matches["_gf"].notna(),
                0.65 * matches["_xgf"] + 0.35 * matches["_gf"],
                matches["_gf"],
            )
            matches["_eff_a"] = np.where(
                matches["_xga"].notna() & matches["_ga"].notna(),
                0.65 * matches["_xga"] + 0.35 * matches["_ga"],
                matches["_ga"],
            )
        else:
            matches["_eff_f"] = matches["_gf"]
            matches["_eff_a"] = matches["_ga"]

        matches = matches.dropna(subset=["_eff_f", "_eff_a"])
        if matches.empty:
            return {}, {}, 1.38, 1.09, 0.91, {}

        mean_g = float(matches["_eff_f"].mean()) or 1.38
        h_mask = pd.to_numeric(matches["was_home"], errors="coerce") == 1
        h_mean = float(matches.loc[h_mask, "_eff_f"].mean()) if h_mask.any() else mean_g * 1.09
        a_mean = float(matches.loc[~h_mask, "_eff_f"].mean()) if (~h_mask).any() else mean_g * 0.91
        h_f = float(np.clip(h_mean / max(mean_g, 0.5), 1.02, 1.18))
        a_f = float(np.clip(a_mean / max(mean_g, 0.5), 0.82, 0.98))

        att, def_, counts = {}, {}, {}
        for team_name, grp in matches.groupby("team"):
            t = str(team_name)
            att[t] = float(grp["_eff_f"].mean() / max(mean_g, 0.5))
            def_[t] = float(grp["_eff_a"].mean() / max(mean_g, 0.5))
            counts[t] = float(len(grp))
        return att, def_, mean_g, h_f, a_f, counts

    def _team_strength_causal(self, history: pd.DataFrame, cur_season: str) -> dict:
        if history.empty:
            return {"att": {}, "def": {}, "mean_g": 1.38, "home_f": 1.09, "away_f": 0.91, "prev_teams": set()}
        seasons = sorted(history["season"].astype(str).unique())
        prev_candidates = [s for s in seasons if s < str(cur_season)]
        prev_season = prev_candidates[-1] if prev_candidates else None

        prev_att, prev_def = {}, {}
        if prev_season is not None:
            pa, pd_, _, _, _, _ = self._season_team_stats(history[history["season"].astype(str) == prev_season])
            for t in pa:
                prev_att[t] = 1.0 + self.team_prior_gamma * (pa[t] - 1.0)
                prev_def[t] = 1.0 + self.team_prior_gamma * (pd_[t] - 1.0)

        cur_sub = history[history["season"].astype(str) == str(cur_season)]
        ca, cd, mean_g, h_f, a_f, cn = self._season_team_stats(cur_sub)
        if not ca:
            mean_g, h_f, a_f = 1.38, 1.09, 0.91

        all_teams = set(ca) | set(prev_att)
        final_att, final_def = {}, {}
        for t in all_teams:
            p_a = prev_att.get(t, self.promoted_att)
            p_d = prev_def.get(t, self.promoted_def)
            n_t = cn.get(t, 0.0)
            final_att[t] = (n_t * ca.get(t, p_a) + self.k_team * p_a) / (n_t + self.k_team)
            final_def[t] = (n_t * cd.get(t, p_d) + self.k_team * p_d) / (n_t + self.k_team)

        return {
            "att": final_att, "def": final_def, "mean_g": mean_g,
            "home_f": h_f, "away_f": a_f, "prev_teams": set(prev_att),
        }

    def prepare_history(self, history: pd.DataFrame) -> dict:
        if (
            self.defcon.sin_datos
            and "defensive_contribution" in history.columns
            and pd.to_numeric(history["defensive_contribution"], errors="coerce").notna().sum() > 200
        ):
            self.defcon = DefConModel().fit(history)
        return {"history": history, "team_strength_cache": {}}

    def _player_rates_causal(
        self, history: pd.DataFrame, roster: pd.DataFrame, cur_season: str, cur_gw: int
    ) -> pd.DataFrame:
        pkeys = roster["player_key"].fillna("desconocido").to_numpy()
        pos_arr = normaliza_posicion(roster["position"]).fillna("MID").to_numpy()
        price_arr = pd.to_numeric(roster.get("value", 50.0), errors="coerce").fillna(50.0).to_numpy() / 10.0

        rate_k = {
            "g90": self.k_attack, "a90": self.k_attack,
            "xg90": self.k_attack, "xa90": self.k_attack,
            "defcon90": self.k_defcon, "bps90": 5.0,
            "yc90": self.k_cards, "rc90": self.k_cards,
            "saves90": 4.0, "ps90": 15.0, "og90": 15.0,
        }

        if history.empty:
            h = pd.DataFrame()
        else:
            recent_seasons = sorted(history["season"].astype(str).unique())[-3:]
            mins = pd.to_numeric(history["minutes"], errors="coerce").fillna(0.0)
            h = history[(history["season"].astype(str).isin(recent_seasons)) & (mins > 0)].copy()
            if not h.empty:
                h["player_key"] = h["player_key"].fillna("desconocido")
                s_idx = {s: i for i, s in enumerate(sorted(set(recent_seasons) | {str(cur_season)}))}
                cur_t = s_idx[str(cur_season)] * 38 + int(cur_gw)
                h_t = h["season"].astype(str).map(s_idx).to_numpy() * 38 + pd.to_numeric(h["gw"], errors="coerce").fillna(1).to_numpy()
                delta_gw = np.maximum(1.0, cur_t - h_t)
                cur_club = dict(zip(pkeys, roster["team"].astype(str)))
                same_season = (h["season"].astype(str) == str(cur_season)).to_numpy()
                same_club = (h["team"].astype(str) == h["player_key"].map(cur_club).fillna("")).to_numpy()
                w = (
                    np.exp2(-delta_gw / self.half_life_gw)
                    * np.where(same_season, 1.0, self.other_season_gamma)
                    * np.where(same_club, 1.0, self.other_team_kappa)
                )
                h["_w"] = w
                h["_wn90"] = w * (pd.to_numeric(h["minutes"], errors="coerce").fillna(0.0).to_numpy(dtype=float) / 90.0)

        out = pd.DataFrame(index=roster.index)
        if not h.empty:
            wn90_by_pk = h.groupby("player_key")["_wn90"].sum()
            out["n90"] = pd.Series(pkeys).map(wn90_by_pk).fillna(0.0).to_numpy(dtype=float)
        else:
            out["n90"] = np.zeros(len(roster), dtype=float)

        for raw_c, r_name in _RATE_SPECS:
            k_val = rate_k[r_name]
            prior_vec = np.zeros(len(roster), dtype=float)
            for i, (p, pr) in enumerate(zip(pos_arr, price_arr)):
                base_p = self.pos_priors.get(p, {}).get(r_name, 0.0)
                if self.use_price_prior and r_name in self.price_priors.get(p, {}):
                    xm, ym, sl = self.price_priors[p][r_name]
                    prior_vec[i] = max(0.0, ym + sl * (pr - xm))
                else:
                    prior_vec[i] = base_p

            if not h.empty and raw_c in h.columns:
                vals = pd.to_numeric(h[raw_c], errors="coerce")
                valid = vals.notna()
                if valid.any():
                    hv = h.loc[valid]
                    num = vals[valid].to_numpy(dtype=float) * hv["_w"].to_numpy()
                    den = hv["_wn90"].to_numpy()
                    s_num = pd.Series(num, index=hv["player_key"]).groupby(level=0).sum()
                    s_den = pd.Series(den, index=hv["player_key"]).groupby(level=0).sum()
                    obs_num = pd.Series(pkeys).map(s_num).fillna(0.0).to_numpy(dtype=float)
                    obs_den = pd.Series(pkeys).map(s_den).fillna(0.0).to_numpy(dtype=float)
                    out[r_name] = (obs_num + k_val * prior_vec) / (obs_den + k_val)
                else:
                    out[r_name] = prior_vec
            else:
                out[r_name] = prior_vec

        fin = np.array([self.finishing.get(p, 1.0) for p in pos_arr], dtype=float)
        cre = np.array([self.creating.get(p, 1.0) for p in pos_arr], dtype=float)
        out["goal_rate90"] = (1.0 - self.omega_goals) * (out["xg90"] * fin) + self.omega_goals * out["g90"]
        out["assist_rate90"] = (1.0 - self.omega_goals) * (out["xa90"] * cre) + self.omega_goals * out["a90"]
        return out

    def _apply_market_override(
        self,
        roster: pd.DataFrame,
        lam_team: np.ndarray,
        lam_opp: np.ndarray,
        p_cs_full: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Hook overridden by MarketDixonColesPointsModel for two-sided pre-deadline market odds."""
        return lam_team, lam_opp, p_cs_full

    def project(
        self,
        history: pd.DataFrame,
        roster: pd.DataFrame,
        minutes_proba: np.ndarray,
        scoring,
        umbrales: dict,
        equipos: dict | None = None,
        prepared: dict | None = None,
    ) -> pd.DataFrame:
        n = len(roster)
        if n == 0:
            return pd.DataFrame(columns=["element", "xp", "xp_sd", *COMPONENTES])

        work = roster.reset_index(drop=True)
        cur_season = str(work["season"].iloc[0]) if "season" in work.columns and not work["season"].isna().all() else (
            str(history["season"].max()) if not history.empty and "season" in history.columns else "2026-27"
        )
        cur_gw = int(pd.to_numeric(work["gw"], errors="coerce").dropna().iloc[0]) if "gw" in work.columns and pd.to_numeric(work["gw"], errors="coerce").notna().any() else 1

        if prepared is None:
            prepared = self.prepare_history(history)
        ts_cache = prepared.setdefault("team_strength_cache", {})
        if cur_season not in ts_cache:
            ts_cache[cur_season] = self._team_strength_causal(history, cur_season)
        fuerza = ts_cache[cur_season]
        rates = self._player_rates_causal(history, work, cur_season, cur_gw)

        p = np.asarray(minutes_proba, dtype=float)
        p1 = np.clip(p[:, 1], 0.0, 1.0)
        p60 = np.clip(p[:, 2], 0.0, 1.0)
        p_play = np.clip(p1 + p60, 0.0, 1.0)
        exp_n90 = (p1 * self.minutos_parcial + p60 * self.minutos_completo) / 90.0

        id_to_name = equipos or {}
        lam_team = np.zeros(n, dtype=float)
        lam_opp = np.zeros(n, dtype=float)
        p_cs_full = np.zeros(n, dtype=float)

        for i, r in enumerate(work.itertuples(index=False)):
            t = str(getattr(r, "team", ""))
            opp_raw = getattr(r, "opponent_team", None)
            if hasattr(r, "opponent_name") and pd.notna(getattr(r, "opponent_name")):
                opp = str(getattr(r, "opponent_name"))
            elif pd.notna(opp_raw):
                try:
                    opp = id_to_name.get(int(opp_raw), str(opp_raw))
                except (TypeError, ValueError):
                    opp = str(opp_raw)
            else:
                opp = ""
            wh_val = getattr(r, "was_home", 0.5)
            is_h = bool(pd.to_numeric(pd.Series([wh_val]), errors="coerce").fillna(0.5).iloc[0] >= 0.5)

            at_t = fuerza["att"].get(t, self.promoted_att if t not in fuerza["prev_teams"] else 1.0)
            df_t = fuerza["def"].get(t, self.promoted_def if t not in fuerza["prev_teams"] else 1.0)
            at_o = fuerza["att"].get(opp, self.promoted_att if opp not in fuerza["prev_teams"] else 1.0)
            df_o = fuerza["def"].get(opp, self.promoted_def if opp not in fuerza["prev_teams"] else 1.0)

            lt = max(0.15, fuerza["mean_g"] * at_t * df_o * (fuerza["home_f"] if is_h else fuerza["away_f"]))
            lo = max(0.15, fuerza["mean_g"] * at_o * df_t * (fuerza["away_f"] if is_h else fuerza["home_f"]))
            cs_mod = float((1.0 + lo / self.cs_alpha) ** (-self.cs_alpha))

            lam_team[i] = lt
            lam_opp[i] = lo
            p_cs_full[i] = float(np.clip(cs_mod, 0.01, 0.85))

        lam_team, lam_opp, p_cs_full = self._apply_market_override(work, lam_team, lam_opp, p_cs_full)

        raw_g = rates["goal_rate90"].to_numpy() * exp_n90
        raw_a = rates["assist_rate90"].to_numpy() * exp_n90
        exp_g = raw_g.copy()
        exp_a = raw_a.copy()

        group_cols = [c for c in ("team", "fixture") if c in work.columns]
        if group_cols:
            for _, idx in work.groupby(group_cols, sort=False).groups.items():
                pos_idx = np.asarray(idx, dtype=int)
                team_lt = float(lam_team[pos_idx[0]])
                sum_g = float(raw_g[pos_idx].sum())
                sum_a = float(raw_a[pos_idx].sum())
                if sum_g > 0.05:
                    target_g = 0.75 * (team_lt * 0.96) + 0.25 * sum_g
                    exp_g[pos_idx] = raw_g[pos_idx] * (target_g / sum_g)
                if sum_a > 0.05:
                    target_a = 0.75 * (team_lt * 0.84) + 0.25 * sum_a
                    exp_a[pos_idx] = raw_a[pos_idx] * (target_a / sum_a)

        pos_series = normaliza_posicion(work["position"]).fillna("MID")
        g_mult = np.array([scoring.goal_points.get(Position.parse(p), 4) for p in pos_series], dtype=float)
        cs_mult = np.array([scoring.clean_sheet_points.get(Position.parse(p), 0) for p in pos_series], dtype=float)
        gc_pen = np.array(
            [float(scoring.conceded_penalty) if Position.parse(p) in (Position.GKP, Position.DEF) else 0.0 for p in pos_series],
            dtype=float,
        )

        pts_app = p1 * float(scoring.appearance_short) + p60 * float(scoring.appearance_long)
        pts_gol = exp_g * g_mult
        pts_asi = exp_a * float(scoring.assist_points)
        pts_cs = p60 * p_cs_full * cs_mult

        if getattr(self, "use_negbin_conceded", False):
            gc_part = esperanza_division_nb(lam_opp * (self.minutos_parcial / 90.0), 2, self.cs_alpha) * gc_pen
            gc_full = esperanza_division_nb(lam_opp * (self.minutos_completo / 90.0), 2, self.cs_alpha) * gc_pen
        else:
            gc_part = esperanza_division(lam_opp * (self.minutos_parcial / 90.0), 2) * gc_pen
            gc_full = esperanza_division(lam_opp * (self.minutos_completo / 90.0), 2) * gc_pen
        pts_enc = p1 * gc_part + p60 * gc_full

        dc_rate = rates["defcon90"].to_numpy()
        if self.use_fixture_defcon:
            dc_ctx = np.clip((lam_opp / np.maximum(lam_team, 0.25)) ** self.defcon_beta, 0.75, 1.35)
            dc_rate = dc_rate * dc_ctx
        dc_part = self.defcon.project(
            dc_rate, np.full(n, self.minutos_parcial / 90.0), pos_series, umbrales, scoring.defcon_points
        )
        dc_full = self.defcon.project(
            dc_rate, np.full(n, self.minutos_completo / 90.0), pos_series, umbrales, scoring.defcon_points
        )
        pts_defcon = p1 * dc_part["puntos_defcon"] + p60 * dc_full["puntos_defcon"]

        bps_base = rates["bps90"].to_numpy() * exp_n90
        bps_g_w = np.where(pos_series == "FWD", 24.0, np.where(pos_series == "MID", 18.0, 12.0))
        bps_cs_w = np.where(pos_series.isin(["GKP", "DEF"]), 12.0, 0.0)
        bps_gc_pen = np.where(pos_series.isin(["GKP", "DEF"]), 4.0 * lam_opp * exp_n90, 0.0)
        bps_score = np.maximum(0.0, 0.45 * bps_base + bps_g_w * exp_g + 9.0 * exp_a + bps_cs_w * (p60 * p_cs_full) - bps_gc_pen)

        pts_bonus = np.zeros(n, dtype=float)
        if self.use_match_bonus and "fixture" in work.columns:
            use_mc = bool(getattr(self, "use_mc_bonus", False))
            mc_w = float(getattr(self, "mc_bonus_weight", 0.50)) if use_mc else 0.0
            mc_sims = int(getattr(self, "mc_bonus_sims", 400))
            pos_arr_str = pos_series.to_numpy(dtype=str)
            team_arr_str = work["team"].astype(str).to_numpy()
            bps90_arr = rates["bps90"].to_numpy(dtype=float)
            for fid, idx in work.groupby("fixture", sort=False).groups.items():
                pos_idx = np.asarray(idx, dtype=int)
                raw_w = np.power(np.maximum(bps_score[pos_idx], 0.0), self.bonus_gamma) * p_play[pos_idx]
                sw = float(raw_w.sum())
                bon_pl = self.bonus_target_per_match * (raw_w / sw) if sw > 1e-6 else np.zeros(len(pos_idx), dtype=float)
                if mc_w > 0.0:
                    try:
                        seed_val = 10000 + abs(int(fid))
                    except (TypeError, ValueError):
                        seed_val = 10000 + (abs(hash(str(fid))) % 100000)
                    bon_mc = simulate_match_bonus_mc(
                        bps90_arr[pos_idx],
                        exp_g[pos_idx],
                        exp_a[pos_idx],
                        p_play[pos_idx],
                        p60[pos_idx],
                        lam_team[pos_idx],
                        lam_opp[pos_idx],
                        pos_arr_str[pos_idx],
                        team_arr_str[pos_idx],
                        cs_alpha=self.cs_alpha,
                        target_per_match=self.bonus_target_per_match,
                        n_sims=mc_sims,
                        seed=seed_val,
                    )
                    pts_bonus[pos_idx] = (1.0 - mc_w) * bon_pl + mc_w * bon_mc
                else:
                    pts_bonus[pos_idx] = bon_pl
        else:
            pts_bonus = 0.012 * bps_score

        pts_tarj = (
            rates["yc90"].to_numpy() * scoring.yellow_card_points
            + rates["rc90"].to_numpy() * scoring.red_card_points
        ) * exp_n90 * self.card_scale

        save_ctx = np.clip((lam_opp / 1.38) ** 0.55, 0.65, 1.45)
        saves_adj = rates["saves90"].to_numpy() * save_ctx
        pts_par = (
            p1 * esperanza_division(saves_adj * (self.minutos_parcial / 90.0), scoring.saves_per_point)
            + p60 * esperanza_division(saves_adj * (self.minutos_completo / 90.0), scoring.saves_per_point)
        )
        pts_otr = (
            rates["ps90"].to_numpy() * scoring.penalty_save_points
            + rates["og90"].to_numpy() * scoring.own_goal_points
        ) * exp_n90

        out = pd.DataFrame({
            "element": work["element"].to_numpy(),
            "pts_aparicion": pts_app,
            "pts_goles": pts_gol,
            "pts_asistencias": pts_asi,
            "pts_cs": pts_cs,
            "pts_encajados": pts_enc,
            "pts_defcon": pts_defcon,
            "pts_bonus": pts_bonus,
            "pts_tarjetas": pts_tarj,
            "pts_paradas": pts_par,
            "pts_otros": pts_otr,
        })
        out["xp"] = out[list(COMPONENTES)].sum(axis=1)

        # Component variance + branch-mixture variance for xp_sd
        var_cond = (
            exp_g * (g_mult ** 2)
            + exp_a * (float(scoring.assist_points) ** 2)
            + p60 * p_cs_full * (1.0 - p_cs_full) * (cs_mult ** 2)
            + p60 * dc_full["p_defcon"] * (1.0 - dc_full["p_defcon"]) * (float(scoring.defcon_points) ** 2)
            + lam_opp * exp_n90 / 4.0
            + np.maximum(pts_bonus, 0.0)
            + rates["yc90"].to_numpy() * exp_n90 * (float(scoring.yellow_card_points) ** 2)
            + rates["rc90"].to_numpy() * exp_n90 * (float(scoring.red_card_points) ** 2)
            + saves_adj * exp_n90 / (float(scoring.saves_per_point) ** 2)
        )
        mu_active = np.where(p_play > 1e-4, out["xp"].to_numpy() / np.maximum(p_play, 1e-4), 0.0)
        var_mix = p_play * (1.0 - p_play) * (mu_active ** 2)
        out["xp_sd"] = np.sqrt(np.clip(var_cond + var_mix, 0.0, None))

        out["p_juega"] = p_play
        out["p_60"] = p60
        out["noventas_esperados"] = exp_n90
        out["p_porteria_cero"] = p_cs_full
        out["p_defcon"] = dc_full["p_defcon"]
        out["lambda_encajados"] = lam_opp
        out["multiplicador_rival"] = lam_team / max(float(fuerza["mean_g"]), 0.5)
        return out
