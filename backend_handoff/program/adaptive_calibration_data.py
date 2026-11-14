"""Reconstruct causal legacy-prior calibration without loading forest bundles.

This module reuses saved raw-ML forward predictions. It reconstructs the
original own-unit/class mean fallback and compatible latest-price override.
Only train/validation forward rows are calibration output. Existing test
predictions are read separately to verify reconstruction, never to choose a
weight, threshold, feature, or model. Run in the huazhong_topo environment.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

# Tiny reconstruction jobs need no BLAS worker pool; keep Windows commit use
# low before NumPy imports its native runtime. An explicit caller setting wins.
for _thread_setting in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS"):
    os.environ.setdefault(_thread_setting, "1")

import numpy as np
import pandas as pd


STRATEGIES = np.array(["low", "medium", "high"], dtype=object)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(part)
    return digest.hexdigest()


def reconstruct_fitted_prior(labels: pd.DataFrame, scores: np.ndarray,
                             selected: np.ndarray, bounds: tuple[float, float]) -> dict:
    """Exactly reproduce _fit_strategy_models' unweighted position priors."""
    part = labels.loc[selected].copy()
    part["actual_price_exact"] = scores[selected]
    part = part.loc[part.strategy_index.ge(0)].copy()
    if (pd.to_datetime(part.reference_training_end) >= pd.to_datetime(part.date)).any():
        raise ValueError("A historical strategy label used a nonhistorical reference")
    index = part.strategy_index.to_numpy(int)
    low = np.where(index == 0, bounds[0], np.where(index == 1,
                   part.lower_threshold.to_numpy(float), part.upper_threshold.to_numpy(float)))
    high = np.where(index == 2, bounds[1], np.where(index == 1,
                    part.upper_threshold.to_numpy(float), part.lower_threshold.to_numpy(float)))
    width = high - low
    score = part.actual_price_exact.to_numpy(float)
    if np.any(score < low - 1e-7) or np.any(score > high + 1e-7):
        raise ValueError("Historical price is outside its original class domain")
    part["position"] = np.clip(np.divide(score - low, width,
        out=np.full(len(part), .5), where=width > 1e-8), 0., 1.)
    part["identified"] = width > 1e-8
    count = part.groupby(["unit_id", "strategy_index"]).size().to_dict()
    identified = part.loc[part.identified]
    own = identified.groupby(["unit_id", "strategy_index"]).position.mean().to_dict()
    own_count = identified.groupby(["unit_id", "strategy_index"]).size().to_dict()
    pooled = identified.groupby("strategy_index").position.mean().to_dict()
    return {"own": own, "count": count, "own_count": own_count,
            "pooled": {s: float(pooled.get(s, .5)) for s in range(3)},
            "bounds": tuple(map(float, bounds))}


def latest_visible(rows: pd.DataFrame, history: pd.DataFrame,
                   history_scores: np.ndarray) -> pd.DataFrame:
    """Vectorized per-unit as-of lookup; no-history never reads a quote."""
    n = len(rows)
    dates = pd.to_datetime(rows.date).to_numpy(dtype="datetime64[D]").astype(np.int64)
    horizons = rows.horizon.to_numpy(int)
    result = pd.DataFrame({"last_quote_date": np.full(n, "", object),
        "latest_offer_price": np.full(n, np.nan), "history_age_days": np.full(n, np.nan),
        "history_count": np.zeros(n, int), "cold_start": np.ones(n, bool)})
    source_dates = pd.to_datetime(history.date).to_numpy(dtype="datetime64[D]").astype(np.int64)
    source_groups = history.groupby("unit_id", sort=False).indices
    for uid, targets in rows.groupby("unit_id", sort=False).indices.items():
        targets = np.asarray(targets, int)
        targets = targets[horizons[targets] > 0]
        if not len(targets) or uid not in source_groups:
            continue
        source = np.asarray(source_groups[uid], int)
        source = source[np.argsort(source_dates[source], kind="stable")]
        days = source_dates[source]
        stops = np.searchsorted(days, dates[targets] - horizons[targets], side="right")
        good = stops > 0
        targets, stops = targets[good], stops[good]
        latest = source[stops - 1]
        result.loc[targets, "last_quote_date"] = history.date.to_numpy()[latest]
        result.loc[targets, "latest_offer_price"] = history_scores[latest]
        result.loc[targets, "history_age_days"] = dates[targets] - source_dates[latest]
        result.loc[targets, "history_count"] = stops
        result.loc[targets, "cold_start"] = False
    return result


