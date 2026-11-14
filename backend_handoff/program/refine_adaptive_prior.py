"""低内存复核近期状态先验：完整曲线验证、冻结测试、生产场景。

不重训边界；只顺序拟合两个报价前缀。七个均价融合方案共享原始专家，
每次重新运行依赖均价的形状解码。测试只用于冻结方案评分，生产风险库才
允许吸收已完成的测试历史。各阶段、各预测批次均可恢复。
"""
from __future__ import annotations

import os
for _variable in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[_variable] = "1"

import argparse
import gc
import hashlib
import inspect
import json
from pathlib import Path
import shutil
import sys
import time

TASK_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TASK_DIR / "_deps"))
sys.path.insert(0, str(TASK_DIR / "program"))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

import joblib
import numpy as np
import pandas as pd
from threadpoolctl import threadpool_limits

import modeling as M
import adaptive_prior as A
from run_pipeline import read_prepared

METHODS = ("pure_ml", "fixed_k4", "legacy_k16", "fixed_k64", "pure_prior",
           "recent_correlated_mse", "recent_mae_grid")
HORIZONS = (1, 2, 4, 8, None)
VERSION = "recent_prior_full_curve_revision_v1"


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            value.update(block)
    return value.hexdigest()


def plain_json(value):
    if isinstance(value, dict):
        return {str(k): plain_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, np.ndarray)):
        return [plain_json(v) for v in value]
    if isinstance(value, np.generic):
        return plain_json(value.item())
    if isinstance(value, float) and not np.isfinite(value):
        return None
    if isinstance(value, Path):
        return str(value)
    return value


