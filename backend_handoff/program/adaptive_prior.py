"""Causal hierarchical position priors and forward-error reliability estimates.

The position bank contains historical OOF class coordinates, not newly inferred
labels for every past quote. At most one visible latest observation is replaced
with its coordinate under the current frozen reference. Capacity is a declared
similarity proxy; no fuel classification is inferred from names.
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


POLICY = "confidence_adaptive_hierarchical_v1"
STRATEGIES = ("low", "medium", "high")
DEFAULTS = {"half_life_days": 30., "own_kappa": 16., "group_kappa": 3., "risk_kappa": 32.}

# V2 keeps the legacy recent-compatible position prior intact. Hierarchical
# pooling estimates its *forward prediction risk*, rather than diluting the
# latest quote with a long-run position average. V1 remains reproducible.
RECENT_POLICY = "state_preserving_adaptive_v2"
RECENT_MODES = ("recent_correlated_mse", "recent_mae_grid")


def _settings(settings: dict | None) -> dict:
    source = settings or {}
    result = {key: float(source.get("adaptive_" + key, source.get(key, value)))
              for key, value in DEFAULTS.items()}
    if any(not np.isfinite(v) or v <= 0 for v in result.values()):
        raise ValueError("Adaptive prior parameters must be finite and positive")
    return result


def capacity_groups(capacities: Any) -> np.ndarray:
    """Fixed capacity proxy: <=150, (150,450], (450,800], >800 MW."""
    values = np.asarray(capacities, float)
    if not np.isfinite(values).all() or np.any(values <= 0):
        raise ValueError("Capacity groups require positive prefix-fitted capacities")
    return np.searchsorted(np.array([150., 450., 800.]), values, side="left").astype(int)


def _days(values: Any) -> np.ndarray:
    parsed = pd.to_datetime(values)
    if pd.isna(parsed).any():
        raise ValueError("Dates must be present")
    return np.asarray(parsed, dtype="datetime64[D]").astype(np.int64)


def _domains(reference: dict, price_bounds: Any) -> tuple:
    low, high = np.asarray(reference["lower_threshold"], float), np.asarray(reference["upper_threshold"], float)
    floor, ceiling = map(float, price_bounds)
    if not np.isfinite([floor, ceiling]).all() or ceiling < floor:
        raise ValueError("Invalid fitted price bounds")
    if low.shape != high.shape or not np.isfinite(low).all() or not np.isfinite(high).all():
        raise ValueError("Invalid conditional thresholds")
    if np.any(low < floor - 1e-8) or np.any(high > ceiling + 1e-8) or np.any(low > high + 1e-8):
        raise ValueError("Conditional thresholds exceed fitted price domains")
    return np.column_stack((np.full(len(low), floor), low, high)), np.column_stack((low, high, np.full(len(low), ceiling)))


def fit_static_position_prior(labels: dict, curves: Any, qwidths: Any,
                              unit_indices: Any, n_units: int, price_bounds: Any,
                              statistic: str = "mean") -> dict:
    """Fit the existing unit/class fallback, optionally using a price-MAE median.

    ``curves`` accepts either row-wise curves or their one-dimensional means.
    The labels and thresholds must already be causal OOF values for the supplied
    prefix; callers own prefix selection. Warmup and zero-width class domains
    supply no position evidence. ``mean`` reproduces the original unweighted
    fallback. ``weighted_median`` minimizes absolute price errors with weights
    offered MW width times the row's class-domain price width. At an exactly
    half-weight tie, the lower weighted median is selected deterministically.
    """
    if statistic not in {"mean", "weighted_median"}:
        raise ValueError("Unknown static position prior statistic")
    values = np.asarray(curves, float)
    if values.ndim not in (1, 2) or (values.ndim == 2 and not values.shape[1]):
        raise ValueError("Static position priors require scores or row-wise curves")
    scores = values if values.ndim == 1 else values.mean(1)
    widths, ui = np.asarray(qwidths, float), np.asarray(unit_indices, int)
    classes = np.asarray(labels.get("labels", labels.get("strategy_index")), int)
    if (int(n_units) != n_units or n_units < 1 or widths.shape != scores.shape
            or ui.shape != scores.shape or classes.shape != scores.shape
            or not np.isfinite(values).all() or not np.isfinite(widths).all()
            or np.any(widths <= 0) or np.any(ui < 0) or np.any(ui >= n_units)
            or not np.isin(classes, [-1, 0, 1, 2]).all()):
        raise ValueError("Invalid static position prior inputs")
    n_units = int(n_units)
    valid = classes >= 0
    reference = {key: np.asarray(labels[key], float) for key in ("lower_threshold", "upper_threshold")}
    if any(value.shape != scores.shape for value in reference.values()):
        raise ValueError("OOF thresholds and static position targets must align")
    lower, upper = _domains({key: value[valid] for key, value in reference.items()}, price_bounds)
    selected = classes[valid]
    lo, hi = lower[np.arange(valid.sum()), selected], upper[np.arange(valid.sum()), selected]
    domain_width = hi - lo
    if np.any(scores[valid] < lo - 1e-7) or np.any(scores[valid] > hi + 1e-7):
        raise ValueError("OOF strategy labels disagree with static prior price domains")
    identified = domain_width > 1e-8
    positions = np.divide(scores[valid] - lo, domain_width,
                          out=np.full(valid.sum(), .5), where=identified)
    if np.any(positions < -1e-7) or np.any(positions > 1. + 1e-7):
        raise ValueError("OOF strategy labels disagree with static prior position domains")
    positions = np.clip(positions, 0., 1.)  # Same roundoff tolerance as training.
    evidence = np.flatnonzero(valid)[identified]
    positions = positions[identified]
    weights = widths[evidence] * domain_width[identified]
    if not np.isfinite(weights).all() or np.any(weights <= 0):
        raise ValueError("Static prior price-MAE weights must be finite and positive")

    def summarize(mask: np.ndarray) -> float:
        if statistic == "mean":
            return float(positions[mask].mean())
        order = np.argsort(positions[mask], kind="stable")
        ordered_positions, ordered_weights = positions[mask][order], weights[mask][order]
        cumulative = np.cumsum(ordered_weights / ordered_weights.max())
        return float(ordered_positions[np.searchsorted(cumulative, cumulative[-1] * .5, side="left")])

    unit_prior, pooled = np.empty((n_units, 3)), np.full(3, .5)
    counts, identified_counts = np.zeros((n_units, 3), int), np.zeros((n_units, 3), int)
    np.add.at(counts, (ui[valid], classes[valid]), 1)
    np.add.at(identified_counts, (ui[evidence], classes[evidence]), 1)
    for strategy in range(3):
        category = classes[evidence] == strategy
        if category.any():
            pooled[strategy] = summarize(category)
        for unit in range(n_units):
            own = category & (ui[evidence] == unit)
            unit_prior[unit, strategy] = summarize(own) if own.any() else pooled[strategy]
    return {"unit_position_prior": unit_prior, "pooled_position_prior": pooled,
            "unit_class_counts": counts, "unit_identified_position_counts": identified_counts,
            "n_degenerate_training_domains": int((~identified).sum()),
            "n_warmup": int((~valid).sum()), "statistic": statistic,
            "price_bounds": tuple(map(float, price_bounds))}


def replace_incompatible_position_prior(rows: pd.DataFrame, prior: dict) -> pd.DataFrame:
    """Copy raw calibration rows and replace only incompatible prior positions.

    ``prior`` must have been fitted on the corresponding strict prefix. This
    helper does not load folds or choose samples. Compatible latest positions
    remain byte-for-byte unchanged; negative unit indices use the class pool.
    Only ``prior_position`` is updated. Any cached derived errors/diagnostics
    must be discarded or recomputed by the caller before scoring.
    """
    required = {"unit_index", "strategy", "compatible", "prior_position"}
    if not required.issubset(rows):
        raise ValueError(f"Static prior replacement is missing {sorted(required-set(rows))}")
    unit_prior, pooled = np.asarray(prior["unit_position_prior"], float), np.asarray(prior["pooled_position_prior"], float)
    if (unit_prior.ndim != 2 or unit_prior.shape[1] != 3 or pooled.shape != (3,)
            or not np.isfinite(unit_prior).all() or not np.isfinite(pooled).all()
            or np.any((unit_prior < 0) | (unit_prior > 1)) or np.any((pooled < 0) | (pooled > 1))):
        raise ValueError("Static position prior must contain bounded unit/class positions")
    result = rows.copy()
    strategy = result.strategy.map({name: i for i, name in enumerate(STRATEGIES)}).fillna(result.strategy).astype(int).to_numpy()
    ui = result.unit_index.to_numpy(int)
    if (not np.isin(strategy, [0, 1, 2]).all() or np.any(ui >= len(unit_prior))
            or not result.compatible.isin([True, False, 0, 1]).all()):
        raise ValueError("Invalid unit, strategy or compatibility in static prior replacement")
    replace = ~result.compatible.to_numpy(bool)
    positions = result.prior_position.to_numpy(float).copy()
    own = replace & (ui >= 0)
    positions[own] = unit_prior[ui[own], strategy[own]]
    missing = replace & (ui < 0)
    positions[missing] = pooled[strategy[missing]]
    result["prior_position"] = positions
    return result


def _decayed(values: np.ndarray, days: np.ndarray, query_day: int, half_life: float) -> dict:
    """Keep Kish ESS distinct from freshness-adjusted information."""
    values = np.asarray(values, float)
    if not len(values):
        return {"mean": None, "kish_ess": 0., "freshness": 0., "information": 0., "weight_mass": 0., "count": 0}
    age = query_day - np.asarray(days, np.int64)
    if np.any(age < 1) or not np.isfinite(values).all():
        raise ValueError("Prior observations must strictly precede the query")
    # Subtract the smallest age before exponentiation. Kish and the mean stay
    # numerically identifiable even when all records are extremely old.
    relative = np.exp2(-(age - age.min()) / half_life)
    mass = float(relative.sum())
    kish = mass * mass / float(np.square(relative).sum())
    freshness = float(np.exp2(-float(age.min()) / half_life))
    mean = np.tensordot(relative / mass, values, axes=(0, 0))
    return {"mean": mean, "kish_ess": kish, "freshness": freshness,
            "information": kish * freshness, "weight_mass": mass * freshness, "count": len(values)}


def fit_position_bank(bids: pd.DataFrame, curves: np.ndarray, labels: dict,
                      price_bounds: Any, unit_indices: np.ndarray,
                      capacity_by_unit: np.ndarray, settings: dict | None = None) -> dict:
    """Fit a bank from one training prefix; warmup/zero-width u are excluded."""
    config = _settings(settings)
    bids = bids.reset_index(drop=True)
    values, ui = np.asarray(curves, float), np.asarray(unit_indices, int)
    groups = capacity_groups(capacity_by_unit)
    if values.ndim != 2 or len(values) != len(bids) or len(ui) != len(bids):
        raise ValueError("Position bank inputs do not align")
    if not np.isfinite(values).all() or np.any(ui < 0) or np.any(ui >= len(groups)):
        raise ValueError("Invalid training curves or unit indices")
    if bids.duplicated(["date", "unit_id"]).any():
        raise ValueError("Position bank requires one quote per unit/date")
    classes = np.asarray(labels.get("labels", labels.get("strategy_index")), int)
    if classes.shape != (len(bids),) or not np.isin(classes, [-1, 0, 1, 2]).all():
        raise ValueError("Invalid OOF strategy labels")
    days = _days(bids.date)
    valid = classes >= 0
    lower, upper = _domains({key: np.asarray(labels[key])[valid]
                             for key in ("lower_threshold", "upper_threshold")}, price_bounds)
    selected = classes[valid]
    lo, hi = lower[np.arange(valid.sum()), selected], upper[np.arange(valid.sum()), selected]
    score = values[valid].mean(1)
    if np.any(score < lo - 1e-8) or np.any(score > hi + 1e-8):
        raise ValueError("Actual mean lies outside its OOF class domain")
    identified = hi - lo > 1e-8
    position = np.full(len(score), .5)
    position[identified] = (score[identified] - lo[identified]) / (hi[identified] - lo[identified])
    positions = np.clip(position, 0., 1.)
    retained = np.flatnonzero(valid)[identified]
    records = bids.loc[retained, ["date", "unit_id"]].copy().reset_index(drop=True)
    records["unit_id"] = records.unit_id.astype(str)
    records["unit_index"], records["group"] = ui[retained], groups[ui[retained]]
    records["strategy"], records["position"], records["day"] = classes[retained], positions[identified], days[retained]
    if "reference_training_end" in labels:
        ends = np.asarray(labels["reference_training_end"])[retained]
        if np.any(_days(ends) >= days[retained]):
            raise ValueError("Position labels must use a strictly earlier reference")
        records["reference_training_end"] = ends
    identities = bids[["unit_id"]].assign(unit_index=ui).drop_duplicates()
    if identities.unit_id.duplicated().any() or identities.unit_index.duplicated().any():
        raise ValueError("Unit identities and indices are not one-to-one")
    counts = np.zeros((len(groups), 3), int)
    np.add.at(counts, (ui[valid], classes[valid]), 1)
    return {"policy": POLICY, "settings": config, "records": records,
            "price_bounds": tuple(map(float, price_bounds)), "capacity_by_unit": np.asarray(capacity_by_unit, float).copy(),
            "capacity_groups": groups, "unit_lookup": dict(zip(identities.unit_id.astype(str), identities.unit_index)),
            "unit_class_counts": counts, "fit_end": str(bids.date.max()),
            "n_warmup": int((~valid).sum()), "n_degenerate": int((~identified).sum()),
            "group_definition": "prefix median reported capacity: <=150 / <=450 / <=800 / >800 MW"}


def _unit_index(bank: dict, row: pd.Series) -> int:
    known = bank["unit_lookup"].get(str(row.unit_id))
    supplied = row.get("unit_index", None)
    if supplied is not None and pd.notna(supplied):
        supplied = int(supplied)
        if known is not None and supplied != known:
            raise ValueError("Target unit index contradicts fitted identity")
        return supplied if 0 <= supplied < len(bank["capacity_groups"]) else -1
    return int(known) if known is not None else -1


def _horizon(value: Any) -> int | None:
    if value is None or pd.isna(value) or str(value).lower() in {"none", "no_history"}:
        return None
    result = int(value)
    if result < 1 or result != float(value):
        raise ValueError("History horizon must be a positive integer or None")
    return result


def hierarchical_positions(bank: dict, targets_df: pd.DataFrame, reference: dict,
                           state: dict, force_no_history: bool = False) -> dict:
    """Mix own decayed evidence and equal-unit peers, replacing at most latest."""
    targets = targets_df.reset_index(drop=True)
    diagnostics = state["diagnostics"].reset_index(drop=True)
    if len(targets) != len(diagnostics):
        raise ValueError("Target/state length mismatch")
    query_days = _days(targets["date"] if "date" in targets else targets["target_date"])
    lo, hi = _domains(reference, bank["price_bounds"])
    if len(lo) != len(targets):
        raise ValueError("Target/reference length mismatch")
    n = len(targets)
    fields = ("prior", "own_mean", "group_mean", "global_mean", "own_count", "own_kish_ess", "own_freshness",
              "own_information", "own_weight_mass", "own_weight", "group_units", "group_weight", "support_counts")
    result = {key: np.zeros((n, 3), float) for key in fields}
    result.update(latest_compatible=np.zeros((n, 3), bool), latest_position=np.full((n, 3), np.nan),
                  latest_replaced_bank_rows=np.zeros(n, int), capacity_group=np.full(n, -1, int))
    config, bank_rows = bank["settings"], bank["records"]
    diag_rows = []
    cache = {}
    for i, target in targets.iterrows():
        query_day, uid = int(query_days[i]), str(target.unit_id)
        ui = _unit_index(bank, target)
        group = int(bank["capacity_groups"][ui]) if ui >= 0 else -1
        result["capacity_group"][i] = group
        horizon = None if force_no_history else _horizon(diagnostics.iloc[i].get("history_horizon_days", 1))
        cutoff = query_day - (horizon or 1)
        # Even the frozen bank is filtered per query. This also makes internal
        # forward replay safe when the caller supplies an earlier query date.
        cache_key = (query_day, cutoff)
        if cache_key not in cache:
            visible = bank_rows.loc[bank_rows.day <= cutoff]
            by_unit = {str(unit): part for unit, part in visible.groupby("unit_id", sort=False)}
            statistics = {strategy: {} for strategy in range(3)}
            for (strategy, unit), part in visible.groupby(["strategy", "unit_id"], sort=False):
                stats = _decayed(part.position.to_numpy(), part.day.to_numpy(), query_day, config["half_life_days"])
                statistics[int(strategy)][str(unit)] = {**stats, "group": int(part.group.iloc[0])}
            cache[cache_key] = (by_unit, statistics)
        by_unit, statistics = cache[cache_key]
        own_records = by_unit.get(uid, bank_rows.iloc[:0])
        replaced_latest = False
        cold = bool(diagnostics.iloc[i].get("cold_start", False))
        latest_age = np.nan
        if horizon is not None and not cold:
            date = diagnostics.iloc[i].get("last_quote_date", "")
            if date:
                latest_day = int(_days([date])[0])
                if latest_day > cutoff:
                    raise ValueError("Latest quote exceeds target-minus-horizon cutoff")
                latest_age = query_day - latest_day
                # Remove this single record before deciding its current class.
                # An incompatible latest is not retained under its old label.
                duplicate = own_records.day.eq(latest_day)
                result["latest_replaced_bank_rows"][i] = int(duplicate.sum())
                own_records = own_records.loc[~duplicate].copy()
                replaced_latest = True
                score = float(np.asarray(state["latest_curves"])[i].mean())
                if not np.isfinite(score):
                    raise ValueError("Available latest curve must be finite")
                strategy = 0 if score < lo[i, 1] - 1e-8 else (2 if score > hi[i, 1] + 1e-8 else 1)
                width = hi[i, strategy] - lo[i, strategy]
                tolerance = 16. * np.finfo(float).eps * max(1., abs(bank["price_bounds"][0]), abs(bank["price_bounds"][1]))
                if width > 1e-8 and lo[i, strategy] - tolerance <= score <= hi[i, strategy] + tolerance:
                    position = float(np.clip((score-lo[i, strategy])/width, 0., 1.))
                    result["latest_compatible"][i, strategy] = True
                    result["latest_position"][i, strategy] = position
                    latest = pd.DataFrame([{"date": str(date), "unit_id": uid, "unit_index": ui,
                                            "group": group, "strategy": strategy, "position": position, "day": latest_day}])
                    own_records = pd.concat([own_records, latest], ignore_index=True)
        row_diag = {"unit_id": uid, "target_date": str(target.get("date", target.get("target_date"))),
                    "capacity_group": group, "history_horizon_days": horizon, "latest_age_days": latest_age,
                    "latest_replaced_bank_rows": result["latest_replaced_bank_rows"][i]}
        for strategy, name in enumerate(STRATEGIES):
            unit_stats = statistics[strategy]
            if replaced_latest:
                part = own_records.loc[own_records.strategy.eq(strategy)]
                own = _decayed(part.position.to_numpy(), part.day.to_numpy(), query_day, config["half_life_days"])
            else:
                own = unit_stats.get(uid, _decayed(np.empty(0), np.empty(0), query_day, config["half_life_days"]))
            peers = [s for unit, s in unit_stats.items() if unit != uid]
            global_mean = float(np.mean([s["mean"] for s in peers])) if peers else .5
            similar = [s for unit, s in unit_stats.items() if unit != uid and group >= 0 and s["group"] == group]
            group_weight = len(similar) / (len(similar) + config["group_kappa"])
            group_mean = group_weight * float(np.mean([s["mean"] for s in similar])) + (1.-group_weight)*global_mean if similar else global_mean
            own_weight = own["information"] / (own["information"] + config["own_kappa"])
            own_mean = float(own["mean"]) if own["mean"] is not None else group_mean
            prior = own_weight*own_mean + (1.-own_weight)*group_mean
            values = {"prior": prior, "own_mean": own_mean, "group_mean": group_mean, "global_mean": global_mean,
                "own_count": own["count"], "own_kish_ess": own["kish_ess"], "own_freshness": own["freshness"], "own_information": own["information"],
                "own_weight_mass": own["weight_mass"], "own_weight": own_weight, "group_units": len(similar),
                "group_weight": group_weight, "support_counts": bank["unit_class_counts"][ui, strategy] if ui >= 0 else 0}
            for key, value in values.items():
                result[key][i, strategy] = value
                row_diag[f"{name}_{key}"] = value
            row_diag[f"{name}_latest_compatible"] = bool(result["latest_compatible"][i, strategy])
            row_diag[f"{name}_latest_position"] = result["latest_position"][i, strategy]
            row_diag[f"{name}_prior_source"] = "own_and_capacity_peers" if similar else ("own_and_strategy_pool" if peers else "own_and_neutral_position")
        diag_rows.append(row_diag)
    result["diagnostics"] = pd.DataFrame(diag_rows)
    result["policy"] = POLICY
    return result


def fusion_weight(ml_mse: Any, prior_mse: Any, cross: Any = 0., *,
                  mode: str = "independent_mse", predictions_equal: Any = False) -> np.ndarray:
    """Blend weight on ML; error moments include bias, not only variance."""
    ml, prior, mixed = np.broadcast_arrays(np.asarray(ml_mse, float), np.asarray(prior_mse, float), np.asarray(cross, float))
    if not all(np.isfinite(v).all() for v in (ml, prior, mixed)) or np.any(ml < -1e-12) or np.any(prior < -1e-12):
        raise ValueError("Fusion requires finite nonnegative squared-error moments")
    ml, prior = np.maximum(ml, 0.), np.maximum(prior, 0.)
    if np.any(np.abs(mixed) > np.sqrt(ml*prior) + 1e-9):
        raise ValueError("Cross moment violates the second-moment PSD bound")
    if mode == "independent_mse":
        numerator, denominator = prior, prior + ml
    elif mode == "correlated_mse":
        numerator, denominator = prior - mixed, prior + ml - 2.*mixed
    else:
        raise ValueError(f"Unknown risk fusion mode: {mode}")
    weight = np.divide(numerator, denominator, out=np.full_like(denominator, .5), where=denominator > 1e-12)
    weight = np.where(np.broadcast_to(predictions_equal, weight.shape), .5, weight)
    return np.clip(weight, 0., 1.)


def fit_reliability_bank(oof_rows: pd.DataFrame, capacity_by_unit: np.ndarray,
                         settings: dict | None = None) -> dict:
    """Store true-class forward errors; every horizon is a separate risk layer."""
    required = {"date", "unit_id", "unit_index", "strategy", "horizon", "e_ml", "e_prior", "train_end"}
    if not required.issubset(oof_rows.columns):
        raise ValueError(f"Missing reliability columns: {sorted(required-set(oof_rows.columns))}")
    rows = oof_rows.copy().reset_index(drop=True)
    groups = capacity_groups(capacity_by_unit)
    rows["unit_id"] = rows.unit_id.astype(str)
    rows["horizon_key"] = rows.horizon.map(lambda x: -1 if _horizon(x) is None else _horizon(x))
    rows["day"] = _days(rows.date)
    if np.any(_days(rows.train_end) >= rows.day.to_numpy()):
        raise ValueError("Reliability errors must be strictly forward of expert training")
    reference_column = "reference_end" if "reference_end" in rows else "reference_train_end"
    if reference_column in rows and np.any(_days(rows[reference_column]) >= rows.day.to_numpy()):
        raise ValueError("Reliability reference must strictly precede target date")
    if rows.duplicated(["date", "unit_id", "horizon_key"]).any():
        raise ValueError("Reliability has duplicate unit/date/horizon or multiple alleged true classes")
    if not np.isin(rows.strategy, [0, 1, 2]).all() or not np.isfinite(rows[["e_ml", "e_prior"]].to_numpy(float)).all():
        raise ValueError("Invalid true-class errors")
    ui = rows.unit_index.to_numpy(int)
    if np.any(ui < 0) or np.any(ui >= len(groups)):
        raise ValueError("Reliability unit index exceeds prefix capacity registry")
    rows["group"] = groups[ui]
    identities = rows[["unit_id", "unit_index"]].drop_duplicates()
    if identities.unit_id.duplicated().any() or identities.unit_index.duplicated().any():
        raise ValueError("Reliability identity is not one-to-one")
    return {"policy": POLICY, "records": rows, "settings": _settings(settings),
            "capacity_groups": groups, "capacity_by_unit": np.asarray(capacity_by_unit, float).copy(),
            "unit_lookup": dict(zip(identities.unit_id, identities.unit_index)),
            "fit_end": str(rows.date.max()) if len(rows) else "", "error_measure": "E[e^2] = variance + bias^2"}


def reliability_weights(bank: dict, targets_df: pd.DataFrame, prior_result: dict,
                        raw_ml_positions: np.ndarray | None = None, *, horizon: int | None,
                        mode: str = "independent_mse") -> dict:
    """Shrink OOF error moments unit -> capacity peers -> strategy pool."""
    if mode not in {"hierarchical_fixed", "independent_mse", "correlated_mse"}:
        raise ValueError("Unknown adaptive fusion mode")
    targets = targets_df.reset_index(drop=True)
    n = len(targets)
    learned = None if raw_ml_positions is None else np.asarray(raw_ml_positions, float)
    if (learned is not None and learned.shape != (n, 3)) or np.asarray(prior_result["prior"]).shape != (n, 3):
        raise ValueError("Position predictions must have shape (targets,3)")
    fields = ("weight", "ml_mse", "prior_mse", "cross", "ml_bias", "prior_bias", "error_corr", "own_information", "group_units", "pool_units")
    result = {key: np.full((n, 3), np.nan) for key in fields}
    result["risk_source"] = np.full((n, 3), "no_forward_oof_support", object)
    query_days = _days(targets["date"] if "date" in targets else targets["target_date"])
    horizon = _horizon(horizon)
    key = -1 if horizon is None else horizon
    config = bank["settings"]
    cache = {}
    for i, target in targets.iterrows():
        ui = _unit_index(bank, target)
        uid, day = str(target.unit_id), int(query_days[i])
        group = int(bank["capacity_groups"][ui]) if ui >= 0 else -1
        if day not in cache:
            records = bank["records"]
            # Risks are frozen stage parameters. An earlier replay additionally
            # masks target dates; no current/future residual can influence itself.
            records = records.loc[(records.day < day) & records.horizon_key.eq(key)]
            statistics = {strategy: {} for strategy in range(3)}
            for (strategy, other), part in records.groupby(["strategy", "unit_id"], sort=False):
                ml, prior = part.e_ml.to_numpy(float), part.e_prior.to_numpy(float)
                moments = np.column_stack((ml, prior, ml*ml, prior*prior, ml*prior))
                stat = _decayed(moments, part.day.to_numpy(), day, config["half_life_days"])
                statistics[int(strategy)][str(other)] = {**stat, "group": int(part.group.iloc[0])}
            cache[day] = statistics
        for strategy in range(3):
            units = cache[day][strategy]
            if not units:
                result["weight"][i, strategy] = 0.
                if mode == "hierarchical_fixed":
                    count = prior_result["support_counts"][i, strategy]
                    result["weight"][i, strategy] = count/(count+config["own_kappa"])
                continue
            own = units.get(uid)
            others = [s for unit, s in units.items() if unit != uid]
            # If only this unit has evidence, its honest forward moments are
            # the only estimable pool; no arbitrary error level is fabricated.
            pool = np.mean([s["mean"] for s in others or list(units.values())], axis=0)
            peers = [s for unit, s in units.items() if unit != uid and group >= 0 and s["group"] == group]
            group_weight = len(peers)/(len(peers)+config["group_kappa"])
            grouped = group_weight*np.mean([s["mean"] for s in peers], axis=0)+(1.-group_weight)*pool if peers else pool
            info = own["information"] if own else 0.
            own_weight = info/(info+config["risk_kappa"])
            moment = own_weight*own["mean"]+(1.-own_weight)*grouped if own else grouped
            ml_bias, prior_bias, ml_mse, prior_mse, cross = map(float, moment)
            variance_ml, variance_prior = max(ml_mse-ml_bias*ml_bias, 0.), max(prior_mse-prior_bias*prior_bias, 0.)
            denom = np.sqrt(variance_ml*variance_prior)
            corr = float(np.clip((cross-ml_bias*prior_bias)/denom, -1., 1.)) if denom > 1e-12 else np.nan
            if mode == "hierarchical_fixed":
                count = prior_result["support_counts"][i, strategy]
                weight = count/(count+config["own_kappa"])
            else:
                weight = float(fusion_weight(ml_mse, prior_mse, cross, mode=mode,
                    predictions_equal=learned is not None and abs(learned[i, strategy]-prior_result["prior"][i, strategy]) <= 1e-12))
            values = {"weight": weight, "ml_mse": ml_mse, "prior_mse": prior_mse, "cross": cross,
                      "ml_bias": ml_bias, "prior_bias": prior_bias, "error_corr": corr,
                      "own_information": info, "group_units": len(peers), "pool_units": len(others or units)}
            for field, value in values.items():
                result[field][i, strategy] = value
            result["risk_source"][i, strategy] = "own_capacity_strategy_moments" if own else ("capacity_strategy_moments" if peers else "strategy_pool_moments")
    result["model_weight"], result["mse_ml"], result["mse_prior"] = result["weight"], result["ml_mse"], result["prior_mse"]
    diagnostic = targets[["unit_id"]].copy()
    for strategy, name in enumerate(STRATEGIES):
        for field in (*fields, "risk_source"):
            diagnostic[f"{name}_risk_{field}"] = result[field][:, strategy]
    result["diagnostics"], result["mode"] = diagnostic, mode
    return result


def fit_recent_risk_bank(rows: pd.DataFrame, capacity_by_unit: Any,
                         settings: dict | None = None) -> dict:
    """Store small, strictly forward errors for the unchanged recent prior.

    This accepts predictions made before observing each target. The caller
    supplies a training/calibration prefix, never validation/test residuals
    chosen after inspecting their errors. Runtime cutoffs are checked again.
    Risks use price errors and actual offered MW width. The latter is available
    only on past calibration days, never required for a future prediction.

    ``adaptive_weight_step`` optionally refines the MAE fusion grid. Its
    reciprocal must be an integer so both endpoints retain a uniform spacing.
    Omitting it preserves the original eleven-point grid exactly.
    """
    try:
        weight_step = float((settings or {}).get("adaptive_weight_step", .1))
    except (TypeError, ValueError) as exc:
        raise ValueError("adaptive_weight_step must be finite, positive and at most one") from exc
    if not np.isfinite(weight_step) or not 0. < weight_step <= 1.:
        raise ValueError("adaptive_weight_step must be finite, positive and at most one")
    reciprocal = 1. / weight_step
    if not np.isfinite(reciprocal):
        raise ValueError("adaptive_weight_step must have a finite integer reciprocal")
    intervals = int(round(reciprocal))
    if not np.isclose(reciprocal, intervals, rtol=1e-12, atol=1e-12):
        raise ValueError("adaptive_weight_step must have an integer reciprocal")
    required = {"date", "unit_id", "unit_index", "strategy", "horizon", "train_end",
                "model_position", "prior_position", "actual_position", "domain_lower",
                "domain_upper", "actual_width_mw", "compatible"}
    if not required.issubset(rows):
        raise ValueError(f"Recent-prior calibration is missing {sorted(required-set(rows))}")
    frame = rows[list(sorted(required))].copy().reset_index(drop=True)
    frame["day"] = _days(frame.date)
    if np.any(_days(frame.train_end) >= frame.day):
        raise ValueError("Risk errors must come from strictly forward predictions")
    frame["strategy"] = frame.strategy.map({s: i for i, s in enumerate(STRATEGIES)}).fillna(frame.strategy).astype(int)
    frame["horizon"] = frame.horizon.fillna(-1).astype(int)
    if (frame.duplicated(["date", "unit_id", "horizon"]).any()
            or not frame.strategy.isin(range(3)).all()
            or ((frame.horizon != -1) & (frame.horizon < 1)).any()):
        raise ValueError("Invalid or duplicate calibration unit/date/horizon")
    frame["unit_id"] = frame.unit_id.astype(str)
    groups = capacity_groups(capacity_by_unit)
    index = frame.unit_index.to_numpy(int)
    if np.any(index < 0) or np.any(index >= len(groups)):
        raise ValueError("Calibration units are outside the fitted registry")
    frame["group"] = groups[index]
    if not frame.compatible.isin([True, False, 0, 1]).all():
        raise ValueError("compatible must contain boolean values")
    frame["compatible"] = frame.compatible.astype(bool)
    numeric = frame[["model_position", "prior_position", "actual_position",
                     "domain_lower", "domain_upper", "actual_width_mw"]].to_numpy(float)
    if (not np.isfinite(numeric).all() or np.any(numeric[:, :2] < -1e-8)
            or np.any(numeric[:, :2] > 1.+1e-8) or np.any(numeric[:, 5] <= 0)
            or np.any(numeric[:, 4] < numeric[:, 3])):
        raise ValueError("Invalid calibration positions, domains or offered widths")
    width = frame.domain_upper.to_numpy(float)-frame.domain_lower.to_numpy(float)
    frame["e_ml_price"] = (frame.model_position-frame.actual_position)*width
    frame["e_prior_price"] = (frame.prior_position-frame.actual_position)*width
    frame = frame.loc[width > 1e-8].reset_index(drop=True)
    return {"policy": RECENT_POLICY, "settings": _settings(settings),
            "records": frame, "capacity_groups": groups,
            "weight_grid": np.linspace(0., 1., intervals + 1),
            "risk_max_date": None if frame.empty else str(frame.date.max()),
            "objective": "historical offered-MW weighted price risk; recent-compatible prior unchanged"}


def recent_risk_weights(bank: dict, targets: pd.DataFrame, compatible: Any,
                        legacy_weight: Any, *, horizon: int | None,
                        mode: str = "recent_mae_grid") -> dict:
    """Estimate convex fusion weights from causal, context-matched risks.

    For each requested class, pool unit -> capacity peers -> class/horizon
    population. Latest-compatible and fallback priors have separate risks.
    Whole loss vectors/moment matrices share the same convex pooling weights;
    the correlated-MSE denominator therefore remains positive semidefinite.
    Missing evidence falls back to the existing n/(n+16) rule.
    """
    if bank.get("policy") != RECENT_POLICY or mode not in RECENT_MODES:
        raise ValueError("Unsupported recent-prior risk bank or mode")
    targets = targets.reset_index(drop=True)
    n = len(targets)
    compatibility = np.asarray(compatible, bool)
    fallback = np.asarray(legacy_weight, float)
    if (compatibility.shape != (n, 3) or fallback.shape != (n, 3)
            or not np.isfinite(fallback).all() or np.any((fallback < 0) | (fallback > 1))):
        raise ValueError("Expected bounded n-by-3 fallback weights and compatibility flags")
    h = -1 if horizon is None else int(horizon)
    if h != -1 and h < 1:
        raise ValueError("History horizon must be positive or None")
    config, grid, records = bank["settings"], np.asarray(bank["weight_grid"]), bank["records"]
    days = _days(targets.date)
    result = {"model_weight": fallback.copy(), "own_information": np.zeros((n, 3)),
              "ml_mse": np.full((n, 3), np.nan), "prior_mse": np.full((n, 3), np.nan),
              "cross": np.full((n, 3), np.nan), "estimated_mae": np.full((n, 3), np.nan),
              "loss_grid": np.full((n, 3, len(grid)), np.nan),
              "risk_source": np.full((n, 3), "legacy_no_evidence", object),
              "risk_last_day": np.full((n, 3), -1, np.int64)}
    cache = {}

    def statistics(day: int, strategy: int, is_compatible: bool) -> tuple:
        key = (day, strategy, is_compatible)
        if key in cache:
            return cache[key]
        # Even in replay, residuals need to be observable by the history cutoff.
        cutoff = day - (h if h > 0 else 1)
        part = records.loc[(records.day <= cutoff) & records.horizon.eq(h)
                           & records.strategy.eq(strategy)]
        matched = part.loc[part.compatible.eq(is_compatible)]
        source = "compatible_context" if len(matched) else "class_context_fallback"
        part = matched if len(matched) else part
        units = {}
        for uid, own in part.groupby("unit_id", sort=False):
            age = day-own.day.to_numpy(np.int64)
            temporal = np.exp2(-(age-age.min())/config["half_life_days"])
            evidence = float(temporal.sum()**2/(temporal@temporal)*np.exp2(-age.min()/config["half_life_days"]))
            mw = own.actual_width_mw.to_numpy(float)
            weights = temporal*mw
            weights /= weights.sum()
            ml, prior = own.e_ml_price.to_numpy(float), own.e_prior_price.to_numpy(float)
            loss = np.abs(ml[:, None]*grid + prior[:, None]*(1.-grid))
            moments = np.column_stack((ml*ml, prior*prior, ml*prior, loss))
            units[str(uid)] = {"moment": weights@moments, "information": evidence,
                              "group": int(own.group.iloc[0]),
                              "pool_mass": min(evidence, config["risk_kappa"])*float(np.average(mw, weights=temporal))}
        value = (units, source, int(part.day.max()) if len(part) else -1)
        cache[key] = value
        return value

    def pool(parts: list) -> np.ndarray:
        return np.average([p["moment"] for p in parts], axis=0,
                          weights=np.maximum([p["pool_mass"] for p in parts], 1e-100))

    for row, target in targets.iterrows():
        uid, ui, day = str(target.unit_id), int(target.unit_index), int(days[row])
        group = int(bank["capacity_groups"][ui]) if 0 <= ui < len(bank["capacity_groups"]) else -1
        for strategy in range(3):
            units, source, last_day = statistics(day, strategy, bool(compatibility[row, strategy]))
            if not units:
                continue
            own = units.get(uid)
            others = [value for key, value in units.items() if key != uid]
            global_moment = pool(others or list(units.values()))
            peers = [value for key, value in units.items() if key != uid and value["group"] == group]
            peer_information = sum(p["information"]/(p["information"]+config["risk_kappa"]) for p in peers)
            peer_weight = peer_information/(peer_information+config["group_kappa"])
            group_moment = peer_weight*pool(peers)+(1.-peer_weight)*global_moment if peers else global_moment
            information = own["information"] if own else 0.
            own_weight = information/(information+config["risk_kappa"])
            moment = own_weight*own["moment"]+(1.-own_weight)*group_moment if own else group_moment
            ml_mse, prior_mse, cross = map(float, moment[:3])
            if mode == "recent_correlated_mse":
                weight = float(fusion_weight(ml_mse, prior_mse, cross, mode="correlated_mse"))
            else:
                losses = moment[3:]
                tied = np.flatnonzero(losses <= losses.min()+1e-10)
                weight = float(grid[tied[np.argmin(np.abs(grid[tied]-fallback[row, strategy]))]])
            result["model_weight"][row, strategy] = weight
            result["own_information"][row, strategy] = information
            result["ml_mse"][row, strategy], result["prior_mse"][row, strategy] = ml_mse, prior_mse
            result["cross"][row, strategy] = cross
            result["estimated_mae"][row, strategy] = np.interp(weight, grid, moment[3:])
            result["loss_grid"][row, strategy] = moment[3:]
            result["risk_source"][row, strategy] = source
            result["risk_last_day"][row, strategy] = last_day
    diagnostic = targets[["unit_id"]].copy()
    for strategy, name in enumerate(STRATEGIES):
        for field, values in result.items():
            if field == "loss_grid":
                for j in range(len(grid)):
                    diagnostic[f"{name}_recent_risk_loss_{j:02d}"] = values[:, strategy, j]
            else:
                suffix = field.removeprefix("risk_")
                diagnostic[f"{name}_recent_risk_{suffix}"] = values[:, strategy]
    result["diagnostics"], result["mode"] = diagnostic, mode
    return result