def attach_legacy(rows: pd.DataFrame, fitted: dict, history: pd.DataFrame,
                  history_scores: np.ndarray, strength: float = 16.) -> pd.DataFrame:
    """Add the selected-class legacy prior, support weight and causal provenance."""
    rows = rows.reset_index(drop=True).copy()
    latest = latest_visible(rows, history, history_scores)
    rows = pd.concat([rows, latest], axis=1)
    keys = list(zip(rows.unit_id.astype(str), rows.strategy_index.astype(int)))
    rows["fitted_prior_position"] = [fitted["own"].get(k, fitted["pooled"][k[1]]) for k in keys]
    rows["support_count"] = [fitted["count"].get(k, 0) for k in keys]
    rows["identified_support_count"] = [fitted["own_count"].get(k, 0) for k in keys]
    rows["fitted_prior_source"] = ["unit_class_mean" if k in fitted["own"] else "pooled_class_mean" for k in keys]
    score = rows.latest_offer_price.to_numpy(float)
    lo, hi = rows.domain_lower.to_numpy(float), rows.domain_upper.to_numpy(float)
    strategy = rows.strategy_index.to_numpy(int)
    floor, ceiling = fitted["bounds"]
    tolerance = 16. * np.finfo(float).eps * max(1., abs(floor), abs(ceiling))
    # For the selected class, its saved domain contains every threshold needed
    # to reproduce _strategy_labels; the unused other-class threshold is not
    # guessed. Classification tolerance and domain roundoff are distinct.
    same_class = np.where(strategy == 0, score < hi - 1e-8,
                 np.where(strategy == 2, score > lo + 1e-8,
                          (score >= lo - 1e-8) & (score <= hi + 1e-8)))
    compatible = (~rows.cold_start.to_numpy(bool) & same_class & (hi-lo > 1e-8)
        & (score >= floor-tolerance) & (score <= ceiling+tolerance)
        & (score >= lo-tolerance) & (score <= hi+tolerance))
    rows["compatible"] = compatible
    latest_position = np.full(len(rows), np.nan)
    latest_position[compatible] = np.clip((score[compatible]-lo[compatible]) / (hi[compatible]-lo[compatible]), 0., 1.)
    rows["latest_position"] = latest_position
    rows["prior_position"] = np.where(compatible, latest_position, rows.fitted_prior_position)
    rows["legacy_model_weight"] = rows.support_count / (rows.support_count + strength)
    rows["legacy_applied_position"] = (rows.legacy_model_weight*rows.model_position
        + (1.-rows.legacy_model_weight)*rows.prior_position)
    rows["domain_width_price"] = hi-lo
    for name, column in (("model", "model_position"), ("prior", "prior_position"),
                         ("legacy", "legacy_applied_position")):
        rows[name+"_offer_price"] = lo + rows[column].to_numpy(float)*(hi-lo)
        rows[name+"_error_price"] = rows[name+"_offer_price"]-rows.actual_offer_price
    rows["e_ml"] = rows.model_position-rows.actual_position
    rows["e_prior"] = rows.prior_position-rows.actual_position
    rows["strategy"] = STRATEGIES[strategy]
    return rows


