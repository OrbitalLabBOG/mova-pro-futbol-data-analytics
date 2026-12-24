"""Minutes v2: Ordered LightGBM + Current-Season Role Features + Ordered Platt + Squad Logit Conservation.

Addresses the three structural failure modes diagnosed in 1.1.0:
1. OvR isotonic step-function capping on nailed-on starters -> Ordered binary decomposition
   P(play) and P(60+ | play) calibrated with Platt scaling on a held-out temporal season.
2. Cold-start & promoted-team penalty -> 22 strictly causal current-season, club-tenure,
   promoted-club, and within-team positional price-rank features.
3. Double-counted unavailability (-40 pts/GW) -> Post-availability squad logit conservation
   reallocating injured/suspended teammates' minutes to healthy squad members.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import lightgbm as lgb
import numpy as np
import pandas as pd
from scipy.optimize import brentq
from scipy.special import expit, logit
from sklearn.linear_model import LogisticRegression

from mova_fpl.models.features.minutes_features import (
    FEATURES as BASE_FEATURES,
    ORDEN,
    build as build_base_features,
)
from mova_fpl.models.minutes import MinutesModel

NOMBRE = "minutes"
VERSION_V2 = "2.0.0"

V2_EXTRA_FEATURES = [
    "cs_n_prev", "cs_min_share", "cs_play_rate", "cs_60_rate", "cs_start_rate",
    "cs_starts_last3", "cs_starts_last5", "cs_min_last3", "cs_subapp_last5", "cs_started_last",
    "car_starts_last5", "car_min_last3",
    "team_changed", "gws_at_club", "is_promoted",
    "price_rank_team_pos", "n_pricier_same_pos", "price_share_team_pos", "price_ratio_to_top_pos",
    "subs_allowed", "is_cold_start", "cs_role_weighted",
    # v2.2 causal congestion & exponentially weighted workload features
    "team_rest_days", "short_turnaround", "congested_3g",
    "cs_min_last2", "fatigue_x_short", "fatigue_90_short",
    "ewma_min_045", "ewma_start_045",
]
FEATURES_V2 = list(BASE_FEATURES) + V2_EXTRA_FEATURES


def build_v2_features(df: pd.DataFrame) -> pd.DataFrame:
    """Construct strictly causal Minutes v2 features on top of the 19 base features."""
    d = build_base_features(df)
    d["minutos"] = pd.to_numeric(d["minutes"], errors="coerce").fillna(0.0)
    d["jugo"] = (d["minutos"] > 0).astype(float)
    d["jugo_60"] = (d["minutos"] >= 60).astype(float)
    d["sub_app"] = ((d["minutos"] > 0) & (d["minutos"] < 60)).astype(float)
    if "starts" in d.columns:
        st = pd.to_numeric(d["starts"], errors="coerce")
        d["_start"] = st.fillna((d["minutos"] >= 60).astype(float))
    else:
        d["_start"] = (d["minutos"] >= 60).astype(float)

    gs = d.groupby(["player_key", "season"], sort=False)
    d["cs_n_prev"] = gs.cumcount().astype(float)
    d["cs_min_cum"] = gs["minutos"].transform(lambda s: s.shift(1).fillna(0.0).cumsum())
    d["cs_min_share"] = np.where(d["cs_n_prev"] > 0, d["cs_min_cum"] / (90.0 * d["cs_n_prev"]), np.nan)
    d["cs_play_rate"] = gs["jugo"].transform(lambda s: s.shift(1).expanding().mean())
    d["cs_60_rate"] = gs["jugo_60"].transform(lambda s: s.shift(1).expanding().mean())
    d["cs_start_rate"] = gs["_start"].transform(lambda s: s.shift(1).expanding().mean())

    d["cs_starts_last3"] = gs["_start"].transform(lambda s: s.shift(1).rolling(3, min_periods=1).mean())
    d["cs_starts_last5"] = gs["_start"].transform(lambda s: s.shift(1).rolling(5, min_periods=1).mean())
    d["cs_min_last3"] = gs["minutos"].transform(lambda s: s.shift(1).rolling(3, min_periods=1).mean())
    d["cs_subapp_last5"] = gs["sub_app"].transform(lambda s: s.shift(1).rolling(5, min_periods=1).mean())
    d["cs_started_last"] = gs["_start"].transform(lambda s: s.shift(1))

    gc = d.groupby("player_key", sort=False)
    d["car_starts_last5"] = gc["_start"].transform(lambda s: s.shift(1).rolling(5, min_periods=1).mean())
    d["car_min_last3"] = gc["minutos"].transform(lambda s: s.shift(1).rolling(3, min_periods=1).mean())

    d["_team_str"] = d["team"].astype(str)
    prev_team = gc["_team_str"].shift(1)
    d["team_changed"] = ((prev_team.notna()) & (prev_team != d["_team_str"])).astype(float)
    club_change_grp = (d["_team_str"] != prev_team).groupby(d["player_key"], sort=False).cumsum()
    d["gws_at_club"] = d.groupby(["player_key", club_change_grp], sort=False).cumcount().astype(float)

    seasons_sorted = sorted(d["season"].astype(str).unique())
    season_teams = {s: set(d.loc[d["season"].astype(str) == s, "_team_str"].unique()) for s in seasons_sorted}
    promoted_pairs: set[tuple[str, str]] = set()
    for i in range(1, len(seasons_sorted)):
        s_cur, s_prev = seasons_sorted[i], seasons_sorted[i - 1]
        for team_name in season_teams[s_cur] - season_teams[s_prev]:
            promoted_pairs.add((s_cur, team_name))
    d["is_promoted"] = [
        1.0 if (str(s), t) in promoted_pairs else 0.0
        for s, t in zip(d["season"], d["_team_str"])
    ]

    d["_pos_norm"] = d["position"].astype(str).str.upper().replace({"GK": "GKP"})
    d["_precio"] = pd.to_numeric(d["value"], errors="coerce").fillna(45.0) / 10.0
    grp_tp = d.groupby(["season", "gw", "_team_str", "_pos_norm"], sort=False)["_precio"]
    d["price_rank_team_pos"] = grp_tp.rank(ascending=False, method="min")
    d["n_pricier_same_pos"] = d["price_rank_team_pos"] - 1.0
    tp_sum = grp_tp.transform("sum").replace(0.0, np.nan)
    d["price_share_team_pos"] = d["_precio"] / tp_sum
    tp_max = grp_tp.transform("max").replace(0.0, np.nan)
    d["price_ratio_to_top_pos"] = d["_precio"] / tp_max

    d["subs_allowed"] = np.where(d["season"].astype(str) >= "2022-23", 5.0, 3.0)
    d["is_cold_start"] = (d["n_prev"] == 0).astype(float)
    d["cs_role_weighted"] = np.where(
        d["cs_n_prev"] > 0,
        (d["cs_n_prev"] * d["cs_60_rate"].fillna(0.0) + 2.0 * d["tasa_60"].fillna(0.25))
        / (d["cs_n_prev"] + 2.0),
        d["tasa_60"].fillna(0.25),
    )

    # Strictly causal congestion (pre-deadline kickoff timestamps) & workload EWMA
    if "kickoff_time" in d.columns and d["kickoff_time"].notna().any():
        ko_series = pd.to_datetime(d["kickoff_time"], errors="coerce", utc=True)
        tf_cols = ["season", "_team_str", "gw", "fixture"]
        tf = d[tf_cols].assign(_ko=ko_series).drop_duplicates(tf_cols).sort_values(
            ["season", "_team_str", "_ko", "gw", "fixture"]
        )
        tf["team_rest_days"] = (
            tf.groupby(["season", "_team_str"], sort=False)["_ko"].diff().dt.total_seconds() / 86400.0
        ).clip(1.0, 21.0).fillna(7.0)
        tf["short_turnaround"] = (tf["team_rest_days"] <= 4.0).astype(float)
        tf["congested_3g"] = (
            tf.groupby(["season", "_team_str"], sort=False)["team_rest_days"]
            .transform(lambda s: s.rolling(2, min_periods=1).sum() <= 9.0)
            .astype(float)
        )
        d = d.merge(
            tf[tf_cols + ["team_rest_days", "short_turnaround", "congested_3g"]],
            on=tf_cols,
            how="left",
        )
        d["team_rest_days"] = d["team_rest_days"].fillna(7.0)
        d["short_turnaround"] = d["short_turnaround"].fillna(0.0)
        d["congested_3g"] = d["congested_3g"].fillna(0.0)
    else:
        d["team_rest_days"] = 7.0
        d["short_turnaround"] = 0.0
        d["congested_3g"] = 0.0

    gs2 = d.groupby(["player_key", "season"], sort=False)
    d["cs_min_last2"] = gs2["minutos"].transform(lambda s: s.shift(1).rolling(2, min_periods=1).sum()).fillna(0.0)
    d["fatigue_x_short"] = d["cs_min_last2"] * d["short_turnaround"]
    cs_90_last1 = (gs2["minutos"].transform(lambda s: s.shift(1)).fillna(0.0) >= 85.0).astype(float)
    d["fatigue_90_short"] = cs_90_last1 * d["short_turnaround"]
    d["ewma_min_045"] = gs2["minutos"].transform(
        lambda s: s.shift(1).ewm(alpha=0.45, adjust=False).mean()
    ).fillna(0.0)
    d["ewma_start_045"] = gs2["_start"].transform(
        lambda s: s.shift(1).ewm(alpha=0.45, adjust=False).mean()
    ).fillna(0.0)
    return d


def _conserve_pool(
    p_play: np.ndarray,
    p_60_given: np.ndarray,
    pos: np.ndarray,
    *,
    target_play: float,
    target_60: float,
    eta: float,
    min_free: int = 1,
    free_lo: float = 1e-4,
) -> tuple[np.ndarray, np.ndarray]:
    pp = p_play[pos].copy()
    free = (pp > free_lo) & (pp < 0.995)
    if free.sum() >= min_free:
        logits_f = logit(pp[free])
        fixed_sum = float(pp[~free].sum())
        rem_target = float(np.clip(target_play - fixed_sum, 0.05, float(free.sum()) - 0.01))
        try:
            delta = brentq(lambda d: float(expit(logits_f + d).sum()) - rem_target, -10.0, 10.0)
        except ValueError:
            delta = 0.0
        pp[free] = expit(logits_f + eta * delta)

    p60 = np.clip(pp * p_60_given[pos], 1e-5, 1.0 - 1e-5)
    free60 = (p60 > free_lo) & (p60 < 0.995)
    if free60.sum() >= min_free:
        l60 = logit(p60[free60])
        rem60 = float(np.clip(target_60 - float(p60[~free60].sum()), 0.05, float(free60.sum()) - 0.01))
        try:
            d60 = brentq(lambda d: float(expit(l60 + d).sum()) - rem60, -10.0, 10.0)
        except ValueError:
            d60 = 0.0
        p60_new = p60.copy()
        p60_new[free60] = np.minimum(pp[free60], expit(l60 + eta * d60))
    else:
        p60_new = p60
    return pp, p60_new


def apply_squad_conservation(
    df: pd.DataFrame,
    proba: np.ndarray,
    *,
    target_play: float = 15.2,
    target_60: float = 10.2,
    eta: float = 1.0,
    target_play_gk: float = 1.01,
    target_60_gk: float = 0.99,
) -> np.ndarray:
    """Shift non-pinned player logits per team-fixture so expected squad totals stay coherent.

    When `position` is present, conserves GKs (1.01 / 0.99) and Outfielders
    (target_play - 1.01 / target_60 - 0.99) independently so injured/flagged GKs
    reallocate probability mass to backup GKs instead of leaking saves/appearances.
    """
    out = np.asarray(proba, dtype=float).copy()
    if len(out) == 0 or eta <= 0.0:
        return out

    zero_mask = (out[:, 1] + out[:, 2]) <= 1e-9
    p_play = np.clip(out[:, 1] + out[:, 2], 1e-5, 1.0 - 1e-5)
    p_60_given = np.clip(np.where(p_play > 1e-4, out[:, 2] / p_play, 0.5), 1e-5, 1.0 - 1e-5)

    group_cols = [c for c in ("season", "gw", "team", "fixture") if c in df.columns]
    if "team" not in group_cols:
        return out

    work = df.reset_index(drop=True)
    has_pos = "position" in work.columns
    pos_norm = (
        work["position"].astype(str).str.upper().replace({"GK": "GKP"}).to_numpy()
        if has_pos else None
    )
    for _, idx in work.groupby(group_cols, sort=False).groups.items():
        pos = np.asarray(idx, dtype=int)
        if len(pos) < 11:
            continue
        if has_pos and pos_norm is not None:
            gk_mask = pos_norm[pos] == "GKP"
            gk_pos = pos[gk_mask]
            out_pos = pos[~gk_mask]
            if len(gk_pos) >= 1 and len(out_pos) >= 10:
                pp_gk, p60_gk = _conserve_pool(
                    p_play, p_60_given, gk_pos,
                    target_play=target_play_gk, target_60=target_60_gk,
                    eta=eta, min_free=1, free_lo=1e-4,
                )
                out[gk_pos, 2] = p60_gk
                out[gk_pos, 1] = np.clip(pp_gk - p60_gk, 0.0, 1.0)
                out[gk_pos, 0] = np.clip(1.0 - pp_gk, 0.0, 1.0)

                pp_out, p60_out = _conserve_pool(
                    p_play, p_60_given, out_pos,
                    target_play=max(10.0, target_play - target_play_gk),
                    target_60=max(7.0, target_60 - target_60_gk),
                    eta=eta, min_free=5, free_lo=0.01,
                )
                out[out_pos, 2] = p60_out
                out[out_pos, 1] = np.clip(pp_out - p60_out, 0.0, 1.0)
                out[out_pos, 0] = np.clip(1.0 - pp_out, 0.0, 1.0)
                continue

        pp_new, p60_new = _conserve_pool(
            p_play, p_60_given, pos,
            target_play=target_play, target_60=target_60,
            eta=eta, min_free=5, free_lo=0.01,
        )
        out[pos, 2] = p60_new
        out[pos, 1] = np.clip(pp_new - p60_new, 0.0, 1.0)
        out[pos, 0] = np.clip(1.0 - pp_new, 0.0, 1.0)

    if zero_mask.any():
        out[zero_mask] = [1.0, 0.0, 0.0]
    s = out.sum(axis=1, keepdims=True)
    return out / np.where(s == 0, 1.0, s)


def _season_weights(seasons: pd.Series, gamma: float) -> np.ndarray:
    uniq = sorted(seasons.astype(str).unique())
    idx = {s: i for i, s in enumerate(uniq)}
    s_max = max(len(uniq) - 1, 0)
    return np.array([gamma ** (s_max - idx[str(s)]) for s in seasons], dtype=float)


@dataclass
class MinutesModelV2(MinutesModel):
    """Ordered LightGBM minutes model with Platt calibration and squad logit conservation."""

    name: str = NOMBRE
    version: str = VERSION_V2
    n_estimators: int = 350
    learning_rate: float = 0.04
    num_leaves: int = 31
    min_child_samples: int = 80
    reg_lambda: float = 1.0
    season_decay: float = 0.85
    conservation_eta: float = 0.90
    target_play: float = 15.2
    target_60: float = 10.2
    random_state: int = 42
    calibrar: bool = True
    _m_play: object = field(default=None, repr=False)
    _m_60: object = field(default=None, repr=False)
    _c_play: object = field(default=None, repr=False)
    _c_60: object = field(default=None, repr=False)
    _usable_features: list[str] = field(default_factory=list, repr=False)
    metadata: dict = field(default_factory=dict)

    def _make_classifier(self) -> lgb.LGBMClassifier:
        return lgb.LGBMClassifier(
            n_estimators=self.n_estimators,
            learning_rate=self.learning_rate,
            num_leaves=self.num_leaves,
            min_child_samples=self.min_child_samples,
            subsample=0.8,
            colsample_bytree=0.8,
            reg_lambda=self.reg_lambda,
            random_state=self.random_state,
            n_jobs=1,
            verbose=-1,
        )

    def fit(self, df: pd.DataFrame, calib_season: str | None = None) -> "MinutesModelV2":
        d = build_v2_features(df)

        # Estimate empirical 5-sub squad totals strictly on training data (>= 2022-23 if present)
        d5 = d[d["season"].astype(str) >= "2022-23"]
        if d5.empty:
            d5 = d
        if {"season", "gw", "team", "fixture"}.issubset(d5.columns):
            tf_agg = d5.groupby(["season", "gw", "team", "fixture"]).agg(
                n_play=("jugo", "sum"), n_60=("jugo_60", "sum")
            )
            if not tf_agg.empty:
                self.target_play = float(np.clip(tf_agg["n_play"].mean(), 11.0, 17.0))
                self.target_60 = float(np.clip(tf_agg["n_60"].mean(), 8.0, 11.0))

        use_calib = bool(
            self.calibrar
            and calib_season
            and (d["season"].astype(str) == str(calib_season)).any()
            and (d["season"].astype(str) < str(calib_season)).any()
        )
        if use_calib:
            train_df = d[d["season"].astype(str) < str(calib_season)]
            calib_df = d[d["season"].astype(str) == str(calib_season)]
        else:
            train_df = d
            calib_df = None

        usable = [c for c in FEATURES_V2 if train_df[c].notna().any()]
        self._usable_features = usable
        w_tr = _season_weights(train_df["season"], self.season_decay)
        X_tr = train_df[usable].astype(float)
        y_play_tr = (train_df["y"].to_numpy() >= 1).astype(int)

        mask_play_tr = y_play_tr == 1
        X_tr_60 = X_tr.loc[mask_play_tr]
        y_60_tr = (train_df.loc[mask_play_tr, "y"].to_numpy() == 2).astype(int)
        w_tr_60 = w_tr[mask_play_tr]

        self._m_play = self._make_classifier().fit(X_tr, y_play_tr, sample_weight=w_tr)
        self._m_60 = self._make_classifier().fit(X_tr_60, y_60_tr, sample_weight=w_tr_60)

        if calib_df is not None:
            X_cal = calib_df[usable].astype(float)
            y_play_cal = (calib_df["y"].to_numpy() >= 1).astype(int)
            s_play_cal = np.clip(self._m_play.predict_proba(X_cal)[:, 1], 1e-6, 1.0 - 1e-6)
            self._c_play = LogisticRegression(C=10.0).fit(
                logit(s_play_cal).reshape(-1, 1), y_play_cal
            )

            mask_cal = y_play_cal == 1
            y_60_cal = (calib_df.loc[mask_cal, "y"].to_numpy() == 2).astype(int)
            if mask_cal.sum() >= 20 and len(np.unique(y_60_cal)) == 2:
                s_60_cal = np.clip(
                    self._m_60.predict_proba(X_cal.loc[mask_cal])[:, 1], 1e-6, 1.0 - 1e-6
                )
                self._c_60 = LogisticRegression(C=10.0).fit(
                    logit(s_60_cal).reshape(-1, 1), y_60_cal
                )
            else:
                self._c_60 = None
        else:
            self._c_play = None
            self._c_60 = None

        self._modelo = self._m_play  # satisfies base class fitted checks
        self.metadata = {
            "architecture": "v2_ordered_lgbm_platt",
            "filas_ajuste": int(len(train_df)),
            "filas_calibracion": int(len(calib_df)) if calib_df is not None else 0,
            "calib_season": calib_season if use_calib else None,
            "features": list(usable),
            "temporadas": sorted(d["season"].astype(str).unique()),
            "target_play": round(self.target_play, 3),
            "target_60": round(self.target_60, 3),
            "conservation_eta": float(self.conservation_eta),
        }
        return self

    def _predict_raw(self, built: pd.DataFrame) -> np.ndarray:
        if self._m_play is None or self._m_60 is None:
            raise RuntimeError("el modelo no ha sido entrenado")
        X = built[self._usable_features].astype(float)
        s_play = np.clip(self._m_play.predict_proba(X)[:, 1], 1e-6, 1.0 - 1e-6)
        s_60 = np.clip(self._m_60.predict_proba(X)[:, 1], 1e-6, 1.0 - 1e-6)
        if self._c_play is not None:
            p_play = self._c_play.predict_proba(logit(s_play).reshape(-1, 1))[:, 1]
        else:
            p_play = s_play
        if self._c_60 is not None:
            p_60_given = self._c_60.predict_proba(logit(s_60).reshape(-1, 1))[:, 1]
        else:
            p_60_given = s_60
        p_play = np.clip(p_play, 0.0, 1.0)
        p_60_given = np.clip(p_60_given, 0.0, 1.0)
        p60 = p_play * p_60_given
        p1 = p_play * (1.0 - p_60_given)
        p0 = 1.0 - p_play
        return np.column_stack([p0, p1, p60])

    def predict_proba_built(self, d: pd.DataFrame) -> np.ndarray:
        return self._predict_raw(d)

    def predict_proba(self, df: pd.DataFrame) -> np.ndarray:
        built = build_v2_features(df)
        raw = self._predict_raw(built)
        return apply_squad_conservation(
            built, raw,
            target_play=self.target_play,
            target_60=self.target_60,
            eta=self.conservation_eta,
        )

    def predict_proba_history(self, history: pd.DataFrame, roster: pd.DataFrame) -> np.ndarray:
        """Strictly causal deadline prediction from closed history + target roster."""
        if roster.empty:
            return np.zeros((0, 3), dtype=float)
        target = roster.copy().reset_index(drop=True)
        target["player_key"] = target["player_key"].fillna("desconocido")
        target["minutes"] = np.nan
        if "starts" in target.columns:
            target["starts"] = np.nan
        target["_target_row_id"] = np.arange(len(target))

        # Deduplicate target player_keys if DGW rows exist so a target row never acts as its own past
        unique_targets = target.drop_duplicates("player_key", keep="first").copy()
        past = history.copy()
        past["_target_row_id"] = -1
        combined = pd.concat([past, unique_targets], ignore_index=True)
        built = build_v2_features(combined)
        tgt_built = built[built["_target_row_id"] >= 0].copy()
        tgt_built = tgt_built.set_index("player_key")

        # Reindex to every row of original roster (preserves exact order and DGW duplicates)
        aligned = tgt_built.reindex(target["player_key"].to_numpy()).reset_index(drop=True)
        # Restore target row's own team/fixture/gw/season/value/position for accurate price rank & conservation
        for col in ("season", "gw", "fixture", "team", "position", "value", "was_home"):
            if col in target.columns:
                aligned[col] = target[col].to_numpy()
        return self._predict_raw(aligned)

    def reconcile_squad_availability(self, roster: pd.DataFrame, proba: np.ndarray) -> np.ndarray:
        """Reallocate minutes after availability flags (injured/suspended) are applied."""
        return apply_squad_conservation(
            roster, proba,
            target_play=self.target_play,
            target_60=self.target_60,
            eta=1.0,
        )