def save_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(plain_json(value), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def save_csv(path: Path, frame: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    frame.to_csv(temporary, index=False, encoding="utf-8-sig")
    temporary.replace(path)


def merge_csv(paths: list[Path], destination: Path) -> None:
    """逐批复制已保存表格，避免同时保留35个宽表。"""
    temporary = destination.with_suffix(".csv.tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="") as output:
        first = True
        for source in paths:
            for chunk in pd.read_csv(source, encoding="utf-8-sig", dtype={"unit_id": str}, chunksize=10000):
                chunk.to_csv(output, index=False, header=first)
                first = False
    temporary.replace(destination)


def single_thread_estimators(value) -> None:
    """只更改并行资源参数，不复制或重训树。"""
    if isinstance(value, dict):
        for child in value.values():
            single_thread_estimators(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            single_thread_estimators(child)
    elif hasattr(value, "get_params"):
        if "n_jobs" in value.get_params(deep=False):
            value.set_params(n_jobs=1)


class Revision:
    def __init__(self, baseline: Path, output: Path):
        self.baseline, self.output = baseline, output
        output.mkdir(parents=True, exist_ok=True)
        self.source = baseline / "models" / "model_bundle.joblib"
        log("读取基线元数据及prepared；随后释放生产树，避免与前缀拟合同时驻留")
        base = joblib.load(self.source)
        self.data = read_prepared(baseline)
        self.signature = M.compute_data_signature(self.data)
        if base["prepared_signature"] != self.signature:
            raise ValueError("Baseline/prepared signatures differ")
        if base["quote_strategy_model"]["position_prior_policy"] != M.POSITION_PRIOR_POLICY:
            raise ValueError("Expected unchanged forest recent-compatible baseline")
        self.settings = dict(base["settings"])
        self.settings["n_jobs"] = 1
        self.edges = np.asarray(base["evaluation_interval_edges"], float).copy()
        label_source = base["quote_strategy_labels"].copy()
        self.original_metrics = base["metrics"]
        del base
        gc.collect()
        data = self.data
        self.dates = np.asarray(data["boundary_dates"]).astype(str)
        self.splits = np.asarray(data["split_labels"]).astype(str)
        self.bids = data["bids"].reset_index(drop=True)
        self.units = data["units"].reset_index(drop=True)
        date_lookup = {d: i for i, d in enumerate(self.dates)}
        unit_lookup = {str(u): i for i, u in enumerate(self.units.unit_id)}
        self.di = np.array([date_lookup[str(d)] for d in self.bids.date])
        self.ui = np.array([unit_lookup[str(u)] for u in self.bids.unit_id])
        self.curves = np.asarray(data["bid_curves"], float)
        self.history, self.history_curves = data["quote_history"], data["quote_history_curves"]
        self.errors = np.asarray(data["errors"], float)
        self.x = M.make_features(data["da"], self.dates)
        self.space = M._space_reference_features(data["da"])
        label_source["date"] = label_source.date.astype(str)
        label_source["unit_id"] = label_source.unit_id.astype(str)
        table = label_source.set_index(["date", "unit_id"]).loc[
            list(zip(self.bids.date.astype(str), self.bids.unit_id.astype(str)))].reset_index()
        self.labels = {"labels": table.strategy_index.to_numpy(int)}
        self.labels.update({key: table[key].to_numpy() for key in
                            ("lower_threshold", "upper_threshold", "reference_training_end")})
        labeled = self.labels["labels"] >= 0
        if np.any(pd.to_datetime(self.labels["reference_training_end"][labeled]).to_numpy()
                  >= pd.to_datetime(self.bids.loc[labeled, "date"]).to_numpy()):
            raise ValueError("Frozen labels contain future reference information")
        fit_sources = {name: inspect.getsource(getattr(M, name)) for name in
                       ("_fit_strategy_models", "_fit_strategy_branch", "_fit_strategy_reference",
                        "_capacity_from_history", "_quote_history_state", "_strategy_position_targets")}
        self.fit_key = joblib.hash({"version": VERSION, "data": self.signature,
            "settings": self.settings, "edges": self.edges, "labels": table,
            "fit_sources": fit_sources, "leaf": 6})
        self.prediction_sources = {name: digest(TASK_DIR / "program" / name)
                                   for name in ("modeling.py", "adaptive_prior.py", "refine_adaptive_prior.py")}
        self.calibration_path = output / "calibration" / "legacy_prior_forward_calibration.csv"
        self.calibration_sha = digest(self.calibration_path)
        self.context = {"prepared_signature": self.signature, "fit_key": self.fit_key,
                        "prediction_source_sha256": self.prediction_sources,
                        "calibration_sha256": self.calibration_sha,
                        "baseline_sha256": digest(self.source)}
        calibration = pd.read_csv(self.calibration_path, encoding="utf-8-sig", dtype={"unit_id": str})
        self.train_risk = calibration.loc[calibration["split"].eq("train")].copy()
        train_end = self.dates[np.flatnonzero(self.splits == "train")[-1]]
        if self.train_risk.empty or not self.train_risk.date.le(train_end).all():
            raise ValueError("Training-only forward calibration dates invalid")
        del calibration
        save_json(output / "experiment_specification.json", {
            "version": VERSION, "methods": METHODS, "horizons": [1, 2, 4, 8, -1],
            "baseline": baseline, **self.context,
            "prepared_signature": self.signature, "fit_key": self.fit_key,
            "prediction_source_sha256": self.prediction_sources,
            "calibration_sha256": self.calibration_sha, "settings": self.settings,
            "leaf": 6, "selection_horizons": [1, 4, -1],
            "selection_metric": "mean MW-weighted full-curve MAE across h1/h4/no-history",
            "shape_quantity_support": "unchanged n/(n+16); shape redecoded per candidate",
            "evaluation_scope": "development holdout; historical test was previously inspected, not a fresh blind test",
            "risk_validation": "strict train OOF only",
            "risk_test": "train OOF + complete outer validation legacy forward predictions; no test residuals",
            "risk_production": "train OOF + complete validation + complete test legacy forward predictions",
            "outer_preprocessing": "baseline prepared convention; preprocessing selected only on original train",
            "boundary_models_retrained": False})

    def require_stage(self, stage: str, *, selection: bool = False) -> dict:
        """独立恢复必须核对前阶段的数据、代码、标签与校准来源。"""
        folder = self.output / "evaluation" / stage
        path = folder / ("selection.json" if selection else "stage_audit.json")
        artifact = json.loads(path.read_text(encoding="utf-8"))
        mismatches = [key for key, value in self.context.items() if artifact.get(key) != value]
        if mismatches:
            raise ValueError(f"{stage} evidence has stale {mismatches}; rerun --stage {stage} using cached prefix")
        stage_audit = json.loads((folder / "stage_audit.json").read_text(encoding="utf-8"))
        if stage_audit.get("status") != "complete":
            raise ValueError(f"{stage} evidence is not complete; resume that stage first")
        if not (folder / "matched_predictions.csv").is_file() or not (folder / "metrics.json").is_file():
            raise ValueError(f"{stage} evidence incomplete; rerun the stage")
        return artifact

    def design(self, mask, capacity):
        cap = capacity[self.ui[mask]]
        groups = M.assign_error_intervals(self.errors[self.di[mask]], self.edges)
        plain = np.column_stack((self.x[self.di[mask]], self.errors[self.di[mask]],
            np.eye(5)[groups], cap, np.eye(len(self.units))[self.ui[mask]])).astype(np.float32)
        targets = self.bids.loc[mask, ["date", "unit_id"]].reset_index(drop=True)
        targets["unit_index"] = self.ui[mask]
        return plain, cap, targets

    def fit_prefix(self, target_split: str) -> dict:
        stop = int(np.flatnonzero(self.splits == target_split)[0])
        path = self.output / "models" / f"{target_split}_prefix.joblib"
        key = joblib.hash((self.fit_key, stop))
        if path.exists():
            fitted = joblib.load(path)
            if fitted.get("cache_key") == key:
                single_thread_estimators(fitted)
                log(f"复用 {target_split} 报价前缀，训练截止 {fitted['train_end']}")
                return fitted
            del fitted
            gc.collect()
        day_mask = np.arange(len(self.dates)) < stop
        mask = day_mask[self.di]
        source_times = pd.to_datetime(self.data["daily_source_max_timestamps"])
        if source_times[day_mask].max() > pd.Timestamp(str(self.dates[stop])):
            raise ValueError("Prefix source timestamp exceeds target start")
        capacity = M._capacity_from_history(self.bids.loc[mask], self.units)
        plain, cap, targets = self.design(mask, capacity)
        log(f"拟合 {target_split} 前缀至 {self.dates[stop-1]}，{mask.sum()} 条，leaf6，单线程")
        states = {h: M._quote_history_state(self.history, self.history_curves, targets, cap, h)
                  for h in M.QUOTE_HISTORY_HORIZONS}
        with threadpool_limits(limits=1):
            expert = M._fit_strategy_models(plain, states, self.curves[mask],
                self.bids.loc[mask, "qmin"].to_numpy(float), self.bids.loc[mask, "qmax"].to_numpy(float),
                cap, self.labels["labels"][mask], self.ui[mask], len(self.units), self.settings, 6,
                reference={k: self.labels[k][mask] for k in ("lower_threshold", "upper_threshold")})
        del states, plain
        gc.collect()
        with threadpool_limits(limits=1):
            reference = M._fit_strategy_reference(self.space[self.di[mask]], self.ui[mask], cap,
                                                   self.curves[mask], len(self.units), self.settings)
        fitted = {"cache_key": key, "expert": expert, "reference": reference,
            "capacity": capacity, "edges": self.edges, "train_end": str(self.dates[stop-1]),
            "prefix_cut_date": str(self.dates[stop]), "n_train_days": int(day_mask.sum()),
            "n_train_bids": int(mask.sum()), "maximum_source_timestamp": str(source_times[day_mask].max())}
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".joblib.tmp")
        joblib.dump(fitted, temporary, compress=3)
        temporary.replace(path)
        log(f"已缓存 {target_split} 前缀")
        return fitted

    def risk_rows(self, stage: str) -> pd.DataFrame:
        parts = [self.train_risk]
        if stage in ("test", "production"):
            parts.append(pd.read_csv(self.output / "evaluation" / "validation" / "legacy_forward_risk.csv",
                                     encoding="utf-8-sig", dtype={"unit_id": str}))
        if stage == "production":
            parts.append(pd.read_csv(self.output / "evaluation" / "test" / "legacy_forward_risk.csv",
                                     encoding="utf-8-sig", dtype={"unit_id": str}))
        # Use canonical columns so unrelated CSV versions cannot coerce booleans.
        fields = ["date", "unit_id", "unit_index", "strategy", "horizon", "train_end",
                  "model_position", "prior_position", "actual_position", "domain_lower",
                  "domain_upper", "actual_width_mw", "compatible"]
        result = pd.concat([p[fields] for p in parts], ignore_index=True)
        if result.duplicated(["date", "unit_id", "horizon"]).any():
            raise ValueError("Risk bank duplicated target; old validation OOF must not be appended")
        return result

    def evaluate(self, split: str) -> None:
        folder = self.output / "evaluation" / split
        folder.mkdir(parents=True, exist_ok=True)
        if split == "test":
            selection = self.require_stage("validation", selection=True)
            self.require_stage("validation")
            log(f"测试冻结 validation 选中的 {selection['selected_method']}；七个预先指定候选仅作同口径诊断")
        fitted = self.fit_prefix(split)
        mask = self.splits[self.di] == split
        actual, bids = self.curves[mask], self.bids.loc[mask].reset_index(drop=True)
        plain, cap, targets = self.design(mask, fitted["capacity"])
        reference = M._predict_strategy_reference(fitted["reference"], self.space[self.di[mask]], self.ui[mask], cap)
        classes = M._strategy_labels(actual.mean(1), reference)
        row = np.arange(len(actual))
        risk_rows = self.risk_rows(split)
        if not risk_rows.date.lt(targets.date.min()).all():
            raise ValueError("Stage-frozen risks include evaluation dates")
        risk = A.fit_recent_risk_bank(risk_rows, fitted["capacity"], self.settings)
        key = joblib.hash((fitted["cache_key"], self.prediction_sources, self.calibration_sha, risk["records"]))
        stage_audit = {"split": split, "prediction_key": key, "status": "running", **self.context,
            **{k: fitted[k] for k in ("train_end", "prefix_cut_date", "n_train_days", "n_train_bids", "maximum_source_timestamp")},
            "target_start": targets.date.min(), "target_end": targets.date.max(),
            "n_target_days": targets.date.nunique(), "n_target_bids": len(targets),
            "n_risk_rows": len(risk["records"]), "risk_max_date": risk["risk_max_date"],
            "risk_excludes_target_split": True, "test_used_for_selection": False}
        save_json(folder / "stage_audit.json", stage_audit)
        np.savez_compressed(folder / "actual_curves.npz", curves=actual, qmin=bids.qmin.to_numpy(float),
            qmax=bids.qmax.to_numpy(float), date=targets.date.to_numpy(str),
            unit_id=targets.unit_id.to_numpy(str), actual_strategy_index=classes)
        summaries, csv_paths, risk_paths = [], [], []
        for horizon in HORIZONS:
            hkey = -1 if horizon is None else horizon
            log(f"{split} horizon={hkey} 构造因果报价状态")
            state = M._quote_history_state(self.history, self.history_curves, targets, cap, horizon)
            for method in ("legacy_k16", *(m for m in METHODS if m != "legacy_k16")):
                stem = f"{method}_h{hkey}"
                table_path = folder / "batches" / f"{stem}.csv"
                metric_path = folder / "batches" / f"{stem}.json"
                curve_path = folder / "curves" / f"{stem}.npz"
                risk_path = folder / "batches" / f"{stem}_risk.csv"
                if (metric_path.exists() and table_path.exists() and curve_path.exists()
                        and (method != "legacy_k16" or risk_path.exists())):
                    metric = json.loads(metric_path.read_text(encoding="utf-8"))
                    if metric.get("prediction_key") == key:
                        summaries.append(metric)
                        csv_paths.append(table_path)
                        if method == "legacy_k16":
                            risk_paths.append(risk_path)
                        log(f"复用 {split} {stem}")
                        continue
                model = dict(fitted["expert"])
                override = None
                support = np.eye(len(self.units))[self.ui[mask]] @ model["unit_class_counts"]
                if method in A.RECENT_MODES:
                    model.update(position_prior_policy=M.RECENT_ADAPTIVE_POSITION_PRIOR_POLICY,
                                 recent_risk_bank=risk, fusion_mode=method)
                elif method == "pure_ml":
                    override = np.ones_like(support, dtype=float)
                elif method == "pure_prior":
                    override = np.zeros_like(support, dtype=float)
                elif method != "legacy_k16":
                    k = float(method.split("k")[-1])
                    override = support / (support+k)
                with threadpool_limits(limits=1):
                    prediction = M._predict_strategy_models(model, plain, state, cap, reference,
                        horizon is None, position_weight_override=override)
                if (not np.isfinite(prediction["curves"]).all()
                        or np.min(np.diff(prediction["curves"], axis=2)) < -1e-8
                        or np.min(np.diff(prediction["target_scores"], axis=0)) < -1e-8
                        or np.any(prediction["qmax"] <= prediction["qmin"])):
                    raise AssertionError("Decoded curves violate finite/monotone/ordered/positive-width requirements")
                measured = M._strategy_metrics(actual, prediction, bids, classes)
                table = targets.copy()
                table["split"], table["method"], table["mode"] = split, method, method
                table["horizon"], table["horizon_days"] = hkey, horizon
                table["actual_strategy_index"] = classes
                table["strategy"] = np.asarray(M.STRATEGY_NAMES, object)[classes]
                table["actual_width_mw"] = bids.qmax.to_numpy(float)-bids.qmin.to_numpy(float)
                matched_curve = prediction["curves"][classes, row]
                matched_score = prediction["target_scores"][classes, row]
                table["matched_curve_mae_price"] = np.abs(matched_curve-actual).mean(1)
                table["actual_offer_price"], table["predicted_offer_price"] = actual.mean(1), matched_score
                table["signed_score_error"] = matched_score-actual.mean(1)
                table["score_error"] = np.abs(table.signed_score_error)
                for name, field in (("model_position", "strategy_position_model"), ("prior_position", "strategy_position_prior"),
                    ("applied_position", "strategy_position"), ("position_model_weight", "position_model_weight"),
                    ("domain_lower", "strategy_domain_lower"), ("domain_upper", "strategy_domain_upper"),
                    ("compatible", "strategy_latest_compatible"), ("support_count", "support"),
                    ("shape_support_weight", "support_weight")):
                    table[name] = prediction[field][classes, row]
                width = table.domain_upper.to_numpy(float)-table.domain_lower.to_numpy(float)
                table["actual_position"] = np.divide(actual.mean(1)-table.domain_lower, width,
                    out=np.full(len(table), np.nan), where=width > 1e-8)
                for field in ("qmin", "qmax"):
                    table[f"actual_{field}_mw"] = bids[field].to_numpy(float)
                    table[f"predicted_{field}_mw"] = prediction[field][classes, row]
                    table[f"{field}_error_mw"] = np.abs(table[f"predicted_{field}_mw"]-table[f"actual_{field}_mw"])
                diagnostics = prediction["diagnostics"]
                for field in ("history_age_days", "history_count", "cold_start", "last_quote_date", "prediction_branch"):
                    table[field] = diagnostics[field].to_numpy()
                for field in ("model_weight", "own_information", "ml_mse", "prior_mse", "cross", "estimated_mae", "risk_source", "risk_last_day"):
                    values = np.full(len(table), None if field == "risk_source" else np.nan, dtype=object if field == "risk_source" else float)
                    for strategy, name in enumerate(M.STRATEGY_NAMES):
                        column = f"{name}_recent_risk_{field.removeprefix('risk_')}"
                        take = classes == strategy
                        if column in diagnostics:
                            values[take] = diagnostics.loc[take, column].to_numpy()
                    table[f"risk_{field.removeprefix('risk_')}"] = values
                table["train_end"] = fitted["train_end"]
                table["reference_train_end"] = fitted["train_end"]
                table["history_cutoff"] = "" if horizon is None else (
                    pd.to_datetime(table.date)-pd.Timedelta(days=horizon)).dt.strftime("%Y-%m-%d")
                table["strict_complete_boundary_day"] = ~np.asarray(self.data["daily_imputed"], bool)[self.di[mask]]
                table["error_interval_index"] = M.assign_error_intervals(self.errors[self.di[mask]], self.edges)
                reconstructed = table.domain_lower+table.applied_position*(table.domain_upper-table.domain_lower)
                if not np.allclose(reconstructed, matched_score, rtol=0, atol=1e-8):
                    raise AssertionError("Mean position reconstruction mismatch")
                weighted_curve = float(np.average(table.matched_curve_mae_price, weights=table.actual_width_mw))
                if abs(weighted_curve-measured["matched_strategy_curve_mw_weighted_mae_price"]) > 1e-8:
                    raise AssertionError("Independent MW curve metric mismatch")
                metric = {"prediction_key": key, "split": split, "method": method, "mode": method,
                    "horizon": hkey, "horizon_days": horizon, "n_bids": len(table), "n_days": table.date.nunique(),
                    **measured, "matched_strategy_score_mw_weighted_mae_price": float(np.average(table.score_error, weights=table.actual_width_mw)),
                    "matched_qmin_mae_mw": float(table.qmin_error_mw.mean()),
                    "matched_qmax_mae_mw": float(table.qmax_error_mw.mean()),
                    "matched_qmin_mw_weighted_mae_mw": float(np.average(table.qmin_error_mw, weights=table.actual_width_mw)),
                    "matched_qmax_mw_weighted_mae_mw": float(np.average(table.qmax_error_mw, weights=table.actual_width_mw)),
                    "matched_compatible_fraction": float(table.compatible.mean()),
                    "mean_position_model_weight": float(table.position_model_weight.mean()),
                    "full_curve_redecoded": True}
                curve_path.parent.mkdir(parents=True, exist_ok=True)
                np.savez_compressed(curve_path, curves=prediction["curves"], qmin=prediction["qmin"],
                    qmax=prediction["qmax"], target_scores=prediction["target_scores"],
                    model_weight=prediction["position_model_weight"], actual_strategy_index=classes,
                    date=targets.date.to_numpy(str), unit_id=targets.unit_id.to_numpy(str))
                save_csv(table_path, table)
                if method == "legacy_k16":
                    save_csv(risk_path, table.loc[width > 1e-8].copy())
                    risk_paths.append(risk_path)
                save_json(metric_path, metric)
                summaries.append(metric)
                csv_paths.append(table_path)
                log(f"{split} {stem}: MW曲线MAE={weighted_curve:.8f}，均价={metric['matched_strategy_score_mw_weighted_mae_price']:.8f}")
                del prediction, table, diagnostics, model
                gc.collect()
            del state
            gc.collect()
        merge_csv(csv_paths, folder / "matched_predictions.csv")
        merge_csv(risk_paths, folder / "legacy_forward_risk.csv")
        save_json(folder / "metrics.json", summaries)
        save_csv(folder / "metrics.csv", pd.DataFrame(summaries))
        if split == "validation":
            scores = [{"method": method, "selection_score": float(np.mean([
                r["matched_strategy_curve_mw_weighted_mae_price"] for r in summaries
                if r["method"] == method and r["horizon"] in (1, 4, -1)]))} for method in METHODS]
            selected = min(scores, key=lambda r: (r["selection_score"], r["method"] != "legacy_k16"))["method"]
            save_json(folder / "selection.json", {"selected_method": selected, "selection_scores": scores,
                **self.context,
                "primary_metric": "mean MW-weighted full-curve MAE at horizons 1/4/no-history",
                "horizons": [1, 4, -1], "test_used_for_selection": False, "prediction_key": key,
                "frozen_candidates": METHODS, "selected_before_test": True})
            log(f"VALIDATION 选定 {selected}；不根据测试结果改选")
        else:
            legacy = next(r for r in summaries if r["method"] == "legacy_k16" and r["horizon"] == 1)
            expected = 79.986761
            observed = legacy["matched_strategy_curve_mw_weighted_mae_price"]
            audit = {"expected_baseline_h1": expected, "observed_baseline_h1": observed,
                     "absolute_difference": abs(observed-expected), "tolerance": 1e-5,
                     "passed": abs(observed-expected) < 1e-5, "selection_frozen": selection}
            save_json(folder / "baseline_reproduction.json", audit)
            if not audit["passed"]:
                raise AssertionError(f"Baseline reproduction failed: {observed} versus {expected}")
            log(f"TEST 基线复现通过：{observed:.10f}")
        stage_audit["status"] = "complete"
        save_json(folder / "stage_audit.json", stage_audit)
        del fitted, risk
        gc.collect()

    def production(self) -> None:
        validation = self.output / "evaluation" / "validation"
        testing = self.output / "evaluation" / "test"
        selection = self.require_stage("validation", selection=True)
        self.require_stage("validation")
        self.require_stage("test")
        reproduction = json.loads((testing / "baseline_reproduction.json").read_text(encoding="utf-8"))
        if not reproduction["passed"]:
            raise ValueError("Cannot publish before baseline reproduction passes")
        method = selection["selected_method"]
        log(f"生产复用基线最终专家和全部边界，启用 validation 选定 {method}")
        bundle = joblib.load(self.source)
        single_thread_estimators(bundle)
        model = dict(bundle["quote_strategy_model"])
        risk = A.fit_recent_risk_bank(self.risk_rows("production"), bundle["quote_capacity"], self.settings)
        if method in A.RECENT_MODES:
            model.update(position_prior_policy=M.RECENT_ADAPTIVE_POSITION_PRIOR_POLICY,
                         recent_risk_bank=risk, fusion_mode=method)
        elif method != "legacy_k16":
            # Runtime support is deliberately separate from shape shrinkage.
            model["position_fusion_override"] = ({"kind": "constant", "value": 1. if method == "pure_ml" else 0.}
                if method in ("pure_ml", "pure_prior") else {"kind": "support_k", "k": float(method.split("k")[-1])})
            model["fusion_mode"] = method
        model["recent_revision_selected_method"] = method
        bundle["quote_strategy_model"] = model
        bundle["quote_position_prior_policy"] = model["position_prior_policy"]
        bundle["quote_prior_family"] = "adaptive_recent"
        bundle["settings"] = {**bundle["settings"], "quote_prior_family": "adaptive_recent"}
        bundle["quote_adaptive_revision"] = {"version": VERSION, "selected_method": method,
            "validation_selection": selection, "risk_max_date": risk["risk_max_date"],
            "risk_rows": len(risk["records"]), "raw_experts_reused": True, "boundary_models_reused": True,
            "test_residuals_used_for_production_only": True,
            "evaluation_directory": str(self.output / "evaluation")}
        # Preserve inherited metrics explicitly as inherited, never relabel them.
        selected_test = [r for r in json.loads((testing / "metrics.json").read_text(encoding="utf-8"))
                         if r["method"] == method]
        selected_h1 = next(r for r in selected_test if r["horizon"] == 1)
        bundle["metrics"] = {"schema_version": 5, "split": self.original_metrics.get("split"),
            "boundary": self.original_metrics.get("boundary"),
            "adaptive_revision": bundle["quote_adaptive_revision"],
            "quotes": {"revision_metrics_file": str(testing / "metrics.json"),
                "selected_method": method, "history_horizon_metrics": selected_test,
                "conditional_levels": selected_h1, "strategy_conditioned_test": selected_h1},
            "baseline_metrics_reference": str(self.baseline / "models" / "metrics.json"),
            "interpretation": "独立V2完整曲线对照；边界指标继承未修改基线，报价为本次冻结测试"}
        destination = self.output / "models" / "model_bundle.joblib"
        temporary = destination.with_suffix(".joblib.tmp")
        joblib.dump(bundle, temporary, compress=3)
        temporary.replace(destination)
        save_json(self.output / "models" / "metrics.json", bundle["metrics"])
        save_json(self.output / "production_audit.json", bundle["quote_adaptive_revision"])
        save_csv(self.output / "calibration" / "production_recent_risk.csv", risk["records"])
        prepared = self.output / "prepared"
        prepared.mkdir(parents=True, exist_ok=True)
        for source in (self.baseline / "prepared").iterdir():
            if source.is_file():
                shutil.copy2(source, prepared / source.name)
        fingerprint = self.baseline / "source_fingerprints.json"
        if fingerprint.is_file():
            shutil.copy2(fingerprint, self.output / fingerprint.name)
        config = json.loads((self.baseline / "effective_config.json").read_text(encoding="utf-8"))
        config.update(output_dir=str(self.output), n_jobs=1,
                      quote_prior_family="adaptive_recent", execution_stage="adaptive_revision",
                      quote_position_prior_policy=bundle["quote_position_prior_policy"])
        save_json(self.output / "effective_config.json", config)
        from generate import generate_scenarios
        generated = generate_scenarios(self.data, bundle, config)
        save_json(self.output / "generation_summary.json", {"audit": generated["audit"],
            "n_scenarios": len(generated["manifest"]), "n_boundary_rows": len(generated["boundaries"]),
            "n_quote_rows": len(generated["scores"]), "n_bid_segments": len(generated["bids"])})
        log("生产模型与15场景已保存")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=("validation", "test", "production", "all"), default="all")
    parser.add_argument("--baseline-dir", type=Path, default=TASK_DIR / "outputs" / "baseline")
    parser.add_argument("--output-dir", type=Path, default=TASK_DIR / "outputs" / "adaptive_revision")
    args = parser.parse_args()
    started = time.perf_counter()
    revision = Revision(args.baseline_dir.resolve(), args.output_dir.resolve())
    if args.stage in ("validation", "all"):
        revision.evaluate("validation")
    if args.stage in ("test", "all"):
        revision.evaluate("test")
    if args.stage in ("production", "all"):
        revision.production()
    log(f"阶段 {args.stage} 完成，用时 {time.perf_counter()-started:.1f} 秒")


if __name__ == "__main__":
    main()