def prepare_calibration(project: Path, output_dir: Path | None = None) -> dict:
    base = project / "outputs" / "baseline"
    adaptive = project / "outputs" / "adaptive_prior"
    output = output_dir or project / "outputs" / "adaptive_revision" / "calibration"
    sources = {"reconstruction_program": Path(__file__).resolve(),
        "arrays": base/"prepared/prepared_arrays.npz",
        "bids": base/"prepared/bid_summary.csv", "history": base/"prepared/quote_history.csv",
        "units": base/"prepared/unit_registry.csv", "daily": base/"prepared/daily_summary.csv",
        "labels": base/"models/quote_strategy_labels.csv",
        "position_stages": base/"models/quote_strategy_position_stages.json",
        "forward_errors": adaptive/"models/quote_adaptive_forward_errors.csv",
        "metrics": adaptive/"models/metrics.json",
        "test_reconstruction_only": adaptive/"models/quote_adaptive_test_predictions.csv"}
    fingerprints = {name: {"path": str(path.resolve()), "sha256": sha256(path), "bytes": path.stat().st_size}
                    for name, path in sources.items()}
    bids = pd.read_csv(sources["bids"], dtype={"date": str, "unit_id": str, "bid_id": str})
    history = pd.read_csv(sources["history"], dtype={"date": str, "unit_id": str, "bid_id": str})
    units = pd.read_csv(sources["units"], dtype={"unit_id": str})
    daily = pd.read_csv(sources["daily"], dtype={"date": str})
    labels = pd.read_csv(sources["labels"], dtype={"date": str, "unit_id": str})
    metrics = json.loads(sources["metrics"].read_text(encoding="utf-8"))
    stage_audit = json.loads(sources["position_stages"].read_text(encoding="utf-8"))
    arrays = np.load(sources["arrays"], allow_pickle=False)
    if not np.array_equal(arrays["bid_ids"], bids.bid_id) or not np.array_equal(arrays["quote_history_bid_ids"], history.bid_id):
        raise ValueError("Saved CSV and numerical curve identities do not align")
    curves = arrays["bid_curves"]
    scores = curves.mean(1)
    history_scores = arrays["quote_history_curves"].mean(1)
    if bids.duplicated(["date", "unit_id"]).any() or history.duplicated(["date", "unit_id"]).any():
        raise ValueError("Duplicate unit/date quote")
    labels = labels.set_index(["date", "unit_id"]).loc[list(zip(bids.date, bids.unit_id))].reset_index()
    daily_index = daily.set_index("date")
    bid_split = bids.date.map(daily_index.split)
    complete = ~bids.date.map(daily_index.is_imputed_day).to_numpy(bool)
    bid_values = bids[["date", "unit_id", "qmin", "qmax"]].copy()
    bid_values["actual_offer_price"] = scores
    bid_values["actual_width_mw"] = bids.qmax-bids.qmin
    unit_lookup = {uid: i for i, uid in enumerate(units.unit_id)}
    forward = pd.read_csv(sources["forward_errors"], dtype={"date": str, "unit_id": str, "horizon": str})
    forward["split"] = forward.date.map(daily_index.split)
    excluded_test_rows = int(forward.split.eq("test").sum())
    forward = forward.loc[forward.split.isin(["train", "validation"])].copy()
    forward = forward.rename(columns={"strategy": "strategy_index", "prior_position": "hierarchical_prior_position",
                                       "e_prior": "hierarchical_error_position"})
    forward["horizon"] = forward.horizon.replace({"none": "-1"}).astype(int)
    forward = forward.merge(bid_values.drop(columns=["qmin", "qmax"]), on=["date", "unit_id"], validate="many_to_one")
    folds = {int(f["fold_id"]): f for f in metrics["quotes"]["adaptive_prior"]["oof_audit"] if f["status"] == "complete"}
    parts, fold_checks = [], []
    for fold_id, rows in forward.groupby("fold_id", sort=True):
        spec = folds[int(fold_id)]
        selected = bids.date.lt(spec["prefix_cut_date"]).to_numpy() & complete
        if int(selected.sum()) != spec["n_train_bids"] or bids.loc[selected, "date"].max() != spec["train_end"]:
            raise ValueError(f"Fold {fold_id} strict training prefix differs from saved OOF audit")
        bounds = (float(curves[selected].min()), float(curves[selected].max()))
        if not np.allclose(bounds, spec["prefix_price_bounds"], atol=0., rtol=0.):
            raise ValueError("Reconstructed prefix price bounds differ")
        if not rows.train_end.eq(spec["train_end"]).all() or not rows.reference_end.eq(spec["train_end"]).all():
            raise ValueError("Forward row training cutoff does not match fold audit")
        if not rows.date.gt(spec["train_end"]).all():
            raise ValueError("Forward target is not after its training prefix")
        if not rows.unit_index.eq(rows.unit_id.map(unit_lookup)).all():
            raise ValueError("OOF unit indices differ from saved registry")
        prior = reconstruct_fitted_prior(labels, scores, selected, bounds)
        part = attach_legacy(rows, prior, history, history_scores)
        part["capacity_mw"] = np.asarray(spec["prefix_capacities"], float)[part.unit_index.to_numpy(int)]
        part["prefix_cut_date"] = spec["prefix_cut_date"]
        parts.append(part)
        fold_checks.append({"fold_id": int(fold_id), "train_end": spec["train_end"],
            "prefix_cut_date": spec["prefix_cut_date"], "n_training_bids": int(selected.sum()),
            "n_calibration_rows": len(part), "n_calibration_dates": int(part.date.nunique()),
            "target_split": spec["target_split"], "price_bounds": bounds})
    calibration = pd.concat(parts, ignore_index=True).sort_values(["date", "unit_id", "horizon"]).reset_index(drop=True)
    if calibration.duplicated(["date", "unit_id", "horizon"]).any():
        raise ValueError("Calibration records duplicated across folds")
    actual_reconstruction = calibration.domain_lower + calibration.actual_position*calibration.domain_width_price
    actual_max_error = float(np.abs(actual_reconstruction-calibration.actual_offer_price).max())
    if actual_max_error > 1e-8:
        raise ValueError("Saved true position does not reproduce the observed quote price")
    visible = ~calibration.cold_start
    cutoffs = pd.to_datetime(calibration.date)-pd.to_timedelta(calibration.horizon.clip(lower=0), unit="D")
    if (pd.to_datetime(calibration.loc[visible, "last_quote_date"]) > cutoffs.loc[visible]).any():
        raise ValueError("Latest quote crossed its permitted horizon")
    # Separate correctness-only audit. No test record is appended to calibration
    # and none of these test errors is used to select weights or hyperparameters.
    verification = verify_test_legacy(sources["test_reconstruction_only"], bids, scores,
        curves, labels, history, history_scores, stage_audit["trainvalid"], metrics)
    output.mkdir(parents=True, exist_ok=True)
    filename = output / "legacy_prior_forward_calibration.csv"
    calibration.to_csv(filename, index=False, encoding="utf-8-sig", float_format="%.17g")
    report = {"schema": "legacy_prior_calibration_v1", "output": str(filename.resolve()),
        "n_rows": len(calibration), "n_unit_days": int(calibration[["date", "unit_id"]].drop_duplicates().shape[0]),
        "n_dates": int(calibration.date.nunique()), "date_min": str(calibration.date.min()),
        "date_max": str(calibration.date.max()), "n_test_oof_rows_excluded": excluded_test_rows,
        "split_summary": calibration.groupby("split").agg(rows=("date", "size"), dates=("date", "nunique")).to_dict("index"),
        "compatible_rows": int(calibration.compatible.sum()), "horizons": sorted(calibration.horizon.unique().tolist()),
        "actual_position_price_max_abs_error": actual_max_error, "fold_checks": fold_checks,
        "test_correctness_audit": verification, "source_fingerprints": fingerprints,
        "output_sha256": sha256(filename),
        "semantics": {"prior_position": "Exact legacy own/class mean, or pooled fallback; latest strictly compatible quote overrides it",
            "model_position": "Saved raw forest forward prediction, never retrained here",
            "actual_position": "Actual target position; truth may be outside [0,1] when past prefix bounds are exceeded",
            "strategy": "Actual target class under the frozen fold reference; this is posthoc conditional restoration, not ex-ante class prediction",
            "horizon": "1/2/4/8 days; -1 means no runtime history and no latest quote is read",
            "history_age_days": "Actual latest eligible run-date age; NaN for no-history/cold, not the old 3650-day sentinel",
            "support_count": "Original class label count, including degenerate position domains; weight n/(n+16)",
            "capacity_mw": "Capacity from the strict fold training prefix, not a full-year estimate",
            "coverage": "Saved internal OOF excludes every imputed boundary date; validation coverage is a subset of the original outer validation",
            "selection_guard": "Only train and validation rows exported; known test is used exclusively for implementation identity checks",
            "loss_scope": "Scalar mean-price calibration only; no decoded candidate curves are available in these cached rows"}}
    (output/"legacy_prior_calibration_audit.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    arrays.close()
    return report


def verify_test_legacy(path: Path, bids: pd.DataFrame, scores: np.ndarray,
                       curves: np.ndarray, labels: pd.DataFrame, history: pd.DataFrame,
                       history_scores: np.ndarray, stage: dict, metrics: dict) -> dict:
    """Identity test against existing legacy outputs; never provides training rows."""
    parts = []
    for chunk in pd.read_csv(path, chunksize=10000, dtype={"date": str, "unit_id": str}):
        parts.append(chunk.loc[chunk["mode"].eq("legacy_fixed")].copy())
    saved = pd.concat(parts, ignore_index=True)
    rows = saved.rename(columns={"actual_strategy_index": "strategy_index", "reference_train_end": "train_end"}).copy()
    rows["horizon"] = rows.horizon_days.fillna(-1).astype(int)
    rows = rows.drop(columns=["prior_position", "history_age_days", "strategy"])
    selected = bids.date.le(stage["train_end"]).to_numpy()
    bounds = (float(curves[selected].min()), float(curves[selected].max()))
    if list(bounds) != stage["price_bounds"] or stage["train_end"] != metrics["split"]["validation"]["end"]:
        raise ValueError("Legacy outer trainvalid stage metadata differs")
    fitted = reconstruct_fitted_prior(labels, scores, selected, bounds)
    fitted_stage_error = 0.
    for entry in stage["position_priors"]:
        key = (entry["unit_id"], int(np.flatnonzero(STRATEGIES == entry["strategy"])[0]))
        value = fitted["own"].get(key, fitted["pooled"][key[1]])
        fitted_stage_error = max(fitted_stage_error, abs(value-entry["position_prior"]))
        if fitted["count"].get(key, 0) != entry["n_class_labels"]:
            raise ValueError("Reconstructed class support differs from saved stage")
    rebuilt = attach_legacy(rows, fitted, history, history_scores)
    checks = {
        "fitted_stage_prior_max_abs_error": fitted_stage_error,
        "applied_prior_max_abs_error": float(np.abs(rebuilt.prior_position-saved.prior_position).max()),
        "support_weight_max_abs_error": float(np.abs(rebuilt.legacy_model_weight-saved.position_model_weight).max()),
        "fused_position_max_abs_error": float(np.abs(rebuilt.legacy_applied_position-saved.applied_position).max()),
        "fused_price_max_abs_error": float(np.abs(rebuilt.legacy_offer_price-saved.predicted_offer_price).max()),
        "visible_history_age_max_abs_error": float(np.abs(rebuilt.loc[~rebuilt.cold_start, "history_age_days"]
            -saved.loc[~rebuilt.cold_start, "history_age_days"]).max())}
    if max(checks.values()) > 1e-8:
        raise ValueError(f"Legacy reconstruction identity check failed: {checks}")
    return {"purpose": "Correctness only; no test weight selection or test records in calibration CSV",
        "n_rows": len(saved), "n_dates": int(saved.date.nunique()),
        "n_compatible": int(rebuilt.compatible.sum()), "n_nohistory": int(rebuilt.horizon.eq(-1).sum()),
        "all_checks_passed": True, **checks}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    report = prepare_calibration(args.project.resolve(), args.output_dir)
    print(json.dumps({key: report[key] for key in ("output", "n_rows", "n_dates", "split_summary", "test_correctness_audit")},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
