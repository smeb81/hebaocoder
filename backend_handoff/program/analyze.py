"""独立分析已生成结果：读回校验、数值对照、绘图与中文报告。

本模块只读取CSV、JSON与allow_pickle=False的NPZ；不载入训练模型，
不重新训练或重新生成场景。全部分析与绘图集中在本文件。
运行：conda run -n huazhong_topo python "scenario generation bidding simulation/program/analyze.py"
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
from pathlib import Path
import sys

TASK_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TASK_DIR / "_deps"))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

import numpy as np
import pandas as pd

from generate import ERROR_QUANTILES, validate_scenarios
from preprocess import COMPONENTS, competitive_space, _prepare_bids

QUOTE_MODE_LABELS = {"relative_strategy": "相对策略模型（有历史）",
                     "latest_known_quote_baseline": "最近报价基线",
                     "no_history_strategy": "相对策略模型（无历史）",
                     "fitted_unit_prior_baseline": "冻结本机基准"}
STRATEGY_LABELS = {"low": "相对偏低", "medium": "常规", "high": "相对偏高"}
ADAPTIVE_PRIOR_POLICY = "confidence_adaptive_hierarchical_v1"
FUSION_MODE_LABELS = {"legacy_fixed": "原先验＋固定权重",
                      "hierarchical_fixed": "分层历史先验＋固定权重",
                      "independent_mse": "分层先验＋独立误差MSE权重",
                      "correlated_mse": "分层先验＋相关误差MSE权重"}
QUOTE_BACKENDS = {
    "forest": ("ExtraTrees", "outputs/baseline", "现有ExtraTrees兼容近期位置版"),
    "transformer": ("Transformer", "outputs/transformer", "Transformer序列报价实验版"),
    "adaptive": ("ExtraTrees＋自适应先验", "outputs/adaptive_prior", "自适应分层历史先验实验版"),
    "catboost": ("CatBoost", "outputs/catboost", "CatBoost报价实验版"),
}


def uses_adaptive_prior(metrics: dict) -> bool:
    return metrics.get("quotes", {}).get("position_prior_policy") == ADAPTIVE_PRIOR_POLICY


def quote_model_family(metrics: dict) -> str:
    """旧schema5没有算法字段，沿用原森林；实验必须在指标中声明算法。"""
    return str(metrics.get("quotes", {}).get("quote_model_family", "forest"))


def quote_backend_key(metrics: dict) -> str:
    return "adaptive" if uses_adaptive_prior(metrics) else quote_model_family(metrics)


def quote_backend_sources(current_metrics: dict) -> list[tuple[str, Path | None, dict]]:
    """只读各实验冻结证据；当前指标始终排在末尾，不重写其他报告。"""
    current = quote_backend_key(current_metrics)
    sources = []
    if current != "forest":
        for key, (_, folder, _) in QUOTE_BACKENDS.items():
            path = TASK_DIR / folder / "models/metrics.json"
            if key != current and path.exists():
                source = _read_json(path)
                if quote_backend_key(source) != key:
                    raise ValueError(f"实验目录{folder}与实际模型类型不一致。")
                sources.append((key, path.parent.parent, source))
    sources.append((current, None, current_metrics))
    return sources


def quote_point_test_metrics(metrics: dict) -> tuple[str, dict]:
    """算法名与指标存储名分开；schema5生成器均导出interval_supervised。"""
    quotes = metrics.get("quotes", {})
    names = (quotes.get("selected_model", ""), "interval_supervised", "error_conditional")
    for name in names:
        group = quotes.get(name, {})
        if isinstance(group, dict) and isinstance(group.get("all_test"), dict):
            return str(name), group["all_test"]
    return "", {}

def tabulate_metrics(metrics: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    boundary, quotes = [], []
    for name, values in metrics.get("boundary", {}).items():
        if not isinstance(values, dict) or "all_test" not in values:
            continue
        group = values.get("observed_only_test", values["all_test"])
        boundary.append({"模型": name, "测试日数": group["n_days"],
                         "比较目标": values.get("interpretation", {
                             "centered_response_fit": "历史实时减模型共同响应后的条件差异",
                             "error_conditional": "生成日前中心场景对历史实时，仅作对照",
                             "raw_interval_prediction": "非负收缩前日前中心场景对历史实时，仅作对照",
                             "response_fit": "未去共同偏差的历史实时响应",
                             "raw_response_prediction": "未去共同偏差的原始历史实时响应"}.get(name, "历史实时边界")),
                         "评分口径": "原始观测小时/完整观测日" if "observed_only_test" in values else "含重建的完整数组",
                         "负荷MAE_MW": group.get("component_mae_mw", {}).get("load"),
                         "水电MAE_MW": group.get("component_mae_mw", {}).get("hydro"),
                         "新能源MAE_MW": group.get("component_mae_mw", {}).get("renewable"),
                         "空间实测小时数": group.get("space_observed_hours"),
                         "日均可评分天数": group.get("daily_observed_days"),
                         "逐时竞价空间MAE_MW": group.get("space_hourly_mae_mw"),
                         "日均竞价空间MAE_MW": group.get("space_daily_mean_mae_mw")})
    for name, values in metrics.get("quotes", {}).items():
        if name == "error_conditional" and "interval_supervised" in metrics.get("quotes", {}):
            continue
        if not isinstance(values, dict):
            continue
        if "all_test" in values:
            group = values["all_test"]
        elif name.startswith("latest_known_quote_gap_"):
            group = values.get("test", {}).get("all_test", {})
        else:
            continue
        if not group.get("n_bids"):
            continue
        label = metrics["quotes"].get("selected_model", name) if name == "interval_supervised" else name
        quotes.append({"模型": label, "测试报价数": group["n_bids"],
                       "整曲线出力区间加权MAE_元每MWh": group["curve_mw_weighted_mae_price"],
                       "面积均价MAE_元每MWh": group["score_mae_price"],
                       "申报起点MAE_MW": group["qmin_mae_mw"],
                       "申报终点MAE_MW": group["qmax_mae_mw"]})
    return pd.DataFrame(boundary), pd.DataFrame(quotes)

def read_actual_quotes(data: dict) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """读取运行日实际申报作事后画图对照，复用清洗规则，不送入训练或生成。"""
    date = str(data["reference_date"])
    info_path = TASK_DIR / "spot_unit_bid_info_202611041451.csv"
    step_path = TASK_DIR / "spot_step_curve_data_202611041552.csv"
    segment_columns = ["date", "unit_id", "unit_name", "bid_id", "step_index",
                       "step_start_mw", "step_end_mw", "step_price", "time_begin", "time_end"]
    audit = {"reference_date": date, "use": "post_generation_actual_quote_plot_only",
             "used_for_training_or_generation": False, "n_available_units": 0,
             "n_requested_units": len(data["units"]), "sources": {}}

    def unavailable(reason):
        audit["availability_note"] = reason
        return pd.DataFrame(columns=["date", "unit_id", "unit_name", "bid_id"]), pd.DataFrame(columns=segment_columns), audit

    if not info_path.exists() or not step_path.exists():
        return unavailable("未找到原始报价文件，图中不补造实际报价。")
    columns = ["run_date", "unit_id", "unit_name", "members_name", "bid_id", "unit_type",
               "spot_type", "bid_status", "bid_time", "update_time"]
    info = pd.read_csv(info_path, usecols=columns, dtype=str, encoding="utf-8-sig")
    info = info.loc[info.run_date.eq(date) & info.unit_type.eq("020000") & info.spot_type.eq("1")
                    & info.unit_id.isin(data["units"].unit_id)].copy()
    audit["n_raw_records"] = len(info)
    if info.empty:
        return unavailable("原始文件没有该运行日对应机组的火电日前报价记录。")
    if info.bid_id.duplicated().any():
        raise ValueError("当日实际报价包含重复bid_id，不能直接叠加。")
    try:
        summary, _, _, cleaning, _, rejected = _prepare_bids(TASK_DIR, info, np.asarray([date]), 64, 1)
    except ValueError as exc:
        if str(exc) in {"清洁边界日内没有通过验证的火电报价。", "指定历史窗口内没有通过验证的火电报价。"}:
            return unavailable("当日实际报价未通过既有时间、版本及整条分段曲线校验。")
        raise
    summary = summary.merge(info[["bid_id", "bid_status", "bid_time", "update_time"]],
                            on="bid_id", validate="one_to_one")
    selected = set(summary.bid_id)
    pieces = []
    for chunk in pd.read_csv(step_path, dtype={"bid_data_id": str}, encoding="utf-8-sig", chunksize=200000):
        pieces.append(chunk.loc[chunk.bid_data_id.isin(selected)])
    segments = pd.concat(pieces, ignore_index=True).rename(columns={
        "bid_data_id": "bid_id", "step_start": "step_start_mw",
        "step_end": "step_end_mw", "step_price_decode": "step_price"})
    segments = segments.merge(summary[["date", "unit_id", "unit_name", "bid_id"]],
                               on="bid_id", validate="many_to_one")
    segments = segments[segment_columns].sort_values(["unit_id", "step_index"]).reset_index(drop=True)
    for column in ("step_start_mw", "step_end_mw", "step_price", "step_index"):
        segments[column] = pd.to_numeric(segments[column], errors="raise")
    for path in (info_path, step_path):
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        audit["sources"][path.name] = {"path": str(path), "sha256": digest.hexdigest()}
    audit.update(n_available_units=len(summary), n_original_segments=len(segments),
                 n_rejected_records=len(rejected), version_policy=cleaning["version_policy"],
                 status_policy=cleaning["status_policy"],
                 availability_note="原始有效整日分段报价，保留原始出力边界与价格，不经过PCA或分段重拟合。")
    return summary, segments, audit


def create_figures(data: dict, generated: dict, output_dir: Path) -> list[str]:
    """生成少量用于核验的分析图；所有绘图代码集中在结果阶段。"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.sans-serif": ["Microsoft YaHei", "SimHei", "DejaVu Sans"],
                         "axes.unicode_minus": False, "figure.dpi": 150,
                         "axes.spines.top": False, "axes.spines.right": False})
    directory = output_dir / "figures"
    directory.mkdir(parents=True, exist_ok=True)
    names = []

    def save(fig, name):
        fig.savefig(directory / name, dpi=180, bbox_inches="tight")
        plt.close(fig)
        names.append(name)

    fig, ax = plt.subplots(figsize=(8, 4.5), layout="constrained")
    values = np.sort(data["errors"])
    ax.step(values * 100, np.arange(1, len(values) + 1) / len(values), where="post", label="全部保留日")
    strict = np.sort(data["errors"][~data["daily_imputed"]])
    ax.step(strict * 100, np.arange(1, len(strict) + 1) / len(strict), where="post", alpha=.65, label="仅完整观测日")
    qs = np.quantile(values, ERROR_QUANTILES)
    ax.scatter(qs * 100, ERROR_QUANTILES, color="#b44335", zorder=3)
    for value, q in zip(qs, ERROR_QUANTILES):
        ax.annotate(f"{q:.0%}: {value:.1%}", (value * 100, q), xytext=(5, -12 if q > .9 else 7), textcoords="offset points", fontsize=8)
    ax.set(xlabel="日能量相对误差（%）", ylabel="累计概率", title="实时与日前火电竞价空间误差分布")
    ax.legend(loc="lower right")
    ax.grid(alpha=.2)
    save(fig, "error_distribution.png")

    colors = plt.cm.viridis(np.linspace(.1, .9, 5))
    fig, axes = plt.subplots(3, 1, figsize=(9, 9), sharex=True, layout="constrained")
    for component, ax in enumerate(axes):
        ax.plot(np.arange(1, 25), data["reference_da"][:, component], "k--", label="日前预测", lw=1.8)
        for row, color in enumerate(colors):
            ax.plot(np.arange(1, 25), generated["scenario"][row, :, component], color=color, label=f"{ERROR_QUANTILES[row]:.0%}代表区间")
        ax.set(ylabel=["负荷（MW）", "水电（MW）", "新能源合计（MW）"][component])
        ax.set_title(["上图：负荷", "中图：水电", "下图：新能源合计"][component], loc="left", fontsize=11)
        ax.grid(alpha=.2)
    axes[0].legend(ncol=3, fontsize=8)
    fig.suptitle(f"{data['reference_date']}：以日前预测为中心的五组边界（新版）")
    axes[-1].set(xlabel="运行日时段（小时结束标记）", xticks=[1, 4, 8, 12, 16, 20, 24])
    save(fig, "boundary_scenarios_da_centered.png")
    # 保持旧链接可打开；报告改用新文件名，区分本次日前中心版本。
    (directory / "boundary_scenarios.png").write_bytes((directory / "boundary_scenarios_da_centered.png").read_bytes())

    fig, (ax, difference_ax) = plt.subplots(2, 1, figsize=(9, 7), layout="constrained")
    da_space = competitive_space(data["reference_da"])
    ax.plot(np.arange(1, 25), da_space, "k--", label="日前预测", lw=2)
    difference_ax.axhline(0, color="black", linestyle="--", linewidth=1.5)
    for row, color in enumerate(colors):
        scenario_space = competitive_space(generated["scenario"][row])
        ax.plot(np.arange(1, 25), scenario_space, color=color, label=f"{ERROR_QUANTILES[row]:.0%}代表区间")
        difference_ax.plot(np.arange(15, 21), (scenario_space-da_space)[14:20],
                           color=color, marker="o", markersize=4)
    ax.set(xlabel="运行日时段", ylabel="火电竞价空间（MW）", xticks=[1, 4, 8, 12, 16, 20, 24],
           title=f"{data['reference_date']}：日前中心版竞价空间")
    ax.legend(ncol=3, fontsize=8)
    ax.grid(alpha=.2)
    difference_ax.set(xlabel="运行日时段", ylabel="生成值－日前值（MW）", xticks=np.arange(15, 21),
                      title="15—20时偏差：零线上方高于日前，零线下方低于日前")
    difference_ax.grid(alpha=.2)
    save(fig, "competitive_space_scenarios_da_centered.png")
    (directory / "competitive_space_scenarios.png").write_bytes((directory / "competitive_space_scenarios_da_centered.png").read_bytes())

    selected_units = data["units"].sort_values("qmax", ascending=False).head(4)
    actual_segments = data.get("actual_quote_segments", pd.DataFrame(columns=["unit_id"]))
    actual_classes = data.get("actual_quote_strategy_classification", pd.DataFrame())
    class_by_unit = actual_classes.set_index("unit_id").actual_strategy.to_dict() if not actual_classes.empty else {}
    fig, axes = plt.subplots(2, 2, figsize=(10, 7), layout="constrained")
    for ax, metadata in zip(axes.flat, selected_units.itertuples(index=False)):
        for level, label, color in (("low", "相对偏低", "#377eb8"), ("medium", "常规", "#4daf4a"), ("high", "相对偏高", "#e07b39")):
            group = generated["bids"].loc[
                (generated["bids"].scenario_id == f"E50_{level}") & (generated["bids"].unit_id == metadata.unit_id)]
            ax.stairs(group.step_price, np.r_[group.step_start_mw.iloc[0], group.step_end_mw], label=label, color=color, baseline=None)
        actual = actual_segments.loc[actual_segments.unit_id.eq(metadata.unit_id)].sort_values("step_index") if not actual_segments.empty else actual_segments
        if not actual.empty:
            ax.stairs(actual.step_price, np.r_[actual.step_start_mw.iloc[0], actual.step_end_mw],
                      label="当日实际报价", color="#202020", linestyle="--", linewidth=2.0,
                      baseline=None, zorder=5)
        else:
            ax.text(.02, .98, "当日实际报价缺失", transform=ax.transAxes, va="top", fontsize=8, color="#555555")
        actual_class = class_by_unit.get(metadata.unit_id)
        title = str(metadata.unit_name)
        if actual_class:
            title += f"｜实际属{STRATEGY_LABELS[actual_class]}（原日前条件）"
        ax.set(title=title, xlabel="申报出力（MW）", ylabel="申报价（元/MWh）")
        ax.legend(fontsize=8)
        ax.grid(alpha=.2)
    fig.suptitle(f"{data['reference_date']}：E50边界下三类策略与实际报价")
    save(fig, "representative_bid_curves.png")

    table = generated["manifest"].pivot(index="boundary_id", columns="quote_level", values="weighted_system_offer_price")[["low", "medium", "high"]]
    fig, ax = plt.subplots(figsize=(7, 4.5), layout="constrained")
    rendered = ax.imshow(table.to_numpy(), cmap="YlOrRd", aspect="auto")
    for row in range(5):
        for col in range(3):
            color = "white" if rendered.norm(table.iloc[row, col]) > .65 else "black"
            ax.text(col, row, f"{table.iloc[row, col]:.1f}", ha="center", va="center", color=color)
    ax.set(xticks=[0, 1, 2], xticklabels=["低报价", "中报价", "高报价"], yticks=np.arange(5),
           yticklabels=["5%代表区间", "25%代表区间", "50%代表区间", "75%代表区间", "95%代表区间"],
           title="15场景全系统段宽加权平均申报价")
    fig.colorbar(rendered, ax=ax, label="元/MWh（申报价，非出清价）")
    save(fig, "scenario_quote_levels.png")

    # 同一冻结测试集上的缺报对照；实测只用于指标，不进入场景推理。
    horizons = data.get("quote_history_horizon_metrics", pd.DataFrame())
    required = {"mode", "horizon_days", "score_mae_price", "curve_mae_price"}
    if not horizons.empty and required.issubset(horizons.columns):
        fig, axes = plt.subplots(1, 3, figsize=(13, 4.4), layout="constrained")
        horizons = horizons.copy()
        gap_values = pd.to_numeric(horizons.horizon_days, errors="coerce")
        horizons["plot_gap"] = gap_values.where(gap_values.gt(0), 10.)
        all_gaps = sorted(horizons.plot_gap.unique())
        positions = {value: index for index, value in enumerate(all_gaps)}
        palette = {"relative_strategy": "#377eb8", "latest_known_quote_baseline": "#777777",
                   "no_history_strategy": "#e07b39", "fitted_unit_prior_baseline": "#8c63a8"}
        for mode, group in horizons.groupby("mode", sort=False):
            group = group.sort_values("plot_gap")
            xs = group.plot_gap.map(positions)
            label = QUOTE_MODE_LABELS.get(mode, str(mode))
            style = "--" if "baseline" in str(mode) else "-"
            for ax, column in zip(axes[:2], ("score_mae_price", "curve_mae_price")):
                ax.plot(xs, group[column], marker="o", linestyle=style, color=palette.get(mode), label=label, markersize=4)
            if "score_error_p95_price" in group and pd.to_numeric(group.score_error_p95_price, errors="coerce").notna().any():
                axes[2].plot(xs, group.score_error_p95_price, marker="o", linestyle=style,
                             color=palette.get(mode), label=label, markersize=4)
        labels = ["无历史" if value == 10. else str(int(value - 1)) for value in all_gaps]
        for ax, title, ylabel in zip(axes, ("常规类面积均价误差", "常规类完整曲线误差", "均价误差尾部"),
                                    ("MAE（元/MWh）", "MAE（元/MWh）", "绝对误差P95（元/MWh）")):
            ax.set(title=title, ylabel=ylabel, xlabel="连续缺报日数", xticks=range(len(labels)), xticklabels=labels)
            ax.grid(alpha=.2)
        axes[0].legend(fontsize=7)
        fig.suptitle("报价历史可用性：冻结模型的时间留出测试误差")
        save(fig, "quote_history_robustness.png")
    return names


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write_csv(frame: pd.DataFrame, path: Path) -> None:
    frame.to_csv(path, index=False, encoding="utf-8-sig", float_format="%.15g")


def _plain(value):
    """JSON不输出NaN，未知指标保留为null。"""
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, np.ndarray)):
        return [_plain(item) for item in value]
    if isinstance(value, np.generic):
        return _plain(value.item())
    if isinstance(value, float) and not np.isfinite(value):
        return None
    return value


def _write_json(value: dict, path: Path) -> None:
    path.write_text(json.dumps(_plain(value), ensure_ascii=False, indent=2,
                               allow_nan=False), encoding="utf-8")


def read_results(output_dir: Path) -> tuple[dict, dict, dict, dict, dict]:
    """从保存文件重建分析输入；保持NPZ/CSV的机组和场景顺序一致。"""
    output_dir = Path(output_dir).resolve()
    prepared, scenarios = output_dir / "prepared", output_dir / "scenarios"
    read = lambda path: pd.read_csv(path, encoding="utf-8-sig", low_memory=False,
                                    dtype={"unit_id": str, "bid_id": str, "date": str})
    with np.load(prepared / "prepared_arrays.npz", allow_pickle=False) as stored:
        data = {key: stored[key] for key in (
            "reference_da", "reference_date", "errors", "daily_imputed", "boundary_dates")}
        for key in ("da", "rt", "rt_observed_mask", "daily_strict"):
            if key in stored:
                data[key] = stored[key]
    data["reference_date"] = str(data["reference_date"].item())
    data.update(units=read(prepared / "unit_registry.csv"),
                bids=read(prepared / "bid_summary.csv"),
                audit=_read_json(prepared / "audit.json"))
    history_path = prepared / "quote_history.csv"
    data["quote_history"] = read(history_path) if history_path.exists() else data["bids"].copy()
    generated = {key: read(scenarios / filename) for key, filename in (
        ("boundaries", "boundary_scenarios.csv"), ("bids", "bid_scenarios.csv"),
        ("scores", "unit_quote_summary.csv"), ("manifest", "scenario_manifest.csv"),
        ("hourly", "indicative_supply_stack.csv"), ("quantiles", "error_quantiles.csv"))}
    generated["audit"] = _read_json(scenarios / "validation.json")
    with np.load(scenarios / "scenario_arrays.npz", allow_pickle=False) as stored:
        generated["scenario"] = stored["scenario"] if "scenario" in stored else stored["rt"]
        generated["rt"] = stored["rt"]
        if "boundary_weights" in stored:
            generated["boundary_weights"] = stored["boundary_weights"]
        generated["quote_grids"] = stored["quote_grids"]
        if "rt_initial" in stored:
            generated["rt_initial"] = stored["rt_initial"]
        if not np.array_equal(stored["units"], data["units"].unit_id.to_numpy(str)):
            raise ValueError("场景NPZ与机组注册表顺序不一致")
        if not np.allclose(stored["da"], data["reference_da"], rtol=0, atol=1e-7):
            raise ValueError("场景NPZ与预处理日前边界不一致")
    config = _read_json(output_dir / "effective_config.json")
    config["output_dir"] = str(output_dir)
    metrics = _read_json(output_dir / "models" / "metrics.json")
    family = quote_model_family(metrics)
    if (family not in {"forest", "transformer", "catboost"}
            or config.get("quote_model_family", "forest") != family
            or generated["audit"].get("quote_model_family", "forest") != family):
        raise ValueError("配置、训练指标与场景算法类型不一致，不能混用不同生成器证据。")
    for name in ("scores", "manifest"):
        if "quote_model_family" in generated[name] and not generated[name].quote_model_family.eq(family).all():
            raise ValueError(f"{name}中的报价算法类型与训练指标不一致。")
    prior_policy = metrics.get("quotes", {}).get("position_prior_policy")
    if (metrics.get("schema_version") != 5
            or metrics.get("quotes", {}).get("generator") != "space_relative_strategy_models"
            or generated["audit"].get("quote_generator") != "space_relative_strategy_models"
            or not metrics.get("quotes", {}).get("strategy_position_stages")
            or generated["audit"].get("score_parameterization") != "within_class_position"
            or prior_policy not in {"latest_compatible_else_fitted_position", ADAPTIVE_PRIOR_POLICY}
            or generated["audit"].get("quote_position_prior_policy") != prior_policy):
        raise ValueError("本版分析需要匹配的schema 5类内位置模型和场景；旧模型请用归档的分析程序。")
    if config.get("quote_position_prior_policy", prior_policy) != prior_policy:
        raise ValueError("运行配置的先验策略与训练指标、场景策略不一致。")
    if "position_prior_policy" in generated["scores"] and not generated["scores"].position_prior_policy.eq(prior_policy).all():
        raise ValueError("逐曲线先验策略与训练指标不一致，不能混合不同策略的证据。")
    if uses_adaptive_prior(metrics) and ("position_model_weight" not in generated["scores"]
            or not metrics["quotes"].get("adaptive_prior")):
        raise ValueError("自适应先验必须导出均价位置专用权重及训练评价证据，不能用形状权重代替。")
    # 本版不复用旧报价模型的PCA/高斯残差审计；正式留出指标必须来自同一metrics。
    for name in ("quote_history_horizon_metrics", "quote_unit_test_metrics"):
        key = "history_horizon_metrics" if name.endswith("horizon_metrics") else "per_unit_test"
        records = metrics.get("quotes", {}).get(key, [])
        data[name] = pd.DataFrame(records) if isinstance(records, list) else pd.DataFrame()
        path = output_dir / "models" / f"{name}.csv"
        if path.exists() and not data[name].empty:
            saved = read(path)
            # JSON是与模型绑定的指标源，CSV只作为相同内容的可读副本。
            comparable = data[name].copy()
            nested_columns = [column for column in comparable if comparable[column].map(
                lambda value: isinstance(value, (dict, list))).any()]
            for column in nested_columns:
                comparable[column] = comparable[column].map(
                    lambda value: str(value) if isinstance(value, (dict, list)) else value)
            # JSON空值为None，CSV空单元格读作NaN；统一缺失值再比，避免假差异警告。
            comparable = comparable.where(comparable.notna(), np.nan)
            try:
                pd.testing.assert_frame_equal(saved, comparable, check_dtype=False,
                                              check_exact=False, rtol=1e-10, atol=1e-10)
            except AssertionError:
                print(f"[结果分析] {name}.csv与当前训练指标不一致，采用metrics.json重建。", flush=True)
            else:
                if not nested_columns:
                    data[name] = saved
    fingerprints = output_dir / "source_fingerprints.json"
    if not fingerprints.exists():
        fingerprints = prepared / "source_fingerprints.json"
    sources = _read_json(fingerprints)
    prepared_sources = _read_json(prepared / "source_fingerprints.json")
    scenario_sources = generated["audit"].get("source_fingerprints", sources)
    if sources != prepared_sources or scenario_sources != sources:
        raise ValueError("结果、场景与预处理的来源指纹不一致，请先重新生成匹配结果")
    for name in ("quote_condition_support", "quote_condition_sensitivity", "quote_history_state", "quote_missing_history_sensitivity", "quote_classification_reference"):
        path = scenarios / f"{name}.csv"
        generated[name] = read(path) if path.exists() else pd.DataFrame()
    for name in ("source_boundary_bias", "boundary_observed_monthly", "boundary_observed_hourly"):
        path = prepared / f"{name}.csv"
        data[name] = read(path) if path.exists() else pd.DataFrame()
    adaptive_test_path = output_dir / "models" / "quote_adaptive_test_predictions.csv"
    if uses_adaptive_prior(metrics) and adaptive_test_path.exists():
        data["quote_adaptive_test_predictions"] = read(adaptive_test_path)
    adaptive_oof_path = output_dir / "models" / "quote_adaptive_forward_errors.csv"
    if uses_adaptive_prior(metrics) and adaptive_oof_path.exists():
        data["quote_adaptive_forward_errors"] = read(adaptive_oof_path)
    catboost_test_path = output_dir / "models" / "quote_catboost_test_predictions.csv"
    if family == "catboost" and catboost_test_path.exists():
        data["quote_catboost_test_predictions"] = read(catboost_test_path)
    return data, generated, config, metrics, sources


def verify_saved_results(data: dict, generated: dict, config: dict) -> dict:
    """重新验证导出CSV，并核对NPZ、日级分位与逐曲线摘要。"""
    checks = validate_scenarios(generated["boundaries"], generated["bids"],
                                generated["scores"], generated["manifest"],
                                len(data["units"]), config["quote_selection"])
    boundaries, scores, manifest = (generated[key] for key in ("boundaries", "scores", "manifest"))
    checks["historical_quantiles_match"] = bool(np.allclose(
        generated["quantiles"].relative_error,
        np.quantile(data["errors"], ERROR_QUANTILES), rtol=0, atol=1e-10))
    checks["arrays_have_expected_shapes"] = (
        generated["rt"].shape == (5, 24, 4)
        and generated["quote_grids"].shape == (15, len(data["units"]), config["grid_size"]))
    checks["csv_arrays_boundary_match"] = checks["csv_arrays_quote_area_match"] = True
    for index, boundary_id in enumerate(sorted(boundaries.boundary_id.unique())):
        group = boundaries.loc[boundaries.boundary_id.eq(boundary_id)].sort_values("hour")
        prefix = "scenario" if "scenario_load_mw" in group else "real_time"
        matrix = group[[f"{prefix}_{name}_mw" for name in COMPONENTS]].to_numpy()
        checks["csv_arrays_boundary_match"] &= bool(np.allclose(matrix, generated["rt"][index], rtol=0, atol=1e-7))
    if generated["audit"].get("boundary_output_mode") == "day_ahead_centered":
        weights = np.asarray(generated["audit"]["boundary_group_weights"], float)
        scenario = generated["scenario"]
        checks["analysis_npz_scenario_legacy_alias_match"] = bool(np.allclose(
            scenario, generated["rt"], rtol=0, atol=1e-9))
        checks["analysis_npz_weights_match_csv_and_audit"] = bool(
            np.allclose(generated["boundary_weights"], weights, rtol=0, atol=1e-12)
            and np.allclose(boundaries.groupby("boundary_id", sort=True).boundary_weight.first(),
                            weights, rtol=0, atol=1e-12))
        checks["analysis_weighted_center_equals_input_da"] = bool(np.allclose(
            np.einsum("g,ghc->hc", weights, scenario), data["reference_da"], rtol=0, atol=1e-7))
        checks["analysis_canonical_space_matches_legacy_alias"] = bool(np.allclose(
            boundaries.scenario_space_mw, boundaries.real_time_space_mw, rtol=0, atol=1e-9))
    for index, scenario_id in enumerate(manifest.scenario_id):
        group = scores.loc[scores.scenario_id.eq(scenario_id)].set_index("unit_id").reindex(data["units"].unit_id)
        checks["csv_arrays_quote_area_match"] &= bool(np.allclose(
            group.weighted_offer_price, generated["quote_grids"][index].mean(axis=1), rtol=0, atol=1e-7))
    if not all(checks.values()):
        raise AssertionError(f"已保存结果核验失败：{[name for name, passed in checks.items() if not passed]}")
    return checks


def day_ahead_fit_analysis(data: dict, generated: dict) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """从保存结果衡量日前贴合幅度与形态；这些指标不是未知实测的预测误差。"""
    da = np.asarray(data["reference_da"], float)
    scenarios = np.asarray(generated.get("scenario", generated["rt"]), float)
    weights = np.asarray(generated["audit"].get("boundary_group_weights", np.ones(5) / 5), float)
    labels = sorted(generated["boundaries"].boundary_id.unique())
    center = np.einsum("g,ghc->hc", weights, scenarios)
    rows, centers = [], []
    for component, name in enumerate(COMPONENTS):
        base = da[:, component]
        for group, label in enumerate(labels):
            curve = scenarios[group, :, component]
            difference = curve - base
            positive = np.abs(base) > 1e-6
            relative = np.full(24, np.nan)
            relative[positive] = 100 * difference[positive] / np.abs(base[positive])
            shape = float(np.corrcoef(base, curve)[0, 1]) if base.std() > 1e-9 and curve.std() > 1e-9 else np.nan
            rows.append({"boundary_id": label, "component": name, "boundary_weight": weights[group],
                         "day_ahead_mean_mw": base.mean(), "scenario_mean_mw": curve.mean(),
                         "mean_abs_deviation_mw": np.abs(difference).mean(),
                         "max_abs_deviation_mw": np.abs(difference).max(),
                         "max_abs_relative_deviation_pct": np.abs(relative[positive]).max() if positive.any() else np.nan,
                         "shape_correlation": shape,
                         "ramp_change_mae_mw": np.abs(np.diff(curve) - np.diff(base)).mean(),
                         "hour12_day_ahead_mw": base[11], "hour12_scenario_mw": curve[11],
                         "hour12_difference_mw": difference[11], "hour12_difference_pct": relative[11],
                         "zero_day_ahead_hours": int((~positive).sum())})
        centers.append({"component": name, "center_max_abs_difference_mw": float(np.abs(center[:, component] - base).max()),
                        "center_mean_abs_difference_mw": float(np.abs(center[:, component] - base).mean())})
    table = pd.DataFrame(rows)
    summary = {"boundary_output_mode": generated["audit"].get("boundary_output_mode", "legacy"),
               "boundary_group_weights": weights.tolist(),
               "weighted_center_max_abs_difference_mw": float(np.abs(center - da).max()),
               "load_max_abs_relative_deviation_pct": float(table.loc[table.component.eq("load"), "max_abs_relative_deviation_pct"].max()),
               "load_minimum_shape_correlation": float(table.loc[table.component.eq("load"), "shape_correlation"].min()),
               "meaning": "输入日前与生成场景之间的幅度、形态和定义约束检查，不是相对仿真日实测的预测准确度。"}
    return table, pd.DataFrame(centers), summary


def boundary_analysis(generated: dict) -> pd.DataFrame:
    """各误差水平的空间变化分解，量纲统一为日均MW。"""
    projections = {row["boundary_id"]: row for row in generated["audit"].get(
        "boundary_diagnostics", generated["audit"].get("boundary_projection", []))}
    rows = []
    for boundary_id, group in generated["boundaries"].groupby("boundary_id", sort=True):
        da = group.day_ahead_space_mw
        rt = group["scenario_space_mw"] if "scenario_space_mw" in group else group.real_time_space_mw
        row = {"boundary_id": boundary_id, "error_quantile": group.error_quantile.iloc[0],
               "historical_quantile_error": group.get("historical_quantile_error", group.get("target_relative_error")).iloc[0],
               "recomputed_relative_error": float(rt.sum() / da.sum() - 1),
               "da_space_mean_mw": da.mean(), "rt_space_mean_mw": rt.mean(),
               "space_mean_change_mw": rt.mean() - da.mean(),
               "rt_space_min_mw": rt.min(), "rt_space_max_mw": rt.max(),
               "negative_space_hours": int(rt.lt(0).sum()),
               "negative_space_energy_mwh": float((-rt.clip(upper=0)).sum())}
        row["scenario_space_mean_mw"] = rt.mean()
        row["boundary_output_mode"] = group.boundary_output_mode.iloc[0] if "boundary_output_mode" in group else "legacy"
        row["boundary_weight"] = group.boundary_weight.iloc[0] if "boundary_weight" in group else np.nan
        for component, sign in zip(COMPONENTS, (1., -1., -1., -1.)):
            before, after = group[f"day_ahead_{component}_mw"].mean(), group[f"real_time_{component}_mw"].mean()
            row[f"da_{component}_mean_mw"] = before
            row[f"rt_{component}_mean_mw"] = after
            row[f"scenario_{component}_mean_mw"] = after
            row[f"{component}_contribution_mw"] = sign * (after - before)
        initial = np.array([group[f"initial_{component}_mw"] for component in COMPONENTS]).T if all(
            f"initial_{component}_mw" in group for component in COMPONENTS) else None
        if initial is None and "rt_initial" in generated:
            initial = generated["rt_initial"][len(rows)]
        if initial is not None:
            row["initial_relative_error"] = float(competitive_space(initial).sum() / da.sum() - 1)
            row["initial_space_mean_mw"] = float(competitive_space(initial).mean())
            row["adjustment_rmse_mw"] = float(np.sqrt(np.mean((initial[:, :3] - group[
                [f"real_time_{component}_mw" for component in COMPONENTS[:3]]].to_numpy()) ** 2)))
            for index, component in enumerate(COMPONENTS):
                row[f"initial_{component}_mean_mw"] = float(initial[:, index].mean())
        for field in ("error_interval_lower", "error_interval_upper", "interval_lower", "interval_upper",
                      "initial_relative_error", "generated_relative_error", "generated_error_in_interval",
                      "nonnegative_clip_rmse_mw", "nonnegative_clip_max_abs_mw", "adjustment_rmse_mw"):
            if field in group:
                row[field] = group[field].iloc[0]
            elif field in projections.get(boundary_id, {}):
                row[field] = projections[boundary_id][field]
        rows.append(row)
    return pd.DataFrame(rows)


def _crossing(low: pd.DataFrame, high: pd.DataFrame) -> dict:
    """在两条导出曲线共有的绝对MW范围精确比较，未申报区间不外推。"""
    low, high = low.sort_values("step_index"), high.sort_values("step_index")
    start = max(low.step_start_mw.iloc[0], high.step_start_mw.iloc[0])
    end = min(low.step_end_mw.iloc[-1], high.step_end_mw.iloc[-1])
    if end <= start:
        return {"common_range_mw": 0., "has_local_crossing": False,
                "high_below_low_capacity_fraction": np.nan,
                "local_high_minus_low_min_price": np.nan, "local_high_minus_low_max_price": np.nan}
    edges = np.unique(np.r_[start, end, low.step_end_mw, high.step_end_mw])
    edges = edges[(edges >= start) & (edges <= end)]
    midpoints, widths = (edges[:-1] + edges[1:]) / 2, np.diff(edges)
    sample = lambda curve: curve.step_price.to_numpy()[np.searchsorted(curve.step_end_mw.to_numpy(), midpoints)]
    difference = sample(high) - sample(low)
    return {"common_range_mw": float(end - start),
            "has_local_crossing": bool((difference < -1e-7).any() and (difference > 1e-7).any()),
            "high_below_low_capacity_fraction": float(widths[difference < -1e-7].sum() / (end - start)),
            "local_high_minus_low_min_price": float(difference.min()),
            "local_high_minus_low_max_price": float(difference.max())}


def quote_analysis(generated: dict) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """分开比较报价等级差异与误差条件响应，避免混淆两条场景轴。"""
    scores, bids = generated["scores"], generated["bids"]
    names = scores.drop_duplicates("unit_id").set_index("unit_id").unit_name
    levels = scores.pivot(index=["boundary_id", "unit_id"], columns="quote_level", values="weighted_offer_price").reset_index()
    levels.columns.name = None
    levels["unit_name"] = levels.unit_id.map(names)
    levels["high_minus_low_price"] = levels.high - levels.low
    levels["medium_minus_low_price"] = levels.medium - levels.low
    levels["high_minus_medium_price"] = levels.high - levels.medium
    curves = {key: group for key, group in bids.groupby(["boundary_id", "unit_id", "quote_level"], sort=False)}
    crossing = []
    for row in levels.itertuples(index=False):
        crossing.append({"boundary_id": row.boundary_id, "unit_id": row.unit_id, "unit_name": row.unit_name,
                         **_crossing(curves[(row.boundary_id, row.unit_id, "low")],
                                     curves[(row.boundary_id, row.unit_id, "high")])})
    responses = []
    for (unit_id, level), group in scores.groupby(["unit_id", "quote_level"]):
        group = group.set_index("boundary_id").sort_index()
        values = group.weighted_offer_price
        responses.append({"unit_id": unit_id, "unit_name": names[unit_id], "quote_level": level,
                          **{f"{key}_weighted_price": values[key] for key in values.index},
                          "E95_minus_E05_price": float(values["E95"] - values["E05"]),
                          "five_error_level_price_range": float(values.max() - values.min()),
                          "monotonically_increasing_with_error": bool((np.diff(values) >= -1e-7).all()),
                          "monotonically_decreasing_with_error": bool((np.diff(values) <= 1e-7).all())})
    return levels, pd.DataFrame(crossing), pd.DataFrame(responses)


def quote_flatness_audit(data: dict, generated: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """逐曲线区分模型格网与导出阶梯的平坦程度，不把多段同价误称形状准确。"""
    scores = generated["scores"].set_index(["scenario_id", "unit_id"])
    segments = {key: group for key, group in generated["bids"].groupby(
        ["scenario_id", "unit_id"], sort=False)}
    rows = []
    for scenario_index, scenario_id in enumerate(generated["manifest"].scenario_id):
        for unit_index, unit_id in enumerate(data["units"].unit_id):
            curve = generated["quote_grids"][scenario_index, unit_index]
            metadata = scores.loc[(scenario_id, unit_id)]
            exported = segments[(scenario_id, unit_id)].step_price.to_numpy(float)
            grid_flat, exported_flat = np.ptp(curve) <= 1e-7, np.ptp(exported) <= 1e-7
            raw_span = float(metadata.get("raw_shape_span_price", np.nan))
            bound_flat = bool(metadata.get("flat_due_to_price_bound", False))
            cause = "not_flat"
            if grid_flat:
                cause = ("learned_or_anchor_shape_flat" if np.isfinite(raw_span) and raw_span <= 1e-7
                         else "mean_at_price_bound" if bound_flat else "other_or_unavailable_shape_diagnostic")
            elif exported_flat:
                cause = "segmentation"
            rows.append({"scenario_id": scenario_id, "boundary_id": metadata.boundary_id,
                         "quote_level": metadata.quote_level, "unit_id": unit_id,
                         "unit_name": metadata.unit_name,
                         "grid_price_range": float(np.ptp(curve)),
                         "exported_price_range": float(np.ptp(exported)),
                         "grid_is_flat": bool(np.ptp(curve) <= 1e-7),
                         "exported_is_flat": bool(np.ptp(exported) <= 1e-7),
                         "grid_is_near_flat_1yuan": bool(np.ptp(curve) <= 1.),
                         "exported_is_near_flat_1yuan": bool(np.ptp(exported) <= 1.),
                         "flat_created_by_segmentation": bool(np.ptp(curve) > 1e-7 and np.ptp(exported) <= 1e-7),
                         "minimum_grid_increment": float(np.diff(curve).min()),
                         "target_offer_price": metadata.target_offer_price,
                         "raw_shape_span_price": raw_span,
                         "shape_scale": float(metadata.get("shape_scale", np.nan)),
                         "flat_due_to_price_bound": bound_flat,
                         "flat_cause": cause})
    detail = pd.DataFrame(rows)
    summary = detail.groupby("quote_level", sort=False).agg(
        n_curves=("unit_id", "size"), n_flat_grids=("grid_is_flat", "sum"),
        n_flat_exported=("exported_is_flat", "sum"),
        n_near_flat_grids_1yuan=("grid_is_near_flat_1yuan", "sum"),
        n_flat_created_by_segmentation=("flat_created_by_segmentation", "sum"),
        n_flat_due_to_price_bound=("flat_due_to_price_bound", "sum"),
        median_grid_price_range=("grid_price_range", "median"),
        minimum_grid_increment=("minimum_grid_increment", "min")).reset_index()
    return detail, summary


def horizon_analysis(metrics: dict) -> pd.DataFrame:
    """报告实际完成的历史信息间隔回测，不外推未评估的预测跨度。"""
    rows = []
    quotes = metrics.get("quotes", {})
    if isinstance(quotes.get("history_horizon_metrics"), list):
        return pd.DataFrame(quotes["history_horizon_metrics"])
    horizon = int(quotes.get("selection_horizon_days", 1))
    selected = quotes.get("selected_model", "")
    _, group = quote_point_test_metrics(metrics)
    baseline = quotes.get(f"latest_known_quote_gap_{horizon}d", {}).get("test", {}).get("all_test", {})
    if selected == "interval_supervised" and group and baseline:
        learned = group["curve_mw_weighted_mae_price"]
        persistence = baseline["curve_mw_weighted_mae_price"]
        return pd.DataFrame([{"history_gap_days": horizon, "n_test_bids": group["n_bids"],
                              "n_test_days": group["n_days"], "learned_curve_mae_price": learned,
                              "persistence_curve_mae_price": persistence,
                              "mae_improvement_vs_persistence_price": persistence - learned,
                              "learned_beats_persistence": learned < persistence}])
    for horizon, result in metrics.get("quotes", {}).get("recent_history_adjustment", {}).get("test_horizons", {}).items():
        group = result.get("all_test", {})
        baseline = metrics["quotes"].get(f"latest_known_quote_gap_{horizon}d", {}).get("test", {}).get("all_test", {})
        if not group or not baseline:
            continue
        learned, persistence = group["curve_mw_weighted_mae_price"], baseline["curve_mw_weighted_mae_price"]
        cutoff = result.get("information_cutoff", {})
        rows.append({"history_gap_days": int(horizon), "test_start": cutoff.get("test_first_date"),
                     "test_end": cutoff.get("test_last_date"), "n_test_bids": group["n_bids"],
                     "n_test_days": group["n_days"], "learned_curve_mae_price": learned,
                     "persistence_curve_mae_price": persistence,
                     "mae_improvement_vs_persistence_price": persistence - learned,
                     "learned_beats_persistence": learned < persistence})
    return pd.DataFrame(rows).sort_values("history_gap_days") if rows else pd.DataFrame()


def observed_boundary_diagnostics(data: dict) -> pd.DataFrame:
    """只用有原始实测的元素衡量DA/RT差异，插补值不充当诊断真值。"""
    if "da" not in data or "rt" not in data:
        return pd.DataFrame()
    da, rt = data["da"], data["rt"]
    observed = data.get("rt_observed_mask")
    if observed is None:
        observed = np.broadcast_to(~data["daily_imputed"][:, None, None], rt[:, :, :3].shape)
    rows = []
    for index, component in enumerate(COMPONENTS[:3]):
        keep = observed[:, :, index].astype(bool) & np.isfinite(da[:, :, index]) & np.isfinite(rt[:, :, index])
        before, after = da[:, :, index][keep], rt[:, :, index][keep]
        if not len(before):
            continue
        difference = after - before
        rows.append({"component": component, "observed_hours": len(before),
                     "day_ahead_mean_mw": float(before.mean()), "real_time_mean_mw": float(after.mean()),
                     "bias_mw": float(difference.mean()), "mae_mw": float(np.abs(difference).mean()),
                     "relative_mean_bias": float(after.mean() / before.mean() - 1),
                     "difference_p05_mw": float(np.quantile(difference, .05)),
                     "difference_p50_mw": float(np.quantile(difference, .5)),
                     "difference_p95_mw": float(np.quantile(difference, .95))})
    return pd.DataFrame(rows)


def missing_history_sensitivity(frame: pd.DataFrame, actual: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """固定参考日E50的推理敏感性；实际报价仅在推理完成后用于对照。"""
    if frame.empty:
        return frame.copy(), pd.DataFrame()
    detail = frame.copy()
    if not actual.empty:
        detail = detail.merge(actual[["unit_id", "score"]].rename(columns={"score": "actual_offer_price"}),
                              on="unit_id", how="left", validate="many_to_one")
        detail["absolute_mean_error_price"] = (detail.medium_offer_price - detail.actual_offer_price).abs()
        known = detail.actual_offer_price.notna()
        detail["actual_within_low_high"] = np.where(known,
            (detail.actual_offer_price >= detail.low_offer_price) & (detail.actual_offer_price <= detail.high_offer_price), np.nan)
    rows = []
    for mode, group in detail.groupby("history_mode", sort=False):
        row = {"history_mode": mode, "n_units": len(group),
               "median_history_age_days": float(group.loc[group.history_count.gt(0), "history_age_days"].median()),
               "n_cold_start_units": int(group.history_count.eq(0).sum()),
               "low_offer_mean_price": float(group.low_offer_price.mean()),
               "medium_offer_mean_price": float(group.medium_offer_price.mean()),
               "high_offer_mean_price": float(group.high_offer_price.mean()),
               "mean_abs_change_vs_full_history": float(group.medium_change_vs_full_history.abs().mean())}
        if "absolute_mean_error_price" in group:
            row.update(n_actual_units=int(group.actual_offer_price.notna().sum()),
                       reference_day_mean_mae_price=float(group.absolute_mean_error_price.mean()),
                       reference_day_actual_within_strategy_span=float(group.actual_within_low_high.mean()))
        rows.append(row)
    return detail, pd.DataFrame(rows)


def classify_actual_quotes(reference: pd.DataFrame, actual: pd.DataFrame) -> pd.DataFrame:
    """用生成前已冻结的原日前条件参考标记实际策略；只作事后解释。"""
    if reference.empty or actual.empty:
        return pd.DataFrame()
    required = {"unit_id", "reference_offer_price", "strategy_lower_threshold", "strategy_upper_threshold"}
    if not required.issubset(reference.columns):
        raise ValueError("实际策略事后分类缺少冻结条件参考字段")
    columns = [column for column in reference if column not in {"unit_name", "date"}]
    result = actual[["date", "unit_id", "unit_name", "score"]].rename(
        columns={"score": "actual_offer_price"}).merge(reference[columns], on="unit_id", validate="one_to_one")
    result["actual_relative_deviation_price"] = result.actual_offer_price - result.reference_offer_price
    # 同值归常规类，不能为制造三类把相同价格随意分到两边。
    result["actual_strategy"] = np.where(result.actual_offer_price < result.strategy_lower_threshold - 1e-8, "low",
                                        np.where(result.actual_offer_price > result.strategy_upper_threshold + 1e-8, "high", "medium"))
    result["classification_use"] = "posthoc_actual_label_only_not_generation_or_strategy_selection"
    result["reference_condition"] = "original_input_day_ahead_boundary"
    return result


def interval_metric_tables(metrics: dict) -> dict[str, pd.DataFrame]:
    """将逐区间的嵌套审计展开为CSV；具体模型指标原名完整保留。"""
    result = {}
    if metrics.get("interval_group_counts"):
        result["boundary_interval_group_counts"] = pd.DataFrame(metrics["interval_group_counts"])
    for section in ("boundary", "quotes"):
        for name in ("error_intervals", "evaluation_error_intervals", "interval_group_counts", "interval_models"):
            values = metrics.get(section, {}).get(name)
            if not values:
                continue
            if isinstance(values, dict):
                records = [{"model_group": key, **value} if isinstance(value, dict)
                           else {"model_group": key, "value": value} for key, value in values.items()]
            elif isinstance(values, list):
                records = values if isinstance(values[0], dict) else [{"value": value} for value in values]
            else:
                continue
            result[f"{section}_{name}"] = pd.json_normalize(records)
    return result


def quote_version_comparison(current_metrics: dict) -> pd.DataFrame:
    """读取本地归档的冻结回测，保留不同版本点预测语义，不据此改选模型。"""
    archives = TASK_DIR.parent / "archived"
    versions = []
    for name, relative, definition in (
        ("改造前schema4", "scenario_before_space_relative_20261105", "50%条件均价分位曲线"),
        ("中间类别限幅版（已弃用）", "scenario_space_relative_clipped_20261105", "相对常规类曲线"),
        ("中间静态位置先验版（已弃用）", "scenario_space_relative_static_prior_20261105", "相对常规类曲线"),
    ):
        path = archives / relative / "outputs/models/metrics.json"
        if path.exists():
            versions.append((name, definition, _read_json(path), str(path)))
    for key, folder, source in quote_backend_sources(current_metrics):
        name = QUOTE_BACKENDS[key][2]
        if key == "forest" and folder is None:
            name = "当前兼容近期位置先验版"
        versions.append((name, "相对常规类曲线", source,
                         str(folder / "models/metrics.json") if folder else "models/metrics.json"))
    rows = []
    for name, definition, metrics, source in versions:
        quotes = metrics.get("quotes", {})
        point_source, point = quote_point_test_metrics(metrics)
        matched = quotes.get("strategy_conditioned_test", {})
        baseline = quotes.get("latest_known_quote_gap_1d", {}).get("test", {}).get("all_test", {})
        split = metrics.get("split", {}).get("test", {})
        rows.append({"version": name, "model_family": quote_model_family(metrics), "point_definition": definition,
                     "test_start": split.get("start"), "test_end": split.get("end"),
                     "n_test_bids": point.get("n_bids"), "n_test_days": point.get("n_days"),
                     "point_curve_mw_weighted_mae_price": point.get("curve_mw_weighted_mae_price"),
                     "point_qmin_mae_mw": point.get("qmin_mae_mw"),
                     "point_qmax_mae_mw": point.get("qmax_mae_mw"),
                     "matched_class_curve_mw_weighted_mae_price": matched.get("matched_strategy_curve_mw_weighted_mae_price"),
                     "latest_baseline_curve_mw_weighted_mae_price": baseline.get("curve_mw_weighted_mae_price"),
                     "matched_class_use": "posthoc_actual_label_only" if matched else "not_defined",
                     "source_metrics_path": source, "point_metrics_key": point_source})
    return pd.DataFrame(rows)


def adaptive_prior_tables(metrics: dict, scores: pd.DataFrame, oof: pd.DataFrame | None = None) -> dict[str, pd.DataFrame]:
    """只整理落盘的先验消融与风险证据；不利用测试表现重新选择融合方式。"""
    evidence = metrics.get("quotes", {}).get("adaptive_prior", {})
    if not uses_adaptive_prior(metrics):
        return {}
    tables = {}
    comparison = pd.json_normalize(evidence.get("methods_comparison", []))
    if not comparison.empty:
        required = {"split", "mode", "horizon_days"}
        if not required.issubset(comparison):
            raise ValueError("自适应先验消融指标缺少split/mode/horizon_days。")
        if comparison.duplicated(["split", "mode", "horizon_days"]).any():
            raise ValueError("同一分区、融合方式、历史条件存在重复消融指标。")
        if not set(comparison["mode"]).issubset(FUSION_MODE_LABELS):
            raise ValueError("自适应先验包含未知融合方式。")
        comparison["fusion_label"] = comparison["mode"].map(FUSION_MODE_LABELS)
        comparison["history_condition"] = comparison.horizon_days.map(
            lambda value: "无运行时历史" if pd.isna(value) else f"h={int(value)}")
        tables["quote_adaptive_methods_comparison"] = comparison
    for key in ("validation_selection", "oof_audit", "settings", "risk_diagnostics"):
        value = evidence.get(key)
        if isinstance(value, list) and value:
            tables[f"quote_adaptive_{key}"] = pd.json_normalize(value)
        elif isinstance(value, dict) and value:
            tables[f"quote_adaptive_{key}"] = pd.json_normalize([value])
    stages = evidence.get("stages", {})
    if isinstance(stages, dict) and stages:
        tables["quote_adaptive_stages"] = pd.json_normalize([
            {"training_stage": name, **record} for name, record in stages.items()])
        if oof is not None and not oof.empty:
            unique = oof.drop_duplicates(["date", "unit_id"])
            support, error_summary = [], []
            previous_fit_end = stages.get("trainvalid", {}).get("fit_end", "")
            for name, record in stages.items():
                part = unique.loc[unique.date.le(str(record["fit_end"]))]
                support.append({"training_stage": name, "fit_end": record["fit_end"],
                    "risk_first_date": part.date.min(), "risk_last_date": part.date.max(),
                    "n_unique_risk_dates": int(part.date.nunique()), "n_unique_unit_days": len(part),
                    "n_risk_dates_after_trainvalid_end": int(part.loc[part.date.gt(previous_fit_end), "date"].nunique())})
                if {"horizon", "e_ml", "e_prior"}.issubset(oof):
                    stage_rows = oof.loc[oof.date.le(str(record["fit_end"]))]
                    for horizon, errors in stage_rows.groupby("horizon", dropna=False, sort=False):
                        ml, prior = errors.e_ml.to_numpy(float), errors.e_prior.to_numpy(float)
                        if not np.isfinite(np.column_stack((ml, prior))).all():
                            raise ValueError("OOF风险校准记录含非有限误差。")
                        correlation = float(np.corrcoef(ml, prior)[0, 1]) if ml.std() > 0 and prior.std() > 0 else np.nan
                        error_summary.append({"training_stage": name, "horizon": horizon,
                            "n_unit_days": len(errors), "n_dates": int(errors.date.nunique()),
                            "ml_mse_u2": float(np.mean(ml**2)), "prior_mse_u2": float(np.mean(prior**2)),
                            "cross_second_moment_u2": float(np.mean(ml*prior)),
                            "ml_bias_u": float(ml.mean()), "prior_bias_u": float(prior.mean()),
                            "error_correlation": correlation})
            tables["quote_adaptive_risk_time_support"] = pd.DataFrame(support)
            if error_summary:
                tables["quote_adaptive_oof_error_summary"] = pd.DataFrame(error_summary)
    columns = [name for name in scores if name.startswith(("position_", "prior_", "risk_", "adaptive_", "hierarchical_"))]
    if columns:
        identifiers = [name for name in ("scenario_id", "boundary_id", "unit_id", "unit_name", "quote_level",
            "history_age_days", "history_count", "cold_start", "strategy_training_observations",
            "strategy_support_weight", "strategy_position", "strategy_position_model", "strategy_position_prior",
            "strategy_position_prior_source") if name in scores]
        tables["quote_adaptive_prior_detail"] = scores[list(dict.fromkeys(identifiers + columns))].copy()
        numeric = [name for name in columns if pd.api.types.is_numeric_dtype(scores[name])]
        if numeric:
            summaries = []
            for level, frame in scores.groupby("quote_level", sort=False):
                for name in numeric:
                    values = frame[name].dropna()
                    summaries.append({"quote_level": level, "diagnostic": name,
                        "n_nonmissing": len(values), "mean": values.mean(), "minimum": values.min(),
                        "median": values.median(), "p95": values.quantile(.95), "maximum": values.max()})
            tables["quote_adaptive_prior_summary"] = pd.DataFrame(summaries)
    return tables


def adaptive_prior_figures(metrics: dict, tables: dict, output_dir: Path) -> list[str]:
    """验证/留出消融分开绘制；横轴缺报条件不当作新增独立样本。"""
    comparison = tables.get("quote_adaptive_methods_comparison", pd.DataFrame())
    target = "matched_strategy_curve_mw_weighted_mae_price"
    if comparison.empty or target not in comparison:
        return []
    import matplotlib.pyplot as plt
    with plt.rc_context({"font.sans-serif": ["Microsoft YaHei", "SimHei", "DejaVu Sans"],
                         "axes.unicode_minus": False}):
        fig, axes = plt.subplots(1, 2, figsize=(14, 5.5))
        for ax, split, title in zip(axes, ("validation", "test"), ("验证集（用于选型）", "固定历史留出（已用于开发）")):
            part = comparison.loc[comparison.split.eq(split)]
            for mode, label in FUSION_MODE_LABELS.items():
                rows = part.loc[part["mode"].eq(mode)].copy()
                if rows.empty:
                    continue
                rows["position"] = rows.horizon_days.map({1.: 0, 2.: 1, 4.: 2, 8.: 3}).fillna(4)
                rows = rows.sort_values("position")
                ax.plot(rows.position, rows[target], marker="o", label=label)
            ax.set(title=title, xlabel="可见历史条件", ylabel="实际类匹配曲线MAE（元/MWh）")
            ax.set_xticks(range(5), ["h=1", "h=2", "h=4", "h=8", "无历史"])
            ax.grid(alpha=.25)
        handles, labels = axes[0].get_legend_handles_labels()
        if not handles:
            handles, labels = axes[1].get_legend_handles_labels()
        fig.legend(handles, labels, loc="lower center", ncol=2, bbox_to_anchor=(.5, .01), frameon=False)
        fig.suptitle("先验与融合消融：给定历史误差条件（含插补）与事后策略类的恢复诊断", fontsize=13)
        fig.tight_layout(rect=(0., .14, 1., .94))
        filename = "adaptive_prior_ablation.png"
        fig.savefig(output_dir / "figures" / filename, dpi=160, bbox_inches="tight")
        plt.close(fig)
    return [filename]


def quote_backend_figures(tables: dict, output_dir: Path) -> list[str]:
    """同窗口缺报对照；指标使用事后实际类，不能解释为事前精度。"""
    comparison = tables.get("quote_backend_history_comparison", pd.DataFrame())
    target = "matched_strategy_curve_mw_weighted_mae_price"
    if comparison.empty or target not in comparison:
        return []
    selected = comparison.loc[comparison["mode"].isin(["relative_strategy", "no_history_strategy"])].copy()
    if selected.model_family.nunique() < 2:
        return []
    import matplotlib.pyplot as plt
    with plt.rc_context({"font.sans-serif": ["Microsoft YaHei", "SimHei", "DejaVu Sans"], "axes.unicode_minus": False}):
        fig, ax = plt.subplots(figsize=(10.5, 5.8))
        for label, rows in selected.groupby("model_family", sort=False):
            rows = rows.copy()
            rows["position"] = rows.horizon_days.map({1.: 0, 2.: 1, 4.: 2, 8.: 3}).fillna(4)
            if rows.position.duplicated().any():
                raise ValueError("生成器缺报对照在同一历史条件存在重复指标。")
            rows = rows.sort_values("position")
            ax.plot(rows.position, rows[target], marker="o", label=label)
        ax.set(xlabel="可见历史条件", ylabel="实际类匹配曲线MAE（元/MWh）")
        ax.set_xticks(range(5), ["h=1", "h=2", "h=4", "h=8", "无历史"])
        ax.grid(alpha=.25)
        fig.suptitle("生成流程对照：历史误差条件（含插补）＋事后策略类\n固定历史留出已用于多次开发，非事前报价准确率", fontsize=12)
        fig.legend(*ax.get_legend_handles_labels(), loc="lower center", ncol=2, frameon=False)
        fig.tight_layout(rect=(0., .12, 1., .9))
        filename = "quote_backend_history_comparison.png"
        fig.savefig(output_dir / "figures" / filename, dpi=160, bbox_inches="tight")
        plt.close(fig)
    return [filename]


def adaptive_prediction_analysis(frame: pd.DataFrame, metrics: dict) -> dict[str, pd.DataFrame]:
    """在同一机组日配对误差，并检视冻结风险与外层真实误差的关系。"""
    if frame.empty or not uses_adaptive_prior(metrics):
        return {}
    selected = metrics["quotes"]["adaptive_prior"]["selected_fusion_mode"]
    keys = ["date", "unit_id", "horizon_days"]
    if frame.duplicated([*keys, "mode"]).any():
        raise ValueError("自适应逐条回测存在重复机组日/历史条件/方式。")
    current, legacy = frame.loc[frame["mode"].eq(selected)], frame.loc[frame["mode"].eq("legacy_fixed")]
    paired = current.merge(legacy, on=keys, how="outer", suffixes=("_new", "_old"), validate="one_to_one", indicator=True)
    if not paired._merge.eq("both").all():
        raise ValueError("新版与原版的逐条测试样本不一致，不能直接计算成对改善。")
    for name in ("actual_width_mw", "actual_position", "domain_lower", "domain_upper"):
        if not np.allclose(paired[name+"_new"], paired[name+"_old"], rtol=0, atol=1e-10, equal_nan=True):
            raise ValueError(f"先验消融的实际标签或条件不一致：{name}")
    if not paired.actual_strategy_index_new.eq(paired.actual_strategy_index_old).all():
        raise ValueError("先验消融改变了实际策略标签，不能直接配对。")
    daily_rows = []
    for (horizon, date), part in paired.groupby(["horizon_days", "date"], dropna=False, sort=True):
        weight = part.actual_width_mw_new.to_numpy(float)
        old = float(np.average(part.matched_curve_mae_price_old, weights=weight))
        new = float(np.average(part.matched_curve_mae_price_new, weights=weight))
        daily_rows.append({"horizon_days": horizon, "date": date, "n_bids": len(part),
            "actual_width_sum_mw": float(weight.sum()), "legacy_matched_curve_mae_price": old,
            "selected_matched_curve_mae_price": new, "selected_minus_legacy_price": new-old,
            "legacy_score_bias_price": float(part.signed_score_error_old.mean()),
            "selected_score_bias_price": float(part.signed_score_error_new.mean())})
    daily = pd.DataFrame(daily_rows)
    summary = []
    for horizon, part in daily.groupby("horizon_days", dropna=False, sort=True):
        summary.append({"horizon_days": horizon, "n_days": len(part), "n_bids": int(part.n_bids.sum()),
            "days_improved": int(part.selected_minus_legacy_price.lt(-1e-8).sum()),
            "days_worsened": int(part.selected_minus_legacy_price.gt(1e-8).sum()),
            "days_tied": int(part.selected_minus_legacy_price.abs().le(1e-8).sum()),
            "mean_daily_delta_price": float(part.selected_minus_legacy_price.mean()),
            "pooled_delta_price": float(np.average(part.selected_minus_legacy_price, weights=part.actual_width_sum_mw)),
            "p10_daily_delta_price": float(part.selected_minus_legacy_price.quantile(.10)),
            "p90_daily_delta_price": float(part.selected_minus_legacy_price.quantile(.90))})
    result = {"quote_adaptive_paired_daily": daily, "quote_adaptive_paired_summary": pd.DataFrame(summary)}
    component_rows = []
    for (horizon, mode), part in frame.groupby(["horizon_days", "mode"], dropna=False, sort=True):
        width = part.domain_upper-part.domain_lower
        actual = part.actual_offer_price
        model_score = part.domain_lower+part.model_position*width
        prior_score = part.domain_lower+part.prior_position*width
        component_rows.append({"horizon_days": horizon, "mode": mode, "n_bids": len(part),
            "raw_model_score_mae_price": float((model_score-actual).abs().mean()),
            "prior_score_mae_price": float((prior_score-actual).abs().mean()),
            "fused_score_mae_price": float(part.score_error.mean()),
            "fused_score_bias_price": float(part.signed_score_error.mean()),
            "mean_position_model_weight": float(part.position_model_weight.mean())})
    result["quote_adaptive_position_components"] = pd.DataFrame(component_rows)
    risk_columns = ["risk_ml_mse", "risk_prior_mse", "risk_cross", "actual_position", "applied_position"]
    if set(risk_columns).issubset(current):
        valid = current.loc[np.isfinite(current[risk_columns]).all(axis=1)].copy()
        if not valid.empty:
            a = valid.position_model_weight
            valid["estimated_position_mse"] = a*a*valid.risk_ml_mse + (1-a)**2*valid.risk_prior_mse + 2*a*(1-a)*valid.risk_cross
            if valid.estimated_position_mse.lt(-1e-10).any():
                raise ValueError("导出二阶矩构成负的组合预测风险。")
            valid["estimated_position_mse"] = valid.estimated_position_mse.clip(lower=0.)
            valid["observed_position_squared_error"] = (valid.applied_position-valid.actual_position)**2
            rows = []
            for (horizon, strategy), part in valid.groupby(["horizon_days", "strategy"], dropna=False, sort=True):
                rows.append({"horizon_days": horizon, "strategy": strategy, "n_bids": len(part),
                    "n_days": int(part.date.nunique()), "estimated_position_mse": float(part.estimated_position_mse.mean()),
                    "observed_position_mse": float(part.observed_position_squared_error.mean()),
                    "position_bias": float((part.applied_position-part.actual_position).mean()),
                    "mean_model_weight": float(part.position_model_weight.mean()),
                    # 3650是原状态的无历史占位值，不是实际报价年龄；一年窗口内不会有这种真实年龄。
                    "n_visible_history_rows": int(part.history_age_days.lt(3650).sum()),
                    "mean_history_age_days": float(part.loc[part.history_age_days.lt(3650), "history_age_days"].mean())})
            result["quote_adaptive_risk_realization"] = pd.DataFrame(rows)
    return result


def catboost_prediction_analysis(frame: pd.DataFrame, metrics: dict) -> dict[str, pd.DataFrame]:
    """仅由逐条冻结预测重算实际类形状、水平及申报范围诊断。"""
    if frame.empty:
        return {}
    keys = ["date", "unit_id", "horizon_days"]
    numeric = ["actual_width_mw", "matched_curve_mae_price", "matched_centered_shape_mae_price",
               "score_error", "signed_score_error", "qmin_error_mw", "qmax_error_mw"]
    if not set(keys + numeric + ["strategy", "model_family"]).issubset(frame):
        raise ValueError("CatBoost逐条预测缺少报价误差或配对样本字段。")
    if frame.duplicated(keys).any() or not frame.model_family.eq("catboost").all():
        raise ValueError("CatBoost逐条预测重复或混入其他模型。")
    if not np.isfinite(frame[numeric].to_numpy(float)).all() or frame.actual_width_mw.le(0).any():
        raise ValueError("CatBoost逐条预测包含非有限误差或无效实际申报宽度。")
    identities, rows, class_rows = None, [], []

    def summarize(part: pd.DataFrame, horizon: float) -> dict:
        return {"horizon_days": horizon, "n_bids": len(part), "n_days": int(part.date.nunique()),
                "matched_curve_mae_price": float(part.matched_curve_mae_price.mean()),
                "matched_curve_mw_weighted_mae_price": float(np.average(part.matched_curve_mae_price, weights=part.actual_width_mw)),
                "matched_centered_shape_mae_price": float(part.matched_centered_shape_mae_price.mean()),
                "matched_centered_shape_mw_weighted_mae_price": float(np.average(part.matched_centered_shape_mae_price, weights=part.actual_width_mw)),
                "matched_score_mae_price": float(part.score_error.mean()),
                "matched_score_mw_weighted_mae_price": float(np.average(part.score_error, weights=part.actual_width_mw)),
                "matched_score_bias_price": float(part.signed_score_error.mean()),
                "matched_qmin_mae_mw": float(part.qmin_error_mw.mean()),
                "matched_qmax_mae_mw": float(part.qmax_error_mw.mean())}

    history_metrics = pd.DataFrame(metrics.get("quotes", {}).get("history_horizon_metrics", []))
    for horizon, part in frame.groupby("horizon_days", dropna=False, sort=True):
        current_ids = set(map(tuple, part[["date", "unit_id"]].to_numpy()))
        if identities is None:
            identities = current_ids
        elif identities != current_ids:
            raise ValueError("CatBoost各历史间隔的机组日集合不同，不能当作配对缺报比较。")
        row = summarize(part, horizon)
        reference = history_metrics.loc[history_metrics["mode"].isin(["relative_strategy", "no_history_strategy"])
            & (history_metrics.horizon_days.isna() if pd.isna(horizon) else history_metrics.horizon_days.eq(horizon))]
        if len(reference) != 1:
            raise ValueError("CatBoost逐条预测缺少唯一对应的冻结历史指标。")
        expected = reference.iloc[0]
        if len(part) != expected.n_bids or not np.isclose(row["matched_curve_mw_weighted_mae_price"],
                expected.matched_strategy_curve_mw_weighted_mae_price, rtol=1e-9, atol=1e-8):
            raise ValueError("CatBoost逐条曲线误差与冻结指标不一致。")
        if not np.isclose(row["matched_score_mae_price"], expected.matched_strategy_score_mae_price, rtol=1e-9, atol=1e-8):
            raise ValueError("CatBoost逐条均价误差与冻结指标不一致。")
        rows.append(row)
        for strategy, class_part in part.groupby("strategy", sort=False):
            class_rows.append({"strategy": strategy, **summarize(class_part, horizon)})
    return {"quote_catboost_matched_components": pd.DataFrame(rows),
            "quote_catboost_matched_components_by_class": pd.DataFrame(class_rows)}


def quote_backend_comparison(data: dict, generated: dict, metrics: dict,
                             tables: dict) -> dict[str, pd.DataFrame]:
    """只读各实验证据，按相同测试窗口、历史条件和运行日分别比较。"""
    if quote_backend_key(metrics) == "forest":
        return {}
    sources = quote_backend_sources(metrics)
    _, current_point = quote_point_test_metrics(metrics)
    current_split = metrics.get("split", {}).get("test", {})
    result, matched_sources, audit = {}, [], []
    for key, folder, source_metrics in sources:
        label = QUOTE_BACKENDS[key][0]
        _, point = quote_point_test_metrics(source_metrics)
        split = source_metrics.get("split", {}).get("test", {})
        same_window = (all(split.get(name) == current_split.get(name) for name in ("start", "end", "n_days"))
                       and point.get("n_bids") == current_point.get("n_bids"))
        audit.append({"model_family": label, "test_start": split.get("start"), "test_end": split.get("end"),
                      "n_test_days": split.get("n_days"), "n_test_bids": point.get("n_bids"),
                      "same_test_window_and_counts": same_window,
                      "position_prior_policy": source_metrics.get("quotes", {}).get("position_prior_policy"),
                      "source_metrics_path": str(folder / "models/metrics.json") if folder else "models/metrics.json"})
        if same_window:
            matched_sources.append((key, folder, source_metrics))
    result["quote_backend_comparison_audit"] = pd.DataFrame(audit)
    for source, destination in (("history_horizon_metrics", "quote_backend_history_comparison"),
                                ("per_unit_test", "quote_backend_unit_comparison")):
        frames = []
        for key, _, source_metrics in matched_sources:
            frame = pd.json_normalize(source_metrics.get("quotes", {}).get(source, []))
            if not frame.empty:
                frame.insert(0, "model_family", QUOTE_BACKENDS[key][0])
                frames.append(frame)
        if frames:
            result[destination] = pd.concat(frames, ignore_index=True)
    # 运行日结构与历史测试分开；只对照同一天，不能把不同日前输入造成的变化当算法效果。
    frames_by_name = {}
    for key, folder, _ in matched_sources:
        family = QUOTE_BACKENDS[key][0]
        if folder is None:
            scores, source_tables = generated["scores"], tables
        else:
            config_path = folder / "effective_config.json"
            if not config_path.exists():
                continue
            if str(_read_json(config_path).get("reference_date")) != data["reference_date"]:
                folder = TASK_DIR / (QUOTE_BACKENDS[key][1] + "_inference_" + data["reference_date"].replace("-", ""))
                config_path = folder / "effective_config.json"
            score_path = folder / "scenarios/unit_quote_summary.csv"
            if (not config_path.exists() or not score_path.exists()
                    or str(_read_json(config_path).get("reference_date")) != data["reference_date"]):
                continue
            scores = pd.read_csv(score_path, encoding="utf-8-sig", low_memory=False)
            source_tables = None
        def existing(name: str) -> pd.DataFrame:
            if source_tables is not None:
                return source_tables.get(name, pd.DataFrame()).copy()
            path = folder / "analysis" / f"{name}.csv"
            return pd.read_csv(path, encoding="utf-8-sig", low_memory=False) if path.exists() else pd.DataFrame()

        def collect(name: str, frame: pd.DataFrame) -> None:
            if not frame.empty:
                frame.insert(0, "model_family", family)
                frame.insert(1, "reference_date", data["reference_date"])
                frames_by_name.setdefault(name, []).append(frame)

        flat = existing("quote_flatness_summary")
        segments = scores.groupby("quote_level", sort=False).agg(
            n_segment_exceedances=("within_fit_tolerance", lambda value: int((~value.astype(bool)).sum())),
            segment_rmse_median_price=("grid_fit_rmse_price", "median"),
            segment_rmse_p95_price=("grid_fit_rmse_price", lambda value: float(value.quantile(.95))),
            segment_rmse_max_price=("grid_fit_rmse_price", "max"),
            shape_constraint_rmse_mean_price=("shape_projection_rmse_price", "mean")).reset_index()
        if not flat.empty:
            collect("quote_backend_generated_shape_comparison", flat.merge(segments, on="quote_level", validate="one_to_one"))
        response = existing("unit_error_condition_response")
        if not response.empty:
            response = response.groupby("quote_level", sort=False).agg(
                n_units=("unit_id", "size"),
                median_five_boundary_mean_range_price=("five_error_level_price_range", "median"),
                max_five_boundary_mean_range_price=("five_error_level_price_range", "max"),
                n_boundary_insensitive=("five_error_level_price_range", lambda value: int(value.le(1e-7).sum()))).reset_index()
            collect("quote_backend_condition_response_comparison", response)
        position_columns = {"strategy_position", "strategy_position_model", "strategy_support_weight"}
        if position_columns.issubset(scores.columns):
            positions = scores.assign(
                position_abs_prior_effect=(scores.strategy_position-scores.strategy_position_model).abs(),
                price_abs_prior_effect=(scores.strategy_position-scores.strategy_position_model).abs()*
                                      (scores.strategy_domain_upper-scores.strategy_domain_lower),
                mean_position_model_weight=(scores.position_model_weight if "position_model_weight" in scores
                                            else scores.strategy_support_weight))
            position = positions.groupby("quote_level", sort=False).agg(
                raw_model_position_std=("strategy_position_model", "std"),
                final_position_std=("strategy_position", "std"),
                mean_abs_position_prior_effect=("position_abs_prior_effect", "mean"),
                mean_abs_price_prior_effect=("price_abs_prior_effect", "mean"),
                mean_position_model_weight=("mean_position_model_weight", "mean"),
                mean_shape_quantity_support_weight=("strategy_support_weight", "mean")).reset_index()
            collect("quote_backend_position_effect_comparison", position)
        collect("quote_backend_history_sensitivity_comparison", existing("quote_missing_history_summary"))
    for name, frames in frames_by_name.items():
        result[name] = pd.concat(frames, ignore_index=True)
    return result


def build_analysis(data: dict, generated: dict, config: dict, metrics: dict, checks: dict) -> tuple[dict, dict]:
    """集中建立全部分析表与机器可读结论，不改变原始生成结果。"""
    boundary = boundary_analysis(generated)
    spread, crossings, response = quote_analysis(generated)
    scores, hourly, manifest = (generated[key] for key in ("scores", "hourly", "manifest"))
    segment_distribution = scores.groupby(["scenario_id", "segment_count"]).size().rename("n_unit_curves").reset_index()
    exceed = scores.loc[~scores.within_fit_tolerance.astype(bool)].sort_values("grid_fit_rmse_price", ascending=False)
    stack = hourly.groupby("scenario_id").agg(
        shortage_hours=("shortage_above_offer_end_mw", lambda value: int(value.gt(1e-6).sum())),
        shortage_peak_mw=("shortage_above_offer_end_mw", "max"),
        shortage_energy_mwh=("shortage_above_offer_end_mw", "sum"),
        below_offer_start_hours=("space_below_offer_start_mw", lambda value: int(value.gt(1e-6).sum())),
        below_offer_start_peak_mw=("space_below_offer_start_mw", "max"),
        indicative_stack_price_min=("indicative_stack_price", "min"),
        indicative_stack_price_max=("indicative_stack_price", "max"),
        indicative_stack_price_mean=("indicative_stack_price", "mean")).reset_index()
    boundary_metrics, quote_metrics = tabulate_metrics(metrics)
    horizons = horizon_analysis(metrics)
    tables = {"boundary_comparison": boundary, "scenario_quote_levels": manifest.copy(),
              "unit_quote_spreads": spread, "unit_curve_crossings": crossings,
              "unit_error_condition_response": response,
              "segment_count_distribution": segment_distribution, "segment_tolerance_exceedances": exceed,
              "supply_stack_diagnostics": stack, "boundary_test_metrics": boundary_metrics,
              "quote_test_metrics": quote_metrics, "quote_history_horizon_metrics": horizons}
    tables.update(interval_metric_tables(metrics))
    tables.update(adaptive_prior_tables(metrics, scores, data.get("quote_adaptive_forward_errors")))
    tables.update(adaptive_prediction_analysis(data.get("quote_adaptive_test_predictions", pd.DataFrame()), metrics))
    tables["quote_version_comparison"] = quote_version_comparison(metrics)
    tables["quote_flatness_detail"], tables["quote_flatness_summary"] = quote_flatness_audit(data, generated)
    if {"class_target_adjustment_price", "strategy_training_observations"}.issubset(scores.columns):
        adjustment = scores.assign(
            absolute_class_adjustment=scores.class_target_adjustment_price.abs(),
            own_strategy_support=np.where(scores.strategy_training_observations.eq(0), "0条",
                np.where(scores.strategy_training_observations.lt(5), "1至4条", "至少5条")))
        tables["quote_class_domain_adjustment"] = adjustment.groupby(
            ["quote_level", "own_strategy_support"], sort=False).agg(
                n_curves=("unit_id", "size"), n_adjusted=("absolute_class_adjustment", lambda value: int(value.gt(1e-7).sum())),
                mean_abs_adjustment_price=("absolute_class_adjustment", "mean"),
                p95_abs_adjustment_price=("absolute_class_adjustment", lambda value: float(value.quantile(.95))),
                max_abs_adjustment_price=("absolute_class_adjustment", "max")).reset_index()
    if {"strategy_lower_threshold", "strategy_upper_threshold"}.issubset(scores.columns):
        equality = scores.assign(
            at_lower_threshold=np.isclose(scores.target_offer_price, scores.strategy_lower_threshold, rtol=0, atol=1e-7),
            at_upper_threshold=np.isclose(scores.target_offer_price, scores.strategy_upper_threshold, rtol=0, atol=1e-7))
        equality["at_own_class_boundary"] = np.where(equality.quote_level.eq("low"), equality.at_lower_threshold,
            np.where(equality.quote_level.eq("high"), equality.at_upper_threshold,
                equality.at_lower_threshold | equality.at_upper_threshold))
        tables["quote_strategy_threshold_contacts"] = equality.groupby("quote_level", sort=False).agg(
            n_curves=("unit_id", "size"), n_at_lower_threshold=("at_lower_threshold", "sum"),
            n_at_upper_threshold=("at_upper_threshold", "sum"),
            n_at_own_class_boundary=("at_own_class_boundary", "sum")).reset_index()
        equal_means = scores.pivot(index=["boundary_id", "unit_id"], columns="quote_level", values="target_offer_price").reset_index()
        equal_means["low_equals_medium"] = np.isclose(equal_means.low, equal_means.medium, rtol=0, atol=1e-7)
        equal_means["medium_equals_high"] = np.isclose(equal_means.medium, equal_means.high, rtol=0, atol=1e-7)
        equal_means["all_three_equal"] = equal_means.low_equals_medium & equal_means.medium_equals_high
        equal_means["any_pair_equal"] = equal_means.low_equals_medium | equal_means.medium_equals_high
        tables["quote_strategy_mean_ties"] = equal_means
    position_columns = ["strategy_position", "strategy_position_model", "strategy_position_prior",
                        "strategy_position_prior_source", "strategy_domain_lower", "strategy_domain_upper",
                        "strategy_domain_degenerate", "strategy_support_weight",
                        "strategy_position_fitted_prior", "strategy_latest_compatible", "strategy_latest_position",
                        "latest_quote_offer_price"]
    adaptive = uses_adaptive_prior(metrics)
    if adaptive:
        position_columns.append("position_model_weight")
    if set(position_columns).issubset(scores.columns):
        position = scores[["scenario_id", "boundary_id", "unit_id", "unit_name", "quote_level",
                           "target_offer_price", *position_columns]].copy()
        position["domain_width_price"] = position.strategy_domain_upper-position.strategy_domain_lower
        position["affine_recovery_abs_error_price"] = np.abs(position.target_offer_price - (
            position.strategy_domain_lower + position.strategy_position*position.domain_width_price))
        if not adaptive:
            position["position_model_weight"] = position.strategy_support_weight
        position["prior_mixing_abs_error"] = np.abs(position.strategy_position - (
            position.position_model_weight*position.strategy_position_model +
            (1.-position.position_model_weight)*position.strategy_position_prior))
        if (not np.isfinite(position.position_model_weight).all()
                or not position.position_model_weight.between(0., 1.).all()
                or position.prior_mixing_abs_error.max() > 1e-8):
            raise ValueError("均价位置权重无效，或导出位置不等于模型与先验的权重组合。")
        position["uses_pooled_position_prior"] = position.strategy_position_prior_source.eq("fitted_pooled_class_position")
        latest_label = np.where(scores.latest_quote_offer_price < scores.strategy_lower_threshold-1e-8, "low",
                               np.where(scores.latest_quote_offer_price > scores.strategy_upper_threshold+1e-8, "high", "medium"))
        roundoff_tolerance = 16.*np.finfo(float).eps*np.maximum(
            1., np.maximum(scores.price_lower_bound.abs(), scores.price_upper_bound.abs()))
        expected_compatible = (scores.latest_quote_offer_price.notna() & scores.history_count.gt(0)
            & ~scores.cold_start.astype(bool) & (latest_label == scores.quote_level)
            & scores.latest_quote_offer_price.ge(scores.strategy_domain_lower-roundoff_tolerance)
            & scores.latest_quote_offer_price.le(scores.strategy_domain_upper+roundoff_tolerance)
            & scores.latest_quote_offer_price.ge(scores.price_lower_bound-roundoff_tolerance)
            & scores.latest_quote_offer_price.le(scores.price_upper_bound+roundoff_tolerance)
            & position.domain_width_price.gt(1e-8))
        position["expected_latest_compatible"] = expected_compatible
        position["compatibility_rule_matches"] = expected_compatible.eq(position.strategy_latest_compatible.astype(bool))
        applied = np.where(position.strategy_latest_compatible, position.strategy_latest_position,
                           position.strategy_position_fitted_prior)
        # 新版先验还结合多个历史样本和机组组别，不能套用旧版latest/fitted二选一恒等式。
        position["prior_switch_abs_error"] = (np.nan if adaptive else
                                                np.abs(position.strategy_position_prior-applied))
        position["compatible_latest_mean_abs_error_price"] = np.where(position.strategy_latest_compatible,
            np.abs(position.strategy_domain_lower + position.strategy_latest_position*position.domain_width_price
                   - position.latest_quote_offer_price), np.nan)
        tables["quote_strategy_position_detail"] = position
        tables["quote_strategy_position_summary"] = position.groupby("quote_level", sort=False).agg(
            n_curves=("unit_id", "size"), n_degenerate_domains=("strategy_domain_degenerate", "sum"),
            n_pooled_position_priors=("uses_pooled_position_prior", "sum"),
            n_compatible_latest_priors=("strategy_latest_compatible", "sum"),
            n_compatibility_rule_mismatches=("compatibility_rule_matches", lambda value: int((~value).sum())),
            position_min=("strategy_position", "min"), position_mean=("strategy_position", "mean"),
            position_max=("strategy_position", "max"), minimum_domain_width_price=("domain_width_price", "min"),
            position_model_weight_min=("position_model_weight", "min"),
            position_model_weight_mean=("position_model_weight", "mean"),
            position_model_weight_max=("position_model_weight", "max"),
            shape_quantity_support_weight_mean=("strategy_support_weight", "mean"),
            median_domain_width_price=("domain_width_price", "median"),
            max_affine_recovery_abs_error_price=("affine_recovery_abs_error_price", "max"),
            max_prior_mixing_abs_error=("prior_mixing_abs_error", "max"),
            max_prior_switch_abs_error=("prior_switch_abs_error", "max"),
            max_compatible_latest_mean_abs_error_price=("compatible_latest_mean_abs_error_price", "max")).reset_index()
    quote_metrics_source = metrics.get("quotes", {})
    training = quote_metrics_source.get("transformer_training", {})
    epoch_history = training.get("validation_epoch_history", {})
    if isinstance(epoch_history, dict):
        epoch_rows = [{"strategy": strategy, **record} for strategy, records in epoch_history.items()
                      for record in records if isinstance(record, dict)]
    else:
        epoch_rows = epoch_history if isinstance(epoch_history, list) else []
    if epoch_rows:
        tables["quote_transformer_training_history"] = pd.json_normalize(epoch_rows)
    catboost_training = quote_metrics_source.get("catboost_training", {})
    if isinstance(catboost_training, dict) and catboost_training:
        candidates = catboost_training.get("candidates", [])
        if isinstance(candidates, list) and candidates:
            tables["quote_catboost_training_history"] = pd.json_normalize(candidates)
        tables["quote_catboost_training_settings"] = pd.json_normalize([{key: value for key, value in catboost_training.items()
                                                                      if key != "candidates"}])
    for name in ("strategy_support", "strategy_conditioned_test"):
        values = quote_metrics_source.get(name)
        if isinstance(values, list):
            tables[f"quote_{name}"] = pd.json_normalize(values)
        elif isinstance(values, dict):
            tables[f"quote_{name}"] = pd.json_normalize([values])
    reference_audit = quote_metrics_source.get("strategy_reference_audit", {})
    if isinstance(reference_audit, dict):
        folds = reference_audit.get("fold_rows", [])
        if isinstance(folds, list):
            tables["quote_strategy_reference_folds"] = pd.json_normalize(folds)
    stages, position_priors = [], []
    for stage, record in quote_metrics_source.get("strategy_position_stages", {}).items():
        stages.append({"training_stage": stage, "train_end": record.get("train_end"),
                       "price_min": record.get("price_bounds", [np.nan, np.nan])[0],
                       "price_max": record.get("price_bounds", [np.nan, np.nan])[1],
                       "n_degenerate_domains": record.get("n_degenerate_domains")})
        position_priors.extend({"training_stage": stage, **row} for row in record.get("position_priors", []))
    if stages:
        tables["quote_strategy_position_training_stages"] = pd.DataFrame(stages)
        tables["quote_strategy_position_training_priors"] = pd.DataFrame(position_priors)
    monthly_quotes = metrics.get("source_regime_shift_audit", {}).get("monthly", [])
    if isinstance(monthly_quotes, list) and monthly_quotes:
        tables["historical_quote_monthly_distribution"] = pd.DataFrame(monthly_quotes)
    for name in ("quote_history_horizon_metrics", "quote_unit_test_metrics"):
        if name in data and not data[name].empty:
            tables[name] = data[name].copy()
    fit_to_da, centers, center_summary = day_ahead_fit_analysis(data, generated)
    tables["day_ahead_scenario_fit"] = fit_to_da
    tables["day_ahead_weighted_center"] = centers
    centering = metrics.get("boundary", {}).get("day_ahead_centering", {})
    if centering.get("shrinkage"):
        tables["boundary_component_shrinkage"] = pd.DataFrame(centering["shrinkage"])
    tables["historical_observed_boundary_bias"] = observed_boundary_diagnostics(data)
    load_profile = generated["boundaries"][["boundary_id", "hour", "day_ahead_load_mw",
                                             "initial_load_mw", "real_time_load_mw"]].copy()
    load_profile["generated_minus_day_ahead_mw"] = (
        load_profile.real_time_load_mw - load_profile.day_ahead_load_mw)
    load_profile["scenario_load_mw"] = load_profile.real_time_load_mw
    load_profile["generated_minus_initial_mw"] = (
        load_profile.real_time_load_mw - load_profile.initial_load_mw)
    load_profile["relative_difference_pct"] = (
        100 * load_profile.generated_minus_day_ahead_mw / load_profile.day_ahead_load_mw)
    tables["load_profile_comparison"] = load_profile
    for name in ("source_boundary_bias", "boundary_observed_monthly", "boundary_observed_hourly"):
        if name in data and not data[name].empty:
            tables[name] = data[name].copy()
    diagnostics = []
    for row in boundary.itertuples(index=False):
        for component in COMPONENTS[:3]:
            before = getattr(row, f"da_{component}_mean_mw")
            after = getattr(row, f"rt_{component}_mean_mw")
            initial = getattr(row, f"initial_{component}_mean_mw", np.nan)
            diagnostics.append({"boundary_id": row.boundary_id, "component": component,
                                "day_ahead_mean_mw": before, "model_initial_mean_mw": initial,
                                "final_mean_mw": after, "final_minus_da_mw": after - before,
                                "final_relative_change": after / before - 1 if before else np.nan,
                                "final_minus_initial_mw": after - initial})
    tables["boundary_initial_final_comparison"] = pd.DataFrame(diagnostics)
    quantile_sensitivity = generated["quantiles"].copy()
    if "strict_complete_days_only" in quantile_sensitivity:
        quantile_sensitivity["all_minus_strict_percentage_points"] = (
            quantile_sensitivity.relative_error - quantile_sensitivity.strict_complete_days_only) * 100
    tables["error_quantile_sensitivity"] = quantile_sensitivity
    for name in ("quote_condition_support", "quote_condition_sensitivity", "quote_history_state"):
        if not generated[name].empty:
            tables[name] = generated[name]
    reference_gap = int(metrics.get("quotes", {}).get("selection_horizon_days", 1))
    selected_model = metrics.get("quotes", {}).get("selected_model", "error_conditional")
    selected_metrics_key, selected_metrics = quote_point_test_metrics(metrics)
    persistence_metrics = metrics["quotes"].get(f"latest_known_quote_gap_{reference_gap}d", {}).get("test", {}).get("all_test", {})
    selected_mae = selected_metrics.get("curve_mw_weighted_mae_price")
    persistence_mae = persistence_metrics.get("curve_mw_weighted_mae_price")
    system_ranges = manifest.groupby("quote_level").weighted_system_offer_price.agg(["min", "max"])
    class_adjustment = scores.get("class_target_adjustment_price", pd.Series(np.nan, index=scores.index)).abs()
    analysis = {
        "reference_date": data["reference_date"], "verification": checks,
        "n_scenarios": len(manifest), "n_boundary_scenarios": len(boundary), "n_units": len(data["units"]),
        "n_unit_curves": len(scores), "network_clearing_performed": False,
        "boundary": {"relative_error_min": float(boundary.recomputed_relative_error.min()),
                     "relative_error_max": float(boundary.recomputed_relative_error.max()),
                     "representative_error_min": float(boundary.historical_quantile_error.min()),
                     "representative_error_max": float(boundary.historical_quantile_error.max()),
                     "rt_space_mean_min_mw": float(boundary.rt_space_mean_mw.min()),
                     "rt_space_mean_max_mw": float(boundary.rt_space_mean_mw.max()),
                     "negative_space_hours_by_boundary": dict(zip(boundary.boundary_id, boundary.negative_space_hours)),
                     "max_generated_minus_representative_error": float((boundary.recomputed_relative_error - boundary.historical_quantile_error).abs().max()),
                     "max_nonnegative_clip_rmse_mw": float(boundary.get("nonnegative_clip_rmse_mw", pd.Series([np.nan])).max()),
                     "generation_method": metrics.get("boundary", {}).get("method", "see_metrics"),
                     "error_intervals": metrics.get("boundary", {}).get("error_intervals", [])},
        "day_ahead_centering": {**center_summary, "calibration": centering},
        "quotes": {"selection": config["quote_selection"], "area_ordering_guaranteed_per_unit": config["quote_selection"] == "unit_levels",
                   "mean_high_minus_low_price": float(spread.high_minus_low_price.mean()),
                   "min_high_minus_low_price": float(spread.high_minus_low_price.min()),
                   "max_high_minus_low_price": float(spread.high_minus_low_price.max()),
                   "local_crossing_unit_boundary_pairs": int(crossings.has_local_crossing.sum()),
                   "pairs_with_any_high_below_low": int(crossings.high_below_low_capacity_fraction.gt(0).sum()),
                   "unit_level_conditions_with_nonzero_response": int(response.five_error_level_price_range.gt(1e-7).sum()),
                   "max_unit_error_condition_price_range": float(response.five_error_level_price_range.max()),
                   "system_error_condition_price_ranges": {key: float(row["max"] - row["min"]) for key, row in system_ranges.iterrows()}},
        "segmentation": {"segment_count_min": int(scores.segment_count.min()), "segment_count_max": int(scores.segment_count.max()),
                         "fit_tolerance_price": config["segmentation_tolerance"], "n_curves_exceeding_tolerance": len(exceed),
                         "max_fit_rmse_price": float(scores.grid_fit_rmse_price.max()),
                         "median_fit_rmse_price": float(scores.grid_fit_rmse_price.median()),
                         "mean_fit_rmse_price": float(scores.grid_fit_rmse_price.mean()),
                         "p95_fit_rmse_price": float(scores.grid_fit_rmse_price.quantile(.95)),
                         "max_area_error_price": float(scores.area_score_error.max())},
        "quote_prediction": {"selected_model": selected_model, "history_gap_days": reference_gap,
                             "selected_metrics_key": selected_metrics_key,
                             "selected_test_curve_mae_price": selected_mae, "persistence_test_curve_mae_price": persistence_mae,
                             "beats_persistence": selected_mae < persistence_mae if selected_mae is not None and persistence_mae is not None else None},
        "quote_generation": {"method": "space_relative_strategy_models",
                             "model_family": quote_model_family(metrics),
                             "score_parameterization": generated["audit"].get("score_parameterization"),
                             "score_parameterization_description": quote_metrics_source.get("score_parameterization"),
                             "position_prior_policy": quote_metrics_source.get("position_prior_policy"),
                             "adaptive_prior": quote_metrics_source.get("adaptive_prior", {}),
                             "strategy_labels": ["low", "medium", "high"],
                             "strategy_definition": quote_metrics_source.get("strategy_definition", {}),
                             "strategy_reference_audit": reference_audit,
                             "shape_projection_mean_rmse_price": float(scores.shape_projection_rmse_price.mean()),
                             "shape_projection_p95_rmse_price": float(scores.shape_projection_rmse_price.quantile(.95)),
                             "shape_projection_max_rmse_price": float(scores.shape_projection_rmse_price.max()),
                             "target_mean_max_consistency_error": float((scores.weighted_offer_price - scores.target_offer_price).abs().max()),
                             "class_domain_adjusted_curves": int(class_adjustment.gt(1e-7).sum()),
                             "class_domain_adjustment_mean_price": float(class_adjustment.mean()),
                             "class_domain_adjustment_p95_price": float(class_adjustment.quantile(.95)),
                             "class_domain_adjustment_max_price": float(class_adjustment.max()),
                             "history_horizon_metrics": tables["quote_history_horizon_metrics"].to_dict(orient="records"),
                             "n_flat_grids": int(tables["quote_flatness_detail"].grid_is_flat.sum()),
                             "n_near_flat_grids_1yuan": int(tables["quote_flatness_detail"].grid_is_near_flat_1yuan.sum()),
                             "n_flat_exported": int(tables["quote_flatness_detail"].exported_is_flat.sum()),
                             "n_flat_created_by_segmentation": int(tables["quote_flatness_detail"].flat_created_by_segmentation.sum()),
                             "flat_causes": tables["quote_flatness_detail"].loc[
                                 tables["quote_flatness_detail"].exported_is_flat, "flat_cause"].value_counts().to_dict(),
                             "evaluation_scope": "reused temporal holdout; ordinary strategy prediction and posthoc actual-class-conditioned diagnostics kept separate"},
        "data_support": {"history_days": len(data["boundary_dates"]), "history_start": data["audit"]["history_start"],
                         "history_end": data["audit"]["history_end"], "strict_history_days": data["audit"]["strict_history_days"],
                         "imputed_history_days": data["audit"]["recovered_history_days"],
                         "paired_quote_rows": len(data["bids"]),
                         "complete_quote_history_rows": len(data.get("quote_history", data["bids"])),
                         "quote_history_days": int(data.get("quote_history", data["bids"]).date.nunique()),
                         "test_days": metrics["split"]["test"]["n_days"],
                         "strict_test_days": metrics["split"]["test"]["n_days"] - metrics["split"]["test"]["n_imputed_days"],
                         "reference_support": generated["audit"].get("reference_support", {})},
        "supply_stack_diagnostic": {"scenario_hours_above_offer_end": int(stack.shortage_hours.sum()),
                                    "scenario_hours_below_offer_start": int(stack.below_offer_start_hours.sum()),
                                    "meaning": "all offer starts provisionally supplied; no UC, network, reserves or settlement"}}
    return tables, analysis


def _markdown_table(frame: pd.DataFrame) -> str:
    """格式化Markdown表格，中文按UTF-8写入。"""
    def cell(value):
        if isinstance(value, (bool, np.bool_)):
            value = "是" if value else "否"
        elif isinstance(value, (float, np.floating)):
            value = f"{value:,.3f}" if np.isfinite(value) else "—"
        elif value is None:
            value = "—"
        return str(value).replace("|", "\\|").replace("\n", "<br>")
    if frame.empty:
        return "当前没有符合条件的记录。"
    rows = ["| " + " | ".join(map(str, frame.columns)) + " |",
            "| " + " | ".join("---" for _ in frame.columns) + " |"]
    rows.extend("| " + " | ".join(cell(value) for value in row) + " |" for row in frame.itertuples(index=False, name=None))
    return "\n".join(rows)


def _adaptive_prior_report(metrics: dict, tables: dict) -> tuple[list, list[str]]:
    """新版专用说明；保留原模型报告的口径和输出路径。"""
    if not uses_adaptive_prior(metrics):
        return [], []
    evidence = metrics["quotes"]["adaptive_prior"]
    selected = evidence.get("selected_fusion_mode", "未记录")
    blocks = [("heading", "5.1 自适应分层历史先验实验")]
    findings = []
    paragraph = lambda value: blocks.append(("paragraph", value))
    paragraph("本实验只改变类内均价位置u的历史先验和融合权重。边界、分类参考、报价形状与申报数量的既有支持收缩口径保留；strategy_support_weight仍表示形状与数量权重，均价位置单独使用position_model_weight。新结果另存outputs/adaptive_prior，原森林、Transformer与出清结果保留；本轮未重新运行出清。")
    paragraph("先验基于对应训练阶段的时间外推位置库，并按目标日可见截止日筛选。运行时仅替换或加入本机最近一条与当前类别兼容的真实报价位置，避免同日重复计数；不是把全部新增历史重新分类入库。机组按该训练前缀估计的申报容量分为≤150、≤450、≤800和>800MW四组；组内先汇总每台机组，再按机组等权，排除本机，并向同策略的其他机组总体收缩。没有本机或组级证据时使用明确回退。")
    paragraph("时间衰减先验同时记录ESS=(Σw)²/Σw²及新鲜度。整段历史共同变老时ESS不变，因此用最新证据年龄形成新鲜度，再以ESS×新鲜度折减本机信息。这是用于收缩的启发式信息量，不是独立样本数或预测置信度。训练支持量与运行时历史信息是不同量，也不能因为历史变老就机械增加旧先验的权重。半衰期和收缩常数见本次settings。")
    paragraph("各层权重不同：本机位置层按信息量I/(I+16)向容量组收缩；容量组按其他机组数n_peer/(n_peer+3)向同策略总体收缩，各机组内部均值已时间加权，但组内机组数本身不随历史陈旧而下降。风险本机矩按I/(I+32)向组级收缩。本机截止过滤和去重后的实际证据条数own_count，与固定训练类别计数support_counts分开保存，不能互换。")
    paragraph("融合风险使用时间外推预测残差的均方误差，包含系统偏差；不是历史报价的样本方差、均值标准误或树间分歧。ML已使用近期报价，误差可能与先验相关。令eM、eP为两种位置预测减真实位置，A=E[eM²]、B=E[eP²]、C=E[eM×eP]，相关误差融合如下；稀疏估计与退化分母的处理必须沿用已冻结规则。这一公式针对平方损失，不保证MAE也最优。")
    paragraph("当前风险矩按本机、容量组、相对策略和可见历史间隔horizon分层，没有额外按竞价空间邻域细分。它是现有样本支持下的条件风险近似，不能称为对每一种边界条件都完成了局部校准；极端或罕见竞价空间下的可靠性仍需单独验证。")
    blocks.append(("code", "a = clip((B - C) / (A + B - 2*C), 0, 1)\nu = a*u_model + (1-a)*u_prior\nmean_price = L + u*(H-L)\n# independent_mse: C = 0；a是ML权重，1-a是先验权重"))
    paragraph("风险校准使用较早训练块拟合、随后日期外推的预测误差。新增内层时间块中，部分历史RT插补来源会跨过块边界，原插补方法的选择范围也可能晚于早期内层。因此所有内层OOF专家的训练前缀和风险目标统一排除daily_imputed日期；对应分位、容量、参考、专家和先验同步采用完整日子集，并检查实际来源截止时刻。没有完整目标日的块跳过，不制造风险记录。日前输入本身没有插补。")
    paragraph("外层训练、验证、测试四方式对照保留原预处理口径，用相同参数的原始专家公平比较。验证集选择冻结融合方式，测试只评价；真实报价不插补，但外层多数历史实际误差条件来自含单小时重建的边界，因而这是给定原处理误差条件的恢复比较。完整日风险校准子集不能冒称与全部外层日期同分布。历史截断1、2、4、8天及无历史复用同一批机组日，不计作多倍独立样本。回测是滚动可见历史，固定时期已用于多版本开发，不是全新盲测。")
    paragraph("报价恢复回测的输入还包含按历史边界预处理结果计算的竞价空间误差及其组别，其中包括插补；实际类匹配再使用当天真实报价所属类。因此下面评价的是给定历史误差条件（含插补）、事后策略类的恢复能力；运行日15套场景没有对应的15套真实报价标签，不能由这些指标声称事前档位识别或联合场景概率更准确。")
    paragraph("验证选定的融合方式：" + FUSION_MODE_LABELS.get(selected, selected) + "。仅在分层固定权重、独立MSE、相关MSE三种新版方式中选型，legacy_fixed作为原版对照，不参与新版选型。因此选中某个新版方式并不表示已优于原版。四方式共同呈现先验及融合的影响；报告程序只读取该决定，不按测试结果重新选型。")
    selection = tables.get("quote_adaptive_validation_selection", pd.DataFrame())
    if not selection.empty:
        paragraph("选型分数为验证集h=1、h=4和无历史三种条件下，实际类匹配曲线MAE的平均，机组日等权；下方消融主表另保留实际申报出力区间加权MAE。两种权重口径不同，不应要求选中方式恰好在每一项加权指标上最优。")
        shown_selection = selection.copy()
        comparisons = tables.get("quote_adaptive_methods_comparison", pd.DataFrame())
        if not comparisons.empty:
            old = comparisons.loc[comparisons.split.eq("validation") & comparisons["mode"].eq("legacy_fixed")
                & (comparisons.horizon_days.isna() | comparisons.horizon_days.isin([1, 4]))]
            if len(old) == 3:
                old_score = float(old.matched_strategy_curve_mae_price.mean())
                shown_selection = pd.concat([pd.DataFrame([{"mode": "legacy_fixed", "selection_score": old_score}]), shown_selection], ignore_index=True)
                chosen = selection.loc[selection["mode"].eq(selected)]
                if not chosen.empty:
                    chosen_score = float(chosen.iloc[0].selection_score)
                    note = (f"按相同验证评分规则，原版为{old_score:.3f}，选中的新版为{chosen_score:.3f}元/MWh。"
                            + ("原版在验证集也更好；选中相关或其他新版方式不能解释为已经超过原版。" if old_score < chosen_score else
                               "这一验证比较仍不能代替外层留出及新运行日评价。"))
                    paragraph(note)
                    findings.append(note)
        blocks.append(("table", shown_selection.replace({"mode": FUSION_MODE_LABELS}).rename(
            columns={"mode": "融合方式", "selection_score": "验证选型MAE（机组日等权）"})))
    folds = tables.get("quote_adaptive_oof_audit", pd.DataFrame())
    if not folds.empty:
        columns = [name for name in ("status", "train_end", "target_start", "target_end", "target_split", "n_target_bids",
            "n_identified_target_bids", "n_degenerate_target_bids", "n_actual_positions_outside_unit_interval") if name in folds]
        blocks.append(("table", folds[columns].rename(columns={"status": "块状态", "train_end": "专家训练截止", "target_start": "外推首日",
            "target_end": "外推末日", "target_split": "目标分区", "n_target_bids": "目标报价数",
            "n_identified_target_bids": "可识别位置数", "n_degenerate_target_bids": "退化位置数",
            "n_actual_positions_outside_unit_interval": "实际位置超出前缀价域数"})))
        paragraph("风险校准中，实际报价若超出较早训练前缀的价格范围，其真实位置可以小于0或大于1，仍保留原误差，不能截成0或1来降低风险估计；均价域退化而无法识别的位置不用于该项风险校准。各历史间隔复用同一目标报价，以上样本数不按间隔数放大。")
    stages = evidence.get("stages", {})
    test_support = metrics.get("split", {}).get("test", {})
    latest_risk = stages.get("trainvalid", {}).get("risk_target_max_date")
    if latest_risk:
        total = int(test_support.get("n_days", 0))
        complete = total-int(test_support.get("n_imputed_days", 0))
        limitation = (f"风险校准的代表性有限：外层留出{total}日中仅{complete}日为完整观测日；"
            f"测试所用冻结风险库的最新证据为{latest_risk}，不能声称已经校准之后的报价机制变化。")
        limitation += "这里任意一小时发生插补就排除整日，包含仅单小时需要重建的日期；其余日期并非全天实时边界都缺失。风险证据较旧也反映这一保守筛选损失了日期覆盖。"
        support = tables.get("quote_adaptive_risk_time_support", pd.DataFrame())
        if not support.empty:
            final = support.loc[support.training_stage.eq("final")]
            if not final.empty:
                row = final.iloc[0]
                limitation += (f"最终生产风险库在训练加验证截止之后仅增加"
                    f"{int(row.n_risk_dates_after_trainvalid_end)}个日期的证据，最新为{row.risk_last_date}。")
            blocks.append(("table", support.rename(columns={"training_stage": "阶段", "fit_end": "外层拟合截止",
                "risk_first_date": "风险首日", "risk_last_date": "风险末日", "n_unique_risk_dates": "风险独立日期数",
                "n_unique_unit_days": "风险机组日数（去重）", "n_risk_dates_after_trainvalid_end": "训练加验证之后新增日期数"})))
        paragraph(limitation)
        findings.append(limitation)
    oof_errors = tables.get("quote_adaptive_oof_error_summary", pd.DataFrame())
    if not oof_errors.empty:
        final_errors = oof_errors.loc[oof_errors.training_stage.eq("final")]
        if not final_errors.empty:
            paragraph("以下汇总最终生产阶段可用的全部OOF记录，按历史条件列出ML与先验误差的MSE和相关系数；包含生产拟合时已可见的完整日外推记录，不等于测试阶段冻结风险库。它是跨机组、策略和日期混合后的描述性汇总，不是每台机组、每种边界下的相关性，也不是外层测试效果。MSE单位为类内位置u²。")
            columns = ["horizon", "n_unit_days", "n_dates", "ml_mse_u2", "prior_mse_u2", "error_correlation"]
            blocks.append(("table", final_errors[columns].rename(columns={"horizon": "历史间隔（none为无历史）",
                "n_unit_days": "OOF机组日数", "n_dates": "日期数", "ml_mse_u2": "ML位置MSE",
                "prior_mse_u2": "先验位置MSE", "error_correlation": "汇总误差相关系数"})))
            finite_corr = final_errors.error_correlation.dropna()
            if not finite_corr.empty:
                paragraph(f"各历史条件的汇总相关系数为{finite_corr.min():.4f}至{finite_corr.max():.4f}。两种预测都含历史信息，不能预设误差独立；但这些相关系数本身不能证明相关MSE融合一定优于原版，仍需看外层配对结果。各训练阶段的汇总和偏差、交叉二阶矩另表保存。")
    comparison = tables.get("quote_adaptive_methods_comparison", pd.DataFrame())
    if not comparison.empty:
        columns = [name for name in ("fusion_label", "history_condition", "n_bids",
            "matched_strategy_curve_mw_weighted_mae_price", "matched_strategy_score_mae_price",
            "curve_mw_weighted_mae_price") if name in comparison]
        names = {"fusion_label": "融合方法", "history_condition": "历史条件", "n_bids": "机组日报价数",
            "matched_strategy_curve_mw_weighted_mae_price": "实际类曲线加权MAE（事后）",
            "matched_strategy_score_mae_price": "实际类均价MAE（事后）",
            "curve_mw_weighted_mae_price": "常规类对全部实际曲线MAE"}
        for split, label in (("validation", "验证集消融"), ("test", "固定历史留出消融")):
            part = comparison.loc[comparison.split.eq(split)]
            if not part.empty:
                paragraph(label + "；价格单位元/MWh，加权采用实际申报出力区间宽度qmax−qmin。")
                blocks.append(("table", part[columns].rename(columns=names)))
        target = "matched_strategy_curve_mw_weighted_mae_price"
        test = comparison.loc[comparison.split.eq("test")]
        if target in test:
            current = test.loc[test["mode"].eq(selected), ["horizon_days", target]]
            legacy = test.loc[test["mode"].eq("legacy_fixed"), ["horizon_days", target]]
            paired = current.merge(legacy, on="horizon_days", suffixes=("_new", "_old"), validate="one_to_one")
            if not paired.empty:
                delta = paired[target+"_new"] - paired[target+"_old"]
                note = (f"验证选用{FUSION_MODE_LABELS.get(selected, selected)}；在{len(paired)}种相同历史条件的留出对照中，"
                    f"实际类匹配加权曲线MAE下降{int(delta.lt(-1e-8).sum())}种、上升{int(delta.gt(1e-8).sum())}种。")
                normal = paired.loc[paired.horizon_days.eq(1)]
                if not normal.empty:
                    row = normal.iloc[0]
                    note += f"正常历史h=1由{row[target+'_old']:.3f}变为{row[target+'_new']:.3f}元/MWh。"
                note += "这些是条件恢复诊断，不是事前报价预测精度。"
                paragraph(note)
                findings.append(note)
        blocks.append(("image", ("figures/adaptive_prior_ablation.png", "验证与固定历史留出上的先验消融")))
    paired = tables.get("quote_adaptive_paired_summary", pd.DataFrame())
    if not paired.empty:
        paragraph("以下逐日配对同一机组、同一日前条件和真实类别，比较新版与原版。负差表示新版误差下降；逐日平均差与按全部实际申报区间宽度汇总的差值分开列出。改善天数可检查变化是否集中在少数日期，但日期存在时间相关性，这里没有据此宣称统计显著或置信区间。")
        columns = ["horizon_days", "n_days", "days_improved", "days_worsened", "days_tied",
                   "mean_daily_delta_price", "pooled_delta_price"]
        blocks.append(("table", paired[columns].rename(columns={"horizon_days": "历史间隔（空为无历史）", "n_days": "日期数",
            "days_improved": "误差下降日", "days_worsened": "误差上升日", "days_tied": "持平日",
            "mean_daily_delta_price": "逐日等权平均差", "pooled_delta_price": "全部出力区间加权差"})))
        normal = paired.loc[paired.horizon_days.eq(1)]
        if not normal.empty:
            row = normal.iloc[0]
            paragraph(f"正常历史h=1共有{int(row.n_days)}日，其中{int(row.days_improved)}日改善、{int(row.days_worsened)}日退化、{int(row.days_tied)}日持平。因此不能只用少数代表机组曲线判断本次升级是否有效。")
    components = tables.get("quote_adaptive_position_components", pd.DataFrame())
    if not components.empty:
        normal = components.loc[components.horizon_days.eq(1)].copy()
        if not normal.empty:
            paragraph("正常历史h=1进一步拆开原始ML均价、采用先验对应的均价及最终融合均价，以下全部是实际所属类的面积均价MAE、机组日等权。与上方整曲线出力区间加权MAE不是同一指标。四方式原始ML专家相同，因此这张表可检查改变先验和权重怎样影响均价，而不能把差异归因于重新训练了更强或更弱的森林。")
            blocks.append(("table", normal.drop(columns="horizon_days").replace({"mode": FUSION_MODE_LABELS}).rename(columns={
                "mode": "方法", "n_bids": "机组日数", "raw_model_score_mae_price": "原始ML均价MAE",
                "prior_score_mae_price": "先验均价MAE", "fused_score_mae_price": "融合均价MAE",
                "fused_score_bias_price": "融合均价偏差", "mean_position_model_weight": "ML平均权重"})))
            old, new = normal.loc[normal["mode"].eq("legacy_fixed")], normal.loc[normal["mode"].eq(selected)]
            if not old.empty and not new.empty:
                old, new = old.iloc[0], new.iloc[0]
                note = (f"h=1的先验均价MAE由原版{old.prior_score_mae_price:.3f}变为新版{new.prior_score_mae_price:.3f}，"
                        f"融合均价MAE由{old.fused_score_mae_price:.3f}变为{new.fused_score_mae_price:.3f}元/MWh；"
                        f"新版ML平均权重为{new.mean_position_model_weight:.3f}。")
                if new.prior_score_mae_price > old.prior_score_mae_price and new.fused_score_mae_price > old.fused_score_mae_price:
                    note += "此次历史分层先验比原兼容近期先验更偏离实际；调整相关误差权重没有抵消这一退化，不支持替换原模型。"
                paragraph(note)
                findings.append(note)
    risk_realization = tables.get("quote_adaptive_risk_realization", pd.DataFrame())
    if not risk_realization.empty:
        paragraph("另把冻结二阶矩给出的组合位置风险a²A+(1−a)²B+2a(1−a)C，与留出集实际位置平方误差比较。两者单位为u²，机组日等权；均价域宽度不同，不能把它当作元/MWh误差。该表是外层风险兑现检查，不用于重新标定权重。即使独立MSE方式选权重时忽略C，检查组合风险时仍使用记录的真实交叉矩。")
        blocks.append(("table", risk_realization.rename(columns={"horizon_days": "历史间隔", "strategy": "实际策略",
            "n_bids": "风险可用机组日", "n_days": "日期数", "estimated_position_mse": "估计组合风险u²",
            "observed_position_mse": "实际位置MSE", "position_bias": "位置偏差", "mean_model_weight": "ML平均权重",
            "n_visible_history_rows": "有可见历史条数", "mean_history_age_days": "已知历史平均年龄日"})))
        paragraph("无历史状态的3650天是原状态接口的缺失占位值，未计入上表平均年龄；缺报条件下风险估计与实际MSE的偏离仍需结合校准证据日期理解。")
    summary = tables.get("quote_strategy_position_summary", pd.DataFrame())
    if not summary.empty:
        columns = ["quote_level", "n_curves", "position_model_weight_min", "position_model_weight_mean",
                   "position_model_weight_max", "shape_quantity_support_weight_mean", "max_prior_mixing_abs_error"]
        blocks.append(("table", summary[[name for name in columns if name in summary]].rename(columns={
            "quote_level": "报价类", "n_curves": "曲线数", "position_model_weight_min": "均价ML最小权重",
            "position_model_weight_mean": "均价ML平均权重", "position_model_weight_max": "均价ML最大权重",
            "shape_quantity_support_weight_mean": "形状数量平均支持权重", "max_prior_mixing_abs_error": "位置融合恒等最大误差"})))
    paragraph("权重变大、输出有界或融合恒等成立都不等于预测更准；均价位置改善也不能自动推广到形状或MW申报范围。应结合逐机组、缺报、稀疏支持、形状和尾部误差检查。风险数值是相应历史条件下的经验估计，没有把它解释为已校准的概率或置信区间。")
    blocks.append(("links", [(name, f"analysis/{name}.csv") for name in tables if name.startswith("quote_adaptive_")]))
    return blocks, findings


def _report_blocks(data: dict, generated: dict, config: dict, metrics: dict,
                   tables: dict, analysis: dict, figures: list[str]) -> tuple[list, list, list]:
    """以日前中心场景为主线；同源导出Markdown与HTML。"""
    blocks = []
    add = lambda kind, value: blocks.append((kind, value))
    paragraph = lambda value: add("paragraph", value)
    heading = lambda value: add("heading", value)
    display = lambda value: add("table", value)
    links = lambda value: add("links", value)
    support = analysis["data_support"]
    transformer = quote_model_family(metrics) == "transformer"
    catboost = quote_model_family(metrics) == "catboost"
    adaptive = uses_adaptive_prior(metrics)
    backend_label = QUOTE_BACKENDS[quote_backend_key(metrics)][0]
    centered = analysis["day_ahead_centering"]
    fit, prediction = analysis["segmentation"], analysis["quote_prediction"]
    component_names = {"load": "负荷", "hydro": "水电", "renewable": "新能源", "net_import": "联络线净受入"}
    selected, baseline = prediction["selected_test_curve_mae_price"], prediction["persistence_test_curve_mae_price"]
    if selected is None or baseline is None:
        performance = "当前目录未提供同一留出样本上的模型与最近报价对照指标，不能判断是否改善。"
    else:
        performance = f"常规类报价对全部测试实际报价的出力区间加权MAE为{selected:.3f}元/MWh，最近已知报价对照为{baseline:.3f}元/MWh。这里按实际申报出力区间宽度（qmax−qmin）加权，不按装机容量加权。"
        performance += "模型在这一指标上优于对照。" if selected < baseline else "模型在这一指标上仍未优于对照。"
    horizon_results = tables["quote_history_horizon_metrics"]
    robustness_notes = []
    if not horizon_results.empty:
        learned = horizon_results.loc[horizon_results["mode"].eq("relative_strategy")]
        compared = learned.merge(
            horizon_results.loc[horizon_results["mode"].eq("latest_known_quote_baseline"),
                                ["horizon_days", "curve_mw_weighted_mae_price"]],
            on="horizon_days", suffixes=("_model", "_baseline"), validate="one_to_one")
        if not compared.empty:
            wins = compared.curve_mw_weighted_mae_price_model.lt(compared.curve_mw_weighted_mae_price_baseline)
            gaps = "、".join(str(int(value)) for value in compared.missing_days)
            if not wins.any():
                robustness_notes.append(f"缺最近{gaps}日报价的各档时间留出测试中，模型的出力区间加权曲线MAE均未优于相同信息条件下的最近报价基线。缺报处理已实现，但现有证据不足以说明缺报造成的精度损失已得到解决。")
            else:
                better = "、".join(str(int(value)) for value in compared.loc[wins, "missing_days"])
                robustness_notes.append(f"缺最近{gaps}日的对照中，缺{better}日时模型出力区间加权曲线MAE低于最近报价基线；这一平均误差对照不能替代尾部误差或逐机组覆盖评价。")
        cold = horizon_results.loc[horizon_results["mode"].eq("no_history_strategy")]
        cold_base = horizon_results.loc[horizon_results["mode"].eq("fitted_unit_prior_baseline")]
        if not cold.empty:
            value = cold.iloc[0]
            note = f"完全没有运行时历史时，常规类报价出力区间加权曲线MAE为{value.curve_mw_weighted_mae_price:.3f}元/MWh。"
            if not cold_base.empty:
                note += f"同条件冻结本机基准的出力区间加权曲线MAE为{cold_base.iloc[0].curve_mw_weighted_mae_price:.3f}元/MWh。"
            robustness_notes.append(note)
        current = learned.loc[learned.missing_days.eq(0)]
        if not current.empty:
            value = current.iloc[0]
            robustness_notes.append(f"缺0日条件下，常规类均价绝对误差P99为{value.score_error_p99_price:.3f}、最大为{value.score_error_max_price:.3f}元/MWh；总体平均仍可能掩盖个别机组或报价突变的误差，需结合逐机组表判断。")
    findings = [
        f"已生成以日前预测为中心的{analysis['n_boundary_scenarios']}套边界、{analysis['n_scenarios']}套报价，覆盖{analysis['n_units']}台机组、{analysis['n_unit_curves']}条报价曲线。",
        "五组MW残差模型保留组间条件差异，去除加权共同偏差；分量收缩强度由验证集标定，测试和生产使用冻结系数。",
        f"参考日五组加权中心与输入日前逐时最大差为{centered['weighted_center_max_abs_difference_mw']:.3e}MW；负荷逐点最大绝对相对偏差{centered['load_max_abs_relative_deviation_pct']:.3f}%，最低曲线形态相关系数{centered['load_minimum_shape_correlation']:.6f}。",
        "5%、25%、50%、75%、95%是历史误差区间标签；生成偏差不再被要求落在历史误差区间或等于历史分位点。",
        "报价按同等竞价空间下的相对位置划分偏低、常规、偏高三类；参考与分类阈值排除近期报价，时间外推标签用于分别训练三类生成器。",
        performance,
        f"输出后类别均价调整最大为{analysis['quote_generation']['class_domain_adjustment_max_price']:.3f}元/MWh；均价域一致性、水平线问题与预测准确度分别评价，不能因输出满足约束就认定报价偏差已解决。",
        f"格网报价完全水平{analysis['quote_generation']['n_flat_grids']}条，跨度不超过1元/MWh的近平坦曲线{analysis['quote_generation']['n_near_flat_grids_1yuan']}条；分段导出新增完全水平{analysis['quote_generation']['n_flat_created_by_segmentation']}条。",
        f"新生成报价中{fit['n_curves_exceeding_tolerance']}条分段近似超过{fit['fit_tolerance_price']:g}元/MWh的RMSE容差；预测、编码恢复和分段近似分开评价。",
    ]
    matched_test = metrics.get("quotes", {}).get("strategy_conditioned_test", {})
    if isinstance(matched_test, dict) and "matched_strategy_curve_mw_weighted_mae_price" in matched_test:
        findings.insert(6, f"已知测试实际所属类后，选择对应生成曲线的出力区间加权MAE为{matched_test['matched_strategy_curve_mw_weighted_mae_price']:.3f}元/MWh。这项类内恢复评价使用事后标签，不能当作提前识别策略后的预测精度，也不能据此宣称超过最近报价基线。")
    version_comparison = tables.get("quote_version_comparison", pd.DataFrame())
    if not version_comparison.empty:
        previous = version_comparison.loc[version_comparison.version.eq("中间类别限幅版（已弃用）")]
        current = version_comparison.tail(1)
        if not previous.empty and not current.empty:
            prior_row, current_row = previous.iloc[0], current.iloc[0]
            same_test = all(prior_row[column] == current_row[column] for column in (
                "test_start", "test_end", "n_test_bids", "n_test_days"))
            if same_test and pd.notna(prior_row.matched_class_curve_mw_weighted_mae_price):
                prior_error, current_error = prior_row.matched_class_curve_mw_weighted_mae_price, current_row.matched_class_curve_mw_weighted_mae_price
                if current_error > prior_error:
                    findings.insert(7, f"相同留出时间和样本数下，类内恢复MAE由中间限幅版的{prior_error:.3f}升至当前{current_error:.3f}元/MWh。相对类别定义和无大幅截断已实现，预测精度尚未解决，不能把结构修正写成准确度改善。")
    findings.extend(robustness_notes[:2])
    adaptive_blocks, adaptive_findings = _adaptive_prior_report(metrics, tables)
    if adaptive:
        findings.insert(1, "本目录为自适应分层历史先验实验，仅改变类内均价位置融合；原森林场景和出清结果保留。")
        findings.extend(adaptive_findings)
    if transformer or catboost:
        if transformer:
            findings.insert(1, "本目录为Transformer序列报价实验：复用已有边界与分类参考，分别训练三类注意力生成器；原ExtraTrees结果单独保留。两版输入表达和生成器同时变化，本次比较的是完整流程，不是单独attention机制的因果效果。")
        else:
            findings.insert(1, "本目录为CatBoost报价实验：复用原边界、相对类别参考和兼容近期位置先验，单独替换报价学习器；未采用自适应分层先验，也未重新运行出清。结果另存，原森林、Transformer及自适应实验保留。")
        forest_rows = version_comparison.loc[version_comparison.version.eq("现有ExtraTrees兼容近期位置版")]
        if not forest_rows.empty:
            old, new = forest_rows.iloc[0], version_comparison.iloc[-1]
            same_test = all(old[key] == new[key] for key in ("test_start", "test_end", "n_test_bids", "n_test_days"))
            if same_test:
                comparison_note = (f"同一时间留出上，{backend_label}实际类匹配加权MAE为{new.matched_class_curve_mw_weighted_mae_price:.3f}，"
                    f"现有森林为{old.matched_class_curve_mw_weighted_mae_price:.3f}元/MWh；常规类对全部实际报价的加权MAE分别为"
                    f"{new.point_curve_mw_weighted_mae_price:.3f}和{old.point_curve_mw_weighted_mae_price:.3f}元/MWh。")
                if new.matched_class_curve_mw_weighted_mae_price >= old.matched_class_curve_mw_weighted_mae_price:
                    comparison_note += ("本次实验未支持替换现有森林；这不表示该算法的所有配置都较差，也不能由这次非盲测实验给出普遍结论。")
                else:
                    comparison_note += "需结合形状、申报范围和逐机组指标评价，单项下降不能直接决定替换现有模型。"
                findings.insert(2, comparison_note)
                findings.insert(3, f"常规类申报起点/终点MAE由森林的{old.point_qmin_mae_mw:.3f}/{old.point_qmax_mae_mw:.3f}变为{backend_label}的{new.point_qmin_mae_mw:.3f}/{new.point_qmax_mae_mw:.3f}MW；这是独立列出的数量指标，不包含在上述归一化价格曲线MAE内。")
        if {"matched_span_mean_price", "actual_span_mean_price", "matched_centered_shape_mae_price"}.issubset(matched_test):
            findings.insert(4, f"按实际类匹配后的{backend_label}平均价格跨度为{matched_test['matched_span_mean_price']:.3f}，实际为{matched_test['actual_span_mean_price']:.3f}元/MWh；去均价形状MAE为{matched_test['matched_centered_shape_mae_price']:.3f}元/MWh。形状仍需按真实报价核对，不能仅因没有水平线就认为恢复合理。")
        if catboost:
            components = tables.get("quote_catboost_matched_components", pd.DataFrame())
            if not components.empty:
                normal = components.loc[components.horizon_days.eq(1)]
                if not normal.empty:
                    row = normal.iloc[0]
                    findings.insert(4, f"逐条实际类匹配的h=1诊断：整曲线MAE为{row.matched_curve_mae_price:.3f}、去均价形状MAE为{row.matched_centered_shape_mae_price:.3f}、均价MAE为{row.matched_score_mae_price:.3f}元/MWh，三者均按机组日等权。曲线水平与形状分别存在误差，MAE不能加减分解；不能用均价单项改善或分段更容易代替整曲线恢复评价。")
    limitations = [
        "加权中心等于日前是生成定义约束，不是独立预测准确度，也不等于五条曲线的简单平均必须等于日前。",
        "原始负荷、水电与辅助CSV存在约一小时时标差异；原始日前/实时量的计量范围仍待上游定义确认。这些来源限制影响历史条件标签，不应将共同午间偏差直接迁移为生成目标。",
        f"历史含{support['imputed_history_days']}个单小时重建日；测试{support['test_days']}日仅{support['strict_test_days']}日完全实测。实测评分排除估值，区间标签仍可能受重建影响。",
        "历史误差区间是条件标签，不是在日前预测实际会发生哪个误差；五套边界及低中高报价为敏感性场景，没有估计15个组合的联合概率。",
        "报价预测仍有明显误差；由新边界场景驱动报价的响应不能直接视为已在真实场景上独立验证。",
        "低中高是条件相对策略类别，不是25%、50%、75%输出分位；两端曲线间的实际报价比例只是描述，不能解释为名义置信覆盖。部分机组某类样本稀少，需要共享学习。",
        "5至10段是导出近似设置，不是实际段数预测；超过容差的曲线保留标记。缺报回测只支持所列0、1、3、7天及完全无报价历史条件，不能外推更远期精度。",
        "未执行网络SCUC/SCED、启停、备用或结算；单节点供给栈只是诊断，不是出清电价或可调度性结论。",
    ]
    add("title", "日前中心边界与十五组报价场景报告")
    paragraph(f"参考运行日：{data['reference_date']}。历史窗口：{support['history_start']}至{support['history_end']}，边界配对保留{support['history_days']}日、{support['paired_quote_rows']:,}条报价；完整有效报价历史另保留{support['complete_quote_history_rows']:,}条、{support['quote_history_days']}日，边界缺失日的有效报价仍可用于构造过去状态。功率单位MW，申报价单位元/MWh。")
    heading("1. 当前结果")
    add("list", findings)
    heading("2. 生成目标、历史误差与五组标签")
    paragraph("输入是仿真日24小时日前负荷、水电、新能源和联络线预测。输出是在该日前预测周围变化的五组边界，并保留日前基本形态。历史实测用于学习各误差条件的差异；输出不再把历史共同的实时偏差作为中心。每组报价模型接收该组生成的日前边界，因此边界与报价逐组对应。")
    add("code", "S = load - hydro - renewable - net_import\ne_history = sum(S_RT - S_DA) / sum(S_DA)\ne_scenario = sum(S_scenario - S_DA) / sum(S_DA)")
    paragraph("净受入为正、外送为负。历史实时联络线按用户假设与日前一致；生成场景的联络线沿用日前。e_history用于历史分组，e_scenario仅表示生成结果相对输入的偏差，不需要仿真日实测值。")
    paragraph("CDF区间边界为0%、15%、37.5%、62.5%、85%、100%，五个代表标签为5%、25%、50%、75%、95%。每个有效历史日唯一归组。回测阈值仅从训练期确定；生产分组使用全部参考日前历史。去除共同偏差以后，输出不必位于原历史区间，不能再把区间命中作为验收条件。")
    for key, caption in (("boundary_error_intervals", "生产历史分组"), ("boundary_evaluation_error_intervals", "回测历史分组")):
        if key in tables:
            paragraph(caption + "；以下误差均为历史条件，比例−0.2即−20%。")
            columns = [c for c in ("boundary_id", "cdf_lower", "cdf_upper", "error_lower", "error_upper", "representative_error", "n_days") if c in tables[key]]
            display(tables[key][columns].rename(columns={"boundary_id": "标签", "cdf_lower": "CDF下界", "cdf_upper": "CDF上界", "error_lower": "历史误差下界", "error_upper": "历史误差上界", "representative_error": "历史代表点", "n_days": "天数"}))
    heading("3. 如何贴合日前并保留场景差异")
    add("code", "d_g = group_model_g(day_ahead_24h, calendar)  # 直接学习MW残差\nb = sum_g(p_g * d_g)\ndelta_g = alpha_component * (d_g - b)\nscenario_g = day_ahead + beta_hour_component * delta_g\nsum_g(p_g * scenario_g) = day_ahead")
    paragraph("p_g是相应训练阶段的组内样本比例，和为1；它用于中心化，不代表15个组合的发生概率。五组模型共同的响应b被去除，留下组间差异。此前按竞价空间日均值归一化并放大到仿真日的做法已取消，残差直接使用MW。")
    paragraph("三个分量的alpha限制在0至1：只用训练模型在验证期的原始有观测元素拟合，测试与生产冻结。为保证非负，同一小时、同一分量的五组偏差共用beta∈[0,1]收缩，因而不会破坏日前加权中心。这里没有精确分位追点或人为指定±10%的改动。")
    if "boundary_component_shrinkage" in tables:
        display(tables["boundary_component_shrinkage"][["component", "alpha", "n_observed_validation_elements", "target_rmse_before_shrinkage_mw", "target_rmse_after_shrinkage_mw"]].rename(columns={"component": "分量", "alpha": "冻结alpha", "n_observed_validation_elements": "验证实测元素数", "target_rmse_before_shrinkage_mw": "验证条件差异收缩前RMSE", "target_rmse_after_shrinkage_mw": "验证条件差异收缩后RMSE"}))
    paragraph("上表的验证目标是扣除训练模型共同响应后的历史差异；用来标定场景幅度，不是未知实测的准确度。以下贴合指标直接读回生成结果，衡量相对日前的变化幅度和曲线形态。")
    fit_table = tables["day_ahead_scenario_fit"].loc[lambda f: f.component.ne("net_import")].copy()
    fit_table.component = fit_table.component.map(component_names)
    display(fit_table[["boundary_id", "component", "mean_abs_deviation_mw", "max_abs_deviation_mw", "max_abs_relative_deviation_pct", "shape_correlation", "ramp_change_mae_mw"]].rename(columns={"boundary_id": "场景", "component": "分量", "mean_abs_deviation_mw": "相对日前MAE_MW", "max_abs_deviation_mw": "最大绝对差MW", "max_abs_relative_deviation_pct": "逐点最大绝对偏差%", "shape_correlation": "与日前形态相关", "ramp_change_mae_mw": "爬坡变化MAE_MW"}))
    paragraph("相对百分比只在日前分量非零处计算；新能源接近零时百分比容易放大，应同时看MW差值。相关系数衡量24点形态，常数曲线不定义相关系数。")
    noon = tables["day_ahead_scenario_fit"].loc[lambda f: f.component.eq("load")]
    display(noon[["boundary_id", "boundary_weight", "hour12_day_ahead_mw", "hour12_scenario_mw", "hour12_difference_mw", "hour12_difference_pct"]].rename(columns={"boundary_id": "负荷场景", "boundary_weight": "中心权重", "hour12_day_ahead_mw": "12时日前MW", "hour12_scenario_mw": "12时生成MW", "hour12_difference_mw": "12时差值MW", "hour12_difference_pct": "12时偏差%"}))
    display(tables["day_ahead_weighted_center"].rename(columns={"component": "分量", "center_max_abs_difference_mw": "加权中心逐时最大差MW", "center_mean_abs_difference_mw": "加权中心平均绝对差MW"}))
    paragraph("加权中心相等是定义约束，不能作为独立预测准确度。非负和形态检查也不替代电网出清或上游数据口径核验。")
    space_frame = generated["boundaries"]
    space_values = space_frame.pivot(index="hour", columns="boundary_id", values="scenario_space_mw")
    reference_space = space_frame.groupby("hour").day_ahead_space_mw.first()
    space_differences = space_values.sub(reference_space, axis=0)
    all_below = space_differences.index[space_differences.max(axis=1).lt(-1e-7)].tolist()
    paragraph(f"竞价空间偏差满足ΔS=Δ负荷−Δ水电−Δ新能源−Δ净受入。即使各分量贴近日前，减差后的剩余空间仍可能有较大百分比变化。本次逐小时核对，五组全部低于日前的时段为{all_below if all_below else '无'}；正权重的五组中心等于日前，不能同时严格位于日前同一侧。该中心约束不代表每条曲线的偏差幅度已通过物理可行性检验。")
    example = space_frame.loc[space_frame.boundary_id.eq("E05") & space_frame.hour.eq(15)].iloc[0]
    load_delta = example.scenario_load_mw-example.day_ahead_load_mw
    hydro_delta = example.scenario_hydro_mw-example.day_ahead_hydro_mw
    renewable_delta = example.scenario_renewable_mw-example.day_ahead_renewable_mw
    paragraph(f"以15时E05为例：负荷变化{load_delta:+.1f}MW、水电变化{hydro_delta:+.1f}MW、新能源变化{renewable_delta:+.1f}MW，联络线不变，空间由日前{example.day_ahead_space_mw:.1f}MW变为{example.scenario_space_mw:.1f}MW。这里要看各分量对空间的累计影响，不能用负荷单项的百分比代替空间偏差。")
    negative_space_count = int(space_values.lt(-1e-7).to_numpy().sum())
    if negative_space_count:
        paragraph(f"当前有{negative_space_count}个‘组×小时’的净竞价空间为负，表示按给定非火电和联络线计算的剩余需求为负。现有约束只保证各分量非负，尚未联立处理非火电过剩、调节或弃电及火电最小出力；这些场景不能直接宣称已具备出清可行性，也不能只截零而不重算边界。")
    for name, caption in (("boundary_scenarios_da_centered.png", "日前中心五组边界：上图负荷、中图水电、下图新能源"), ("competitive_space_scenarios_da_centered.png", "五组场景竞价空间及15—20时偏差"), ("error_distribution.png", "历史误差分组依据")):
        add("image", (f"figures/{name}", caption))
    heading("4. 训练、验证、测试与插补")
    display(pd.DataFrame([{"子集": key, "首日": value["start"], "末日": value["end"], "日数": value["n_days"], "含重建日数": value["n_imputed_days"]} for key, value in metrics["split"].items()]))
    if transformer:
        paragraph("沿用原数据的日历训练、验证、测试分区。边界模型及其alpha、相对分类参考保持冻结；本次只训练Transformer报价。每类网络先在训练期拟合，验证期选择停止轮数，再以该固定轮数训练trainvalid及最终历史模型，测试期不用于早停或挑选轮数。训练通过改变历史可见截止日模拟缺报，测试日真实报价不进入当日输入。")
    elif catboost:
        paragraph("沿用原数据的日历训练、验证、测试分区及冻结边界和分类参考。CatBoost仅在验证期评价完成训练的候选，以h=1、h=4及无历史条件的实际类匹配曲线MAE平均为评分；只有多个有效候选时才构成候选间选型。trainvalid和最终历史阶段使用固定参数，测试不用于早停或选型。原森林的日前、机组和可见历史汇总特征、训练缺报窗口及原兼容近期先验保持相同。")
        paragraph("训练期及训练加验证期的条件参考按原参数在各自历史前缀上确定性重拟合，随后冻结用于对应留出期；最终生产参考原样复用原模型。历史OOF标签与边界模型也复用原证据。参考冻结是评价时的信息限制，不表示把最终全历史参考复制到较早的验证或测试阶段。")
    else:
        paragraph("先按日历固定时间分区，再剔除无效日期。训练集拟合模型；验证集选择报价参数和边界alpha；测试集只评价冻结方案。生产模型使用参考日前全部有效历史重拟合，alpha仍冻结。报价模型在训练时模拟缺报，状态及基准只使用相应截止日以前的有效报价；测试日真值不进入当日状态。验证指标不冒称时间留出测试。")
    paragraph("同一测试时期已用于多版本结构检查，结果也已查看，因此这里称时间留出回测，不是全新盲测。上述时间隔离保证每一版拟合和回测的信息顺序，不能抹去多次开发对该时期结果的了解；泛化精度还需新运行日验证。")
    paragraph("插补是缺失观测的估算。本任务只重建有两侧原始观测的孤立单小时，每日最多一个受影响小时；禁止跨训练/验证/测试分区、禁止借用仿真日及未来实测。负荷和水电采用日前值加相邻实测偏差平均，新能源采用原始值线性插值，方法只用训练完整日遮挡验证选择。")
    paragraph(f"保留历史中{support['strict_history_days']}日完全实测、{support['imputed_history_days']}日含重建；测试{support['test_days']}日仅{support['strict_test_days']}日完全实测。边界实测评分排除重建元素，报价本身不插补，但历史误差标签可能受边界重建影响。")
    display(tables["error_quantile_sensitivity"])
    paragraph("完整日与全部保留日的分位差还含季节覆盖变化，不能全部归因于插补。历史响应模型的对照指标保存在boundary_test_metrics.csv；新中心场景与原始RT的差值不应解释为本任务目标的预测误差。")
    links([("清洗和插补审计", "prepared/audit.json"), ("历史响应对照指标", "analysis/boundary_test_metrics.csv"), ("完整训练指标", "models/metrics.json")])
    heading("5. 同等竞价空间下的三类报价策略")
    paragraph("分类比较的是同一机组在同等竞价空间条件下的相对报价水平，不按所有历史价格的绝对高低划分。参考模型输入全天竞价空间特征、机组和容量信息，排除近期报价状态。它先建立本机的长期价格基准，再学习空间条件差异；历史近期高报价不会通过运行时状态直接把分类阈值一起抬高。")
    paragraph("历史标签通过时间外推生成：每个待分类时间块的参考模型只在更早日期训练，预测该条件下1/3、1/2、2/3分位的均价参考；低于下阈值记偏低，高于上阈值记偏高，其余记常规，等值采用1e-8元容差。参考中位值固定，交叉阈值只向中位值约束，不排序替换中位值。开始阶段缺少足够历史的日期不强行制造标签。验证、测试分别使用对应训练期已冻结的参考模型和阈值，不能用待评价实际报价重新拟合参考。")
    paragraph("三类生成器分别使用本类历史真实报价训练，跨五个误差组共享同一机组的信息，误差组作为输入特征。类别参考不依赖近期报价，但生成器仍读取当时可知的最近报价、多日变化和记录间隔。均价学习本类区间[L,H]中的位置u=(实际均价−L)/(H−L)，其中历史L、H由时间外推参考确定；位置模型输出0至1位置，生成均价为L+u×(H−L)。因此模型直接学习类内价格，不先从最近报价加减数百元再强制截到类别边界。")
    if transformer:
        paragraph("报价生成器为三套独立Transformer，每套对应一个相对策略类；同一类的有历史和无历史条件共用网络权重，通过有效历史掩码区分。输入序列包含24个日前边界小时、最多8个严格早于可见截止日的本机有效报价日，以及机组与误差条件token。历史日期不要求连续，间隔随记录输入；缺报通过实际截止日删去不可见记录，不把未来报价藏进特征后仅遮蔽输出。")
        training = metrics.get("quotes", {}).get("transformer_training", {})
        architecture = training.get("architecture", {})
        paragraph("网络配置和训练过程以落盘指标为准：" + json.dumps(architecture, ensure_ascii=False) + "。位置头使用Sigmoid保证0至1输出；形状头用Softmax分配63个非负价差比例，再乘以Sigmoid给出的有界总跨度。训练先按预测均价恢复完整曲线，再计算曲线损失，并监督位置、申报范围与价差；实际均价不作为前向恢复的输入。")
        paragraph("数量头直接学习申报起点、终点相对于机组容量的比例，再按支持量与本机历史锚混合；原森林学习围绕本机最近报价或先验的数量残差。这也是两套实现的差别。当前数量损失权重为0.1，而验证早停只按曲线价格MAE选轮数，并未单独优化申报端点。这可以解释需要重点检查数量误差的原因，但未经消融，不能断言它造成了本次误差变化；本次不根据测试结果再改结构重训。")
        epochs = training.get("selected_epochs_by_strategy", {})
        if epochs:
            display(pd.DataFrame([{"策略类": STRATEGY_LABELS.get(name, name), "验证选定训练轮数": value}
                                  for name, value in epochs.items()]))
        paragraph("每类早停比较验证期真实同类曲线MAE，在可见历史间隔1天、4天和完全无历史三种条件上平均；选定轮数后，trainvalid及最终历史重训均固定轮数。模型结构和历史输入表达同时改变：Transformer使用逐小时及逐日序列，原森林使用汇总特征。因而本实验只能评价这两套完整生成流程，不能把指标变化单独归因于注意力机制，也不根据已查看的测试结果选网络。")
    elif catboost:
        training = metrics.get("quotes", {}).get("catboost_training", {})
        paragraph("报价生成器采用CatBoost，有历史与无历史分支分别拟合。位置头以0至1的连续位置u作为软标签，使用CrossEntropy损失，输出链接把结果限制在0至1；这里的输出是报价类内位置，不是低中高策略概率，也不表示概率已校准。目标位置恒定时使用显式常数头。")
        paragraph("形状与数量由多输出回归共同学习：63个非负价差先作log1p变换，两个申报范围目标仍是相对于本机历史锚、经容量归一化的残差，各输出按训练集尺度标准化。形状解码使用expm1(max(预测对数价差,0))，再沿用原支持收缩和曲线缩放恢复；非负来自该输出链接，并非CatBoost天然保证非负。数量仍沿用原历史锚及支持收缩，没有改成Transformer的直接出力比例头。")
        paragraph("该对照保留原森林的输入和先验，主要检查学习器替换，同时包含为位置有界、价差非负而必需的目标及输出链接变化；不能把差异解释为在完全相同目标表达下只更换了算法。自适应先验版和Transformer版另有先验或序列输入差异，四方比较的是各自完整生成流程。")
        paragraph("CatBoost的冻结参数及版本：" + json.dumps({key: training.get(key) for key in
                  ("settings", "selected_parameters", "backend_version") if key in training}, ensure_ascii=False))
        if training.get("resource_constraint_note"):
            paragraph(str(training["resource_constraint_note"]))
        candidates = tables.get("quote_catboost_training_history", pd.DataFrame())
        if not candidates.empty:
            columns = [name for name in ("depth", "iterations", "learning_rate", "selection_score") if name in candidates]
            display(candidates[columns].rename(columns={"depth": "树深", "iterations": "固定训练轮数",
                "learning_rate": "学习率", "selection_score": "验证实际类曲线MAE均值"}))
            paragraph("验证评分为h=1、h=4和无历史三个条件的实际类匹配曲线MAE平均，单位元/MWh；各候选的完整分条件指标保留在下方CSV和原始metrics中。")
            if len(candidates) == 1:
                paragraph("本次仅有一个完成训练并评价的候选，验证评分是该固定配置的评价，不构成跨候选性能比较，也不能称为搜索后的最优参数。超参数覆盖范围须结合资源记录解释。")
            links([("CatBoost验证选型记录", "analysis/quote_catboost_training_history.csv"),
                   ("CatBoost训练配置", "analysis/quote_catboost_training_settings.csv")])
    else:
        paragraph("报价生成器采用ExtraTrees回归；有历史和无历史分支分别拟合。树叶训练目标的平均保证位置有界，机组身份、边界与可见历史汇总特征共同参与预测。")
    if adaptive:
        paragraph("均价位置使用自适应分层历史先验和单独的position_model_weight，具体时间衰减、分组、风险估计及验证选型见后面的实验附录。形状与申报数量仍使用原n/(n+16)支持权重；不能用该旧权重复算新版均价位置。最近报价兼容性继续记录，但它不再意味着实际先验必然等于最近一条的位置。")
    else:
        paragraph("以本机本类有标签的n条训练报价计算w=n/(n+16)，把共享位置预测与可用位置先验结合。先建立该训练阶段本机本类的平均位置；只用区间非退化、能够识别位置的样本，没有这种本机样本时使用该类跨机组位置先验。如果最近可见真实报价的均价自然落在当前请求的类别区间内，则改用它的类内位置作为本次先验，以免稀疏样本的长期均值盖过近期已经发生的同类变化。最新报价位于类外时保留训练先验，绝不把它强截到0或1；无历史时也不能使用近期位置。")
    paragraph("近期先验还要求最近报价按训练标签规则属于请求类：阈值同值只与常规类兼容。该报价须满足冻结段价范围、类域宽度大于1e-8元，并通过可见历史截止日检查；无历史、不同类或退化域均不启用。区间边界仅允许16倍机器精度乘以价格尺度的数值舍入容差，不能借此把实质类外价格移入请求类。")
    paragraph("最近报价同时保留为模型特征；均价仍通过位置恢复，不采用先做绝对价格残差再限幅的方式。申报范围和形状继续向本机最近报价或无历史先验收缩。16是固定设置，效果由时间留出评价，不能当作最优参数。完整有效报价历史与边界配对监督样本分开保存，边界无效不会删除当天有效报价。")
    paragraph("三类均价域依次为[Pmin,下阈值]、[下阈值,上阈值]、[上阈值,Pmax]。Pmin/Pmax来自对应训练阶段的实际段价范围，生产及测试分别冻结；两个内部阈值来自相同条件参考。分类参考自身的整曲线均价范围与最外侧段价范围是不同概念。历史位置监督使用时间外推内部阈值，既不使用本样本拟合参考，也不把越出真实类域的监督目标强截为有效数据。")
    paragraph("训练、验证和时间留出测试的边界输入来自对应历史日的原始日前预测，历史实际边界的预处理结果（含插补）用于计算误差条件及其组别。生成15套情景时，把五套日前中心边界分别送入三类生成器，并设置对应误差组。这是对输入施加扰动后的反事实计算；历史时间留出测试不能证明15套扰动边界各自的真实报价响应已被验证。")
    if adaptive:
        add("code", "L, H = frozen_strategy_domain(boundary, unit, strategy)\nu_model = strategy_model(boundary, unit, eligible_history, error_group)\nu_prior, prior_information = hierarchical_position_prior(eligible_history, unit, strategy)\na = frozen_risk_fusion(prior_information, strategy, horizon)\nu = a*u_model + (1-a)*u_prior\nmean = L + u*(H-L)\n# shape / quantity retain their original training-support weights")
    else:
        add("code", "reference, lower, upper = frozen_space_unit_reference(boundary, unit)\nhistory = valid_quotes[quote_date <= simulation_date - horizon_days]\nfor strategy in [low, medium, high]:\n    L, H = strategy_domain(strategy, lower, upper, price_bounds)\n    u_model, monotone_shape, quantity = strategy_model[strategy](boundary, unit, history, error_group)\n    prior = fitted_position_prior\n    if available_latest_mean_is_compatible_with_domain(L, H):\n        prior = (latest_mean - L) / (H - L)\n    u = support_weight * u_model + (1 - support_weight) * prior\n    mean = L + u * (H - L)\n    curve = preserve_monotone_shape_with_mean_and_price_bounds(monotone_shape, mean)\n    segments = area_preserving_segmentation(curve)")
    shape_method = ("Transformer的形状输出头保证价差非负" if transformer else
                    "CatBoost对数价差经非负链接解码" if catboost else "树模型的训练目标组合保持非负")
    paragraph("类别由有界位置和仿射恢复表达，不交换三个模型的身份，也不依靠大幅输出后限幅。形状模型直接学习64格报价之间的63个非负价差；" + shape_method + "，累加后自然单调。恢复时只作非负缩放和平移以满足均价和价格范围，避免先预测下降曲线再用单调投影整段压平。价格上下限附近仍可能缩小跨度，常数曲线不能仅因通过约束就认定合理。最终导出5至10段，保持量价积分。")
    reference_folds = tables.get("quote_strategy_reference_folds", pd.DataFrame())
    if not reference_folds.empty:
        paragraph("以下记录时间外推标签的训练和待标注区间；未覆盖的暖启动日期不参与三类监督训练。")
        display(reference_folds)
        paragraph("逐条历史策略标签CSV用于最终全历史模型的训练审计，其中测试期日期也有按时间外推生成的标签；时间留出测试指标则使用在训练加验证期冻结的参考模型重新确定实际所属类。两者参考拟合范围不同，不能用生产标签CSV直接复算时间留出测试的分类指标。")
        links([("逐条历史策略标签", "models/quote_strategy_labels.csv"), ("参考模型时间外推区间", "models/quote_reference_folds.csv")])
    strategy_support = tables.get("quote_strategy_support", pd.DataFrame())
    if not strategy_support.empty:
        paragraph("逐机组、逐策略训练支持量另表保存。跨误差组共享减少了旧版‘本机在某误差组完全没有训练样本’的问题，但某机组某策略仍可能稀少；此时输出更多依靠共享关系，不能当作充分学习过的本机策略。")
        if {"strategy", "n_training_bids"}.issubset(strategy_support.columns):
            support_table = strategy_support.groupby("strategy").agg(
                labeled_bids=("n_training_bids", "sum"), n_units=("unit_id", "size"),
                zero_support_units=("n_training_bids", lambda x: int(x.eq(0).sum())),
                fewer_than_five_units=("n_training_bids", lambda x: int(x.lt(5).sum()))).reset_index()
            display(support_table.rename(columns={"strategy": "相对策略", "labeled_bids": "有标签报价数", "n_units": "机组数", "zero_support_units": "本类零样本机组", "fewer_than_five_units": "本类不足5条机组"}))
        links([("逐机组策略支持", "analysis/quote_strategy_support.csv")])
    display(tables["quote_test_metrics"])
    paragraph("曲线价格误差比较各自申报区间内64个归一化出力位置的价格，再以实际申报区间宽度加权；它不直接计算起点、终点变化引起的MW横轴错位。数量误差另列，因此不能把端点误差增加当作价格MAE变化的已证实原因。")
    paragraph(performance + " 真实报价可能属于偏低或偏高类，因此常规类并不要求复现全部实际报价；这张表保留作为固定输出与最近报价的对照，不能用类别定义回避已有误差。另给实际所属类对应曲线的事后误差，用于判断类内形状恢复；这种选择用到了实际报价标签，不是部署时已知的策略预测准确度。")
    strategy_test = tables.get("quote_strategy_conditioned_test", pd.DataFrame())
    if not strategy_test.empty:
        columns = [c for c in ("n_bids", "matched_strategy_curve_mw_weighted_mae_price", "matched_strategy_score_mae_price", "actual_class_counts.low", "actual_class_counts.medium", "actual_class_counts.high") if c in strategy_test]
        display(strategy_test[columns].rename(columns={"n_bids": "测试报价数", "matched_strategy_curve_mw_weighted_mae_price": "实际所属类出力区间加权曲线MAE（事后）", "matched_strategy_score_mae_price": "实际所属类均价MAE（事后）", "actual_class_counts.low": "偏低样本", "actual_class_counts.medium": "常规样本", "actual_class_counts.high": "偏高样本"}))
    if not version_comparison.empty:
        paragraph("本次改造前、中间实现与当前版本的冻结回测如下。旧schema4输出是50%条件均价分位，当前中档是相对常规策略，目标语义不同，不能把两者点预测误差的差额当作同一任务的性能涨跌。各版相对策略模型的实际所属类对应误差可用于检视类内恢复，但仍使用事后类别；各版本最近报价指标按其原始记录保留。")
        columns = ["version", "point_definition", "n_test_bids", "point_curve_mw_weighted_mae_price",
                   "matched_class_curve_mw_weighted_mae_price", "latest_baseline_curve_mw_weighted_mae_price"]
        display(version_comparison[columns].rename(columns={"version": "版本", "point_definition": "点输出含义",
            "n_test_bids": "测试报价数", "point_curve_mw_weighted_mae_price": "点曲线加权MAE",
            "matched_class_curve_mw_weighted_mae_price": "实际所属类加权MAE（事后）",
            "latest_baseline_curve_mw_weighted_mae_price": "最近报价加权MAE"}))
        same_window = version_comparison[["test_start", "test_end", "n_test_bids", "n_test_days"]].drop_duplicates().shape[0] == 1
        window_note = "本表是同一历史时间留出上多次模型开发的回测记录，不是新增的、从未查看过的外部测试数据。" if same_window else "各版本测试窗口或样本量不同，需先按CSV核对，不能直接比较为同一留出任务的性能变化。"
        paragraph(window_note + "本分析程序只读指标，不据此改选参数；后续精度结论仍应在新的运行日验证。相对类别定义完成、曲线保持单调、无需大幅均价截断，与真实报价恢复仍不准确可以同时成立。")
        links([("版本指标与原始来源", "analysis/quote_version_comparison.csv")])
    blocks.extend(adaptive_blocks)
    if transformer or catboost or adaptive:
        paragraph("实验对照同时检查完整曲线、去均价形状、价格跨度、跨边界响应及缺报情况。常规类对全部实际报价的误差只是一个固定输出对照；按实际所属类匹配后的指标仍是事后诊断。历史误差条件含单小时RT插补，不是仅凭日前数据得到的事前准确率。无平坦曲线、较宽跨度或更敏感都不能单独证明更合理。")
        current_names = [value[2] for value in QUOTE_BACKENDS.values()]
        current_comparison = version_comparison.loc[version_comparison.version.isin(current_names)]
        if not current_comparison.empty:
            display(current_comparison[["version", "n_test_bids", "point_curve_mw_weighted_mae_price",
                "matched_class_curve_mw_weighted_mae_price", "point_qmin_mae_mw", "point_qmax_mae_mw"]].rename(columns={
                "version": "生成流程", "n_test_bids": "测试报价数", "point_curve_mw_weighted_mae_price": "常规曲线加权MAE",
                "matched_class_curve_mw_weighted_mae_price": "实际类曲线加权MAE（事后）",
                "point_qmin_mae_mw": "常规类申报起点MAE_MW", "point_qmax_mae_mw": "常规类申报终点MAE_MW"}))
            paragraph("申报起点和终点误差按常规类输出与每条实际报价比较；曲线价格误差的出力权重和数量误差是不同指标，不能只比较价格而忽略申报范围的退化。")
        matched_components = tables.get("quote_catboost_matched_components", pd.DataFrame())
        if catboost and not matched_components.empty:
            paragraph("以下从CatBoost逐条冻结测试预测重新汇总，五个历史条件使用完全相同的机组日集合；每一条均按事后实际报价类匹配生成曲线。整曲线、去均价形状和均价误差在同一条预测与实际报价上计算。等权是机组日等权，出力区间加权使用实际qmax−qmin；不同历史条件重复使用同一批样本，不能相加扩大样本量。")
            price_columns = ["horizon_days", "n_bids", "matched_curve_mae_price", "matched_curve_mw_weighted_mae_price",
                             "matched_centered_shape_mae_price", "matched_centered_shape_mw_weighted_mae_price", "matched_score_mae_price"]
            display(matched_components[price_columns].rename(columns={"horizon_days": "历史间隔（空为无历史）",
                "n_bids": "配对机组日数", "matched_curve_mae_price": "整曲线MAE等权",
                "matched_curve_mw_weighted_mae_price": "整曲线MAE出力区间加权",
                "matched_centered_shape_mae_price": "去均价形状MAE等权",
                "matched_centered_shape_mw_weighted_mae_price": "去均价形状MAE出力区间加权",
                "matched_score_mae_price": "均价MAE等权"}))
            paragraph("上表价格单位均为元/MWh。形状误差先分别减去预测与实际64格曲线自身的平均价格，再比较差异；它反映曲线形态，不能用整曲线MAE减去均价MAE得到，两种MAE也不能相加。没有保存同口径逐条形状指标的原森林不补造该数值。")
            display(matched_components[["horizon_days", "n_bids", "matched_qmin_mae_mw", "matched_qmax_mae_mw"]].rename(columns={
                "horizon_days": "历史间隔（空为无历史）", "n_bids": "配对机组日数",
                "matched_qmin_mae_mw": "实际类申报起点MAE_MW", "matched_qmax_mae_mw": "实际类申报终点MAE_MW"}))
            paragraph("此处申报起点和终点是实际类对应输出的误差，按机组日等权；与前面常规类对全部实际报价的端点指标不同。它们反映MW申报范围，不计入归一化64格价格MAE，不能将数量误差解释为价格MAE变化的直接原因。")
            links([("逐历史条件的实际类误差分项", "analysis/quote_catboost_matched_components.csv"),
                   ("逐实际策略类的误差分项", "analysis/quote_catboost_matched_components_by_class.csv"),
                   ("冻结测试逐条预测", "models/quote_catboost_test_predictions.csv")])
        shape_metrics = tables.get("quote_strategy_conditioned_test", pd.DataFrame())
        shape_columns = [name for name in ("n_bids", "matched_centered_shape_mae_price", "matched_span_mae_price",
                                           "actual_span_mean_price", "matched_span_mean_price",
                                           "matched_model_position_mae", "matched_applied_position_mae") if name in shape_metrics]
        if len(shape_columns) > 1:
            display(shape_metrics[shape_columns].rename(columns={
                "n_bids": "测试报价数", "matched_centered_shape_mae_price": "去均价形状MAE（事后）",
                "matched_span_mae_price": "曲线跨度MAE（事后）", "actual_span_mean_price": "实际平均跨度",
                "matched_span_mean_price": "匹配策略平均跨度", "matched_model_position_mae": "原始模型位置MAE（事后）",
                "matched_applied_position_mae": "先验混合后位置MAE（事后）"}))
            paragraph("去均价形状误差先分别减去预测与实际曲线自身的面积均价，再比较形状；跨度是最高与最低段价之差。位置误差比较原始模型输出及先验混合后的位置与相应实际类内位置。均使用实际所属类，只作事后恢复诊断；先验混合后的结果不能全部归功于学习器。原森林未保存的同项指标不补造。")
            shape_result = shape_metrics.iloc[0]
            if {"matched_span_mean_price", "actual_span_mean_price", "matched_span_mae_price"}.issubset(shape_metrics.columns):
                paragraph(f"匹配策略平均跨度为{shape_result.matched_span_mean_price:.3f}，实际平均跨度为{shape_result.actual_span_mean_price:.3f}元/MWh，逐条跨度MAE为{shape_result.matched_span_mae_price:.3f}元/MWh。跨度差异仍需解释；非负价差与单调约束只保证结构，不能保证恢复真实阶梯形状。")
        shape_comparison = tables.get("quote_backend_generated_shape_comparison", pd.DataFrame())
        if not shape_comparison.empty:
            columns = ["model_family", "quote_level", "n_curves", "n_flat_grids", "n_near_flat_grids_1yuan",
                       "median_grid_price_range", "n_segment_exceedances", "segment_rmse_p95_price"]
            display(shape_comparison[columns].rename(columns={
                "model_family": "生成器", "quote_level": "策略", "n_curves": "曲线数",
                "n_flat_grids": "完全水平", "n_near_flat_grids_1yuan": "跨度不超过1元",
                "median_grid_price_range": "格网跨度中位数", "n_segment_exceedances": "分段超差条数",
                "segment_rmse_p95_price": "分段RMSE_P95"}))
            paragraph("上表只比较同一仿真日的生成曲线；分段RMSE是对本模型格网曲线的导出近似误差，不能称为真实报价误差。跨度和水平比例反映输出形态，需与上面的事后真实形状误差共同看。")
            if catboost:
                current_shape = shape_comparison.loc[shape_comparison.model_family.eq("CatBoost")]
                forest_shape = shape_comparison.loc[shape_comparison.model_family.eq("ExtraTrees")]
                pairs = current_shape.merge(forest_shape, on="quote_level", suffixes=("_catboost", "_forest"), validate="one_to_one")
                if not pairs.empty:
                    narrowed = pairs.median_grid_price_range_catboost.lt(pairs.median_grid_price_range_forest)
                    ranges = "；".join(f"{STRATEGY_LABELS.get(row.quote_level, row.quote_level)}{row.median_grid_price_range_forest:.2f}→{row.median_grid_price_range_catboost:.2f}"
                                       for row in pairs.itertuples())
                    paragraph(f"同一运行日按策略汇总的跨度中位数（原森林→CatBoost，元/MWh）为：{ranges}；{int(narrowed.sum())}/{len(pairs)}档收窄。收窄意味着曲线起伏减小，不等于整条曲线完全水平，也不证明更接近实际形状。更小的分段RMSE或零超差，可能与被近似曲线本身更平缓有关，不能当作真实报价恢复改善。")
                    paragraph("本版在log1p价差上回归并将负的预测对数价差截到0后解码。对数目标、非负链接、共享学习及历史支持混合都可能影响跨度；当前没有分别消融这些步骤，不能仅凭收窄就断言某一步是全部原因。")
        position_comparison = tables.get("quote_backend_position_effect_comparison", pd.DataFrame())
        if not position_comparison.empty:
            display(position_comparison.drop(columns=["reference_date"]).rename(columns={
                "model_family": "生成器", "quote_level": "策略", "raw_model_position_std": "未混合位置标准差",
                "final_position_std": "最终位置标准差", "mean_abs_position_prior_effect": "先验位置平均改变量",
                "mean_abs_price_prior_effect": "先验均价平均改变量", "mean_position_model_weight": "均价模型平均权重",
                "mean_shape_quantity_support_weight": "形状数量平均权重"}))
            paragraph("这张表拆开模型直接位置与先验混合后的输出，衡量当前日保守收缩的作用；标准差大或改变量小不自动意味着准确。原森林、Transformer及CatBoost使用兼容近期先验与固定支持权重；自适应版本另外改变均价先验和融合权重，不能将四方差异全部归因于学习器算法。形状和数量权重单独列出。")
        comparison_links = [("同条件缺报指标", "quote_backend_history_comparison"),
                            ("逐机组完整对照", "quote_backend_unit_comparison"),
                            ("同日形状与分段", "quote_backend_generated_shape_comparison"),
                            ("五种边界响应", "quote_backend_condition_response_comparison"),
                            ("单日缺报敏感性", "quote_backend_history_sensitivity_comparison"),
                            ("对照日期与样本口径", "quote_backend_comparison_audit"),
                            ("Transformer验证逐轮训练日志", "quote_transformer_training_history"),
                            ("CatBoost验证训练日志", "quote_catboost_training_history")]
        links([(label, f"analysis/{name}.csv") for label, name in comparison_links if name in tables])
        paragraph("缺报和逐机组CSV保留同窗口各生成器及相同信息条件下的最近报价基线，可区分平均变化、个别机组误差及无历史情况。跨目录对照先检查测试起止、日期数和报价数，再按模式与历史间隔对齐；未满足窗口和样本量的来源不混入对照表。同一时间留出已经用于此前结构开发和本次实验，不能把比较称为新的盲测。")
        backend_horizons = tables.get("quote_backend_history_comparison", pd.DataFrame())
        if "quote_backend_history_comparison.png" in figures:
            add("image", ("figures/quote_backend_history_comparison.png", "同窗口、同历史条件下的生成流程对照"))
        if not backend_horizons.empty:
            relevant = backend_horizons.loc[backend_horizons["mode"].isin(["relative_strategy", "no_history_strategy"])]
            pairs = relevant.loc[relevant.model_family.eq(backend_label)].merge(
                relevant.loc[relevant.model_family.eq("ExtraTrees")],
                on=["mode", "horizon_days", "n_bids", "n_days", "start", "end"], suffixes=("_current", "_forest"), validate="one_to_one")
            if not pairs.empty:
                worse = pairs.matched_strategy_curve_mw_weighted_mae_price_current.ge(
                    pairs.matched_strategy_curve_mw_weighted_mae_price_forest)
                paragraph(f"在按同一可见历史间隔和样本数对齐的{len(pairs)}种有历史/无历史条件中，{int(worse.sum())}种的{backend_label}实际类匹配加权曲线误差未低于森林。该比较覆盖缺报条件，并仍然使用事后实际类标签。")
    horizons = tables["quote_history_horizon_metrics"]
    if not horizons.empty:
        paragraph("缺报测试在相同冻结模型上分别限制报价可见范围：缺0、1、3、7日对应horizon=1、2、4、8；截至仿真日减去horizon当天的报价可见。每档均与相同可见历史的最近报价基线比较；完全无历史单列，不与有历史条件混算。")
        paragraph("这是逐日滚动信息回测：模型参数不更新，但可以在后续测试日使用此前已经发生、且满足截止时间的测试期真实报价更新历史状态。它不是在测试开始时一次预测整个测试期，也不代表连续多日无法获得新报价时具有同样精度。")
        columns = [column for column in ("missing_days", "horizon_days", "mode", "n_bids", "n_days", "score_mae_price", "curve_mae_price", "score_error_p95_price", "matched_strategy_curve_mae_price", "matched_strategy_score_mae_price") if column in horizons]
        shown = horizons[columns].copy()
        shown["mode"] = shown["mode"].replace(QUOTE_MODE_LABELS)
        display(shown.rename(columns={"missing_days": "连续缺报日数", "horizon_days": "信息间隔日数", "mode": "模型或对照", "n_bids": "测试报价数", "n_days": "测试日数", "score_mae_price": "常规类均价MAE", "curve_mae_price": "常规类曲线MAE", "score_error_p95_price": "均价绝对误差P95", "matched_strategy_curve_mae_price": "实际所属类曲线MAE（事后）", "matched_strategy_score_mae_price": "实际所属类均价MAE（事后）"}))
        paragraph("本表均价MAE与曲线MAE按测试报价等权平均，上方另给实际申报出力区间宽度（qmax−qmin）加权曲线MAE。模型行的常规类指标对全部测试样本计算；最近报价和冻结本机基准行是各自单条预测的误差。实际所属类对应误差使用事后已知标签，不能与不知标签的基线直接宣称预测提升。低高两类之间的跨度不具有50%或其他预设置信覆盖率。")
        for note in robustness_notes:
            paragraph(note)
        if "quote_history_robustness.png" in figures:
            add("image", ("figures/quote_history_robustness.png", "缺报条件下的冻结模型与最近报价对照"))
    per_unit = tables.get("quote_unit_test_metrics", pd.DataFrame())
    if not per_unit.empty:
        paragraph("逐机组指标另表保存，可以检查总体平均是否掩盖个别机组的大误差；各缺报条件沿用其实际测试样本数。")
        links([("完整缺报回测", "analysis/quote_history_horizon_metrics.csv"), ("逐机组时间留出测试", "analysis/quote_unit_test_metrics.csv")])
    state_summary = tables.get("quote_condition_support", pd.DataFrame())
    if not state_summary.empty:
        columns = [c for c in ("boundary_id", "n_units", "n_cold_start_units", "median_history_age_days", "latest_available_quote_date") if c in state_summary]
        if columns:
            display(state_summary[columns].rename(columns={"boundary_id": "本次场景", "n_units": "机组数",
                "n_cold_start_units": "无本机历史数", "median_history_age_days": "历史最近报价间隔中位数", "latest_available_quote_date": "最近可见报价日"}))
    sensitivity = tables.get("quote_missing_history_summary", pd.DataFrame())
    if not sensitivity.empty:
        paragraph("另外固定本次参考日、E50边界及模型，仅改变报价历史可见范围，检查结果对缺报的敏感性。下表的当天实际均价误差、位于三类跨度内的比例，仅为这一个参考日的事后对照，不能替代跨日时间留出测试，也没有用实际值反向挑选报价。")
        display(sensitivity.rename(columns={"history_mode": "历史可用条件", "n_units": "机组数",
            "median_history_age_days": "历史间隔中位数", "n_cold_start_units": "无本机历史数",
            "low_offer_mean_price": "低档机组均价平均", "medium_offer_mean_price": "中档机组均价平均",
            "high_offer_mean_price": "高档机组均价平均", "mean_abs_change_vs_full_history": "相对完整历史均价平均绝对变化",
            "n_actual_units": "当日实际可比机组", "reference_day_mean_mae_price": "当日均价MAE",
            "reference_day_actual_within_strategy_span": "实际均价位于低高类之间的比例"}))
    input_support = generated["audit"].get("generated_boundary_input_support", [])
    if input_support:
        support_frame = pd.DataFrame(input_support)
        display(support_frame[["boundary_id", "n_history_days", "standardized_distance", "historical_nn_95pct", "out_of_support"]].rename(columns={
            "boundary_id": "场景", "n_history_days": "组内历史日数", "standardized_distance": "边界特征近邻距离",
            "historical_nn_95pct": "组内距离95%阈值", "out_of_support": "是否超过阈值"}))
        flagged = [row["boundary_id"] for row in input_support if row["out_of_support"]]
        conclusion = "、".join(flagged) + "超过该阈值，所属历史组对这些输入的覆盖较弱。" if flagged else "本次五组输入均未超过该阈值。"
        paragraph("上述距离仅比较生成日前边界及日历特征与各自训练组；阈值取组内历史样本留一近邻距离的95%分位，是经验诊断。" + conclusion + "它不检查机组身份、容量和历史报价状态，不能证明完整报价模型输入受支持或预测准确；没有据此复制历史日或调整输出。")
    paragraph("本报告只使用当前相对策略模型的冻结测试结果。旧版条件分位、PCA恢复及分布采样结果不能作为本版有效性的证据；本次同时改变标签、跨组共享、历史锚和形状表达，变化不能归因于其中单一步骤。")
    monthly_quotes = tables.get("historical_quote_monthly_distribution", pd.DataFrame())
    if not monthly_quotes.empty:
        paragraph("历史月度报价分布另表保存，用于检查训练、验证和测试期间的水平变化。同等竞价空间不能保证不同时期报价机制完全稳定；现有源文件不足以区分主体策略变化、市场环境变化或数据来源变化，不能仅凭均价跳变推断其原因。")
        links([("历史月度报价分布", "analysis/historical_quote_monthly_distribution.csv")])
    shape = analysis["quote_generation"]
    position_summary = tables.get("quote_strategy_position_summary", pd.DataFrame())
    if not position_summary.empty:
        paragraph("以下核对直接生成的类内位置与区间宽度。u在0至1内仅说明位置表达有界；区间宽度≤1e-8元时位置不可识别，最终均价由该退化区间固定，不能把此时u解释为有意义的策略强弱。训练对退化样本用0.5占位，在存在可识别位置时从位置损失和先验统计中排除；整类或分支没有可识别位置时采用0.5回退，属于缺少证据时的中点设置。形状训练仍可保留有效真实曲线。")
        columns = ["quote_level", "n_curves", "n_degenerate_domains", "n_compatible_latest_priors", "n_pooled_position_priors",
                   "position_min", "position_mean", "position_max", "minimum_domain_width_price", "median_domain_width_price"]
        display(position_summary[columns].rename(columns={"quote_level": "相对策略", "n_curves": "曲线数",
            "n_degenerate_domains": "退化均价域", "n_pooled_position_priors": "旧式跨机组先验标记",
            "n_compatible_latest_priors": "最近报价与本类兼容" if adaptive else "采用兼容近期位置",
            "position_min": "最小位置u", "position_mean": "平均位置u", "position_max": "最大位置u",
            "minimum_domain_width_price": "最小域宽", "median_domain_width_price": "域宽中位数"}))
        paragraph(f"CSV读回后，均价与L+u×(H−L)最大差{position_summary.max_affine_recovery_abs_error_price.max():.3e}元/MWh，最终u与按均价位置专用权重混合的位置最大差{position_summary.max_prior_mixing_abs_error.max():.3e}。这两项检查表达与导出的一致性，不代表报价与实际相符。")
        if adaptive:
            paragraph(f"独立重算最近报价的类别兼容条件，与导出标记不一致{int(position_summary.n_compatibility_rule_mismatches.sum())}条。新版实际先验包含分层历史信息，不再要求等于最近报价位置；详细来源、风险和新鲜度见自适应先验诊断。这里未使用仿真日实际报价。")
        else:
            paragraph(f"独立重算近期兼容条件，与导出标记不一致{int(position_summary.n_compatibility_rule_mismatches.sum())}条；实际采用先验与‘兼容时近期位置、否则训练位置’规则最大差{position_summary.max_prior_switch_abs_error.max():.3e}。启用近期先验的报价，其位置恢复均价与最近可见均价最大差{position_summary.max_compatible_latest_mean_abs_error_price.max():.3e}元/MWh。这里核对的是可用历史输入，没有使用仿真日实际报价。")
        position_stages = tables.get("quote_strategy_position_training_stages", pd.DataFrame())
        if not position_stages.empty:
            display(position_stages.rename(columns={"training_stage": "训练阶段", "train_end": "训练截止日",
                "price_min": "冻结段价下界", "price_max": "冻结段价上界", "n_degenerate_domains": "训练退化域样本"}))
        links([("逐曲线类内位置诊断", "analysis/quote_strategy_position_detail.csv"),
               ("各训练阶段位置先验", "analysis/quote_strategy_position_training_priors.csv"),
               ("逐条位置训练目标", "models/quote_strategy_position_targets.csv")])
    paragraph(f"保留输出后类别均价调整审计：本次{shape['class_domain_adjusted_curves']}条发生调整，绝对调整均值{shape['class_domain_adjustment_mean_price']:.3f}、P95为{shape['class_domain_adjustment_p95_price']:.3f}、最大{shape['class_domain_adjustment_max_price']:.3f}元/MWh。有界位置直接恢复均价，正常情况下没有输出后大幅截断；调整为零是结构一致性检查，不是实际报价预测准确度。")
    domain_adjustment = tables.get("quote_class_domain_adjustment", pd.DataFrame())
    if not domain_adjustment.empty:
        paragraph("下面按类别和本机本类支持量保留调整审计，避免总体均值掩盖中类或稀疏机组异常。" +
            ("新版均价零本机样本时采用已定义的分层先验及风险回退，不能由训练样本量单独推断最终权重。" if adaptive else
             "均价零本机样本时，先验优先使用当前类区间内兼容的最近可见报价位置，否则使用本类训练位置先验；") +
            "形状和申报范围仍使用本机最近报价或冻结先验。类外最近价格不强截为本类价格，零样本输出也不等于无条件复制最近报价。")
        display(domain_adjustment.rename(columns={"quote_level": "相对策略", "own_strategy_support": "本机本类支持", "n_curves": "曲线数", "n_adjusted": "被调整曲线数", "mean_abs_adjustment_price": "绝对调整均值", "p95_abs_adjustment_price": "绝对调整P95", "max_abs_adjustment_price": "绝对调整最大值"}))
        if shape["class_domain_adjusted_curves"] and {"raw_target_offer_price", "class_target_adjustment_price"}.issubset(generated["scores"].columns):
            largest = generated["scores"].loc[generated["scores"].class_target_adjustment_price.abs().idxmax()]
            paragraph(f"最大输出后调整出现在{largest.unit_name}的{largest.scenario_id}：原始均价{largest.raw_target_offer_price:.3f}、最终{largest.target_offer_price:.3f}元/MWh，变化{largest.class_target_adjustment_price:+.3f}元/MWh。这一非零调整应单独检查，不能视为有界位置模型的预测证据。")
        links([("类别域约束分组审计", "analysis/quote_class_domain_adjustment.csv")])
    threshold_contacts = tables.get("quote_strategy_threshold_contacts", pd.DataFrame())
    if not threshold_contacts.empty:
        paragraph("还需区分训练标签与输出边界：实际均价恰好等于阈值时训练标签归常规；类内位置允许取0或1，退化区间也可能合并边界，因此低类可能等于下阈值、高类可能等于上阈值。这样的输出是对应类的边界代表，不能声称重新分类后必然仍属低/高。这里不人为增加微小价差制造类别差异；以下按1e-7元绝对容差、零相对容差计数。")
        display(threshold_contacts.rename(columns={"quote_level": "相对策略", "n_curves": "曲线数", "n_at_lower_threshold": "等于下阈值", "n_at_upper_threshold": "等于上阈值", "n_at_own_class_boundary": "位于本类边界"}))
        ties = tables["quote_strategy_mean_ties"]
        paragraph(f"{len(ties)}个‘边界×机组’组合中，低与中均价相同{int(ties.low_equals_medium.sum())}个，中与高相同{int(ties.medium_equals_high.sum())}个，至少两档相同{int(ties.any_pair_equal.sum())}个，三档均相同{int(ties.all_three_equal.sum())}个；均价相同不意味着完整形状也相同。")
        links([("类别阈值接触统计", "analysis/quote_strategy_threshold_contacts.csv"), ("三类均价重复明细", "analysis/quote_strategy_mean_ties.csv")])
    paragraph(f"为满足价格范围和目标均价，单调形状仍可能缩放或平移。本次逐曲线约束调整RMSE均值为{shape['shape_projection_mean_rmse_price']:.3f}、P95为{shape['shape_projection_p95_rmse_price']:.3f}、最大为{shape['shape_projection_max_rmse_price']:.3f}元/MWh；最终均价与目标均价最大差{shape['target_mean_max_consistency_error']:.3e}元/MWh。这是约束前后调整量，不是实际报价预测误差，兼容列shape_projection_rmse_price也不能再解释为旧版PAVA单调投影。")
    paragraph(f"平坦曲线单独核查：{analysis['n_unit_curves']}条格网曲线中完全水平{shape['n_flat_grids']}条，价格跨度不超过1元/MWh的近平坦曲线{shape['n_near_flat_grids_1yuan']}条；导出后完全水平{shape['n_flat_exported']}条，分段新增完全水平{shape['n_flat_created_by_segmentation']}条。‘近平坦’是明确阈值下的形状诊断，不是市场规则。不能为了消除水平线而人为添加没有数据依据的斜率。")
    display(tables["quote_flatness_summary"].rename(columns={"quote_level": "策略类", "n_curves": "曲线数", "n_flat_grids": "格网完全水平", "n_flat_exported": "导出完全水平", "n_near_flat_grids_1yuan": "格网跨度不超过1元", "n_flat_created_by_segmentation": "分段新增水平", "n_flat_due_to_price_bound": "均价触限导致水平", "median_grid_price_range": "格网跨度中位数", "minimum_grid_increment": "最小格网价差"}))
    if shape["flat_causes"]:
        cause_names = {"learned_or_anchor_shape_flat": "学习或本机锚本身为水平形状", "mean_at_price_bound": "目标均价达到价格界限", "segmentation": "导出分段造成", "other_or_unavailable_shape_diagnostic": "其他或缺少原始形状证据"}
        paragraph("完全水平导出曲线的来源：" + "；".join(f"{cause_names.get(key, key)}{count}条" for key, count in shape["flat_causes"].items()) + "。没有使用旧版PAVA压平步骤。")
    links([("逐曲线平坦审计", "analysis/quote_flatness_detail.csv")])
    paragraph(f"本次新生成{analysis['n_unit_curves']}条报价从64格转换为{fit['segment_count_min']}至{fit['segment_count_max']}段：每曲线RMSE均值{fit['mean_fit_rmse_price']:.3f}、中位数{fit['median_fit_rmse_price']:.3f}、P95为{fit['p95_fit_rmse_price']:.3f}、最大{fit['max_fit_rmse_price']:.3f}元/MWh。{fit['n_curves_exceeding_tolerance']}条（{fit['n_curves_exceeding_tolerance']/analysis['n_unit_curves']:.2%}）超过{fit['fit_tolerance_price']:g}元/MWh容差，标记保留。")
    paragraph(f"分段近似保持曲线面积，容量区间平均报价误差最大{fit['max_area_error_price']:.3e}元/MWh；面积准确不代表每一段形状都准确。段数设置用于可读导出，并非预测历史原始段数。")
    display(generated["scores"].groupby("segment_count").size().reset_index(name="曲线数").rename(columns={"segment_count": "段数"}))
    add("code", "area_average_price = sum(segment_width * price) / (qmax - qmin)")
    paragraph(f"低、中、高对应同一机组、同等竞价空间下的相对报价策略，按面积均价分类，模型输出后检查类别域与面积一致性。当前{analysis['quotes']['local_crossing_unit_boundary_pairs']}组高低曲线在共同出力范围内局部交叉，这是整体均价排序允许的情况；不保证各容量点价格都按高低排列。")
    actual_audit = analysis.get("actual_quote_comparison", {})
    if actual_audit.get("n_available_units", 0):
        paragraph(f"报价曲线图叠加{data['reference_date']}当天实际有效申报（黑色虚线），原始报价覆盖{actual_audit['n_available_units']}/{actual_audit['n_requested_units']}台场景机组。彩色线仍为E50历史误差组的低、中、高生成曲线；黑线保留原始段数、出力范围和价格。实际申报只用于生成后的事后对照，没有参与本次模型训练、场景生成或报价等级选择。")
        actual_classes = tables.get("actual_quote_strategy_classification", pd.DataFrame())
        if not actual_classes.empty:
            counts = actual_classes.actual_strategy.value_counts().reindex(["low", "medium", "high"], fill_value=0)
            paragraph(f"把实际均价放到原始输入日前条件的冻结参考中，事后分类为偏低{counts['low']}台、常规{counts['medium']}台、偏高{counts['high']}台。因此评价时应区分实际所属类，不能只要求中类贴合每台实际报价，各类恢复误差仍需检查。这里使用原始日前条件作分类，E50图则使用扰动后的边界，两者不是完全相同的条件；不能把黑线当作三类或五组场景各自的真值。")
            shown = actual_classes.merge(data["units"].nlargest(4, "qmax")[["unit_id"]], on="unit_id", validate="one_to_one")
            e50_levels = generated["scores"].loc[generated["scores"].boundary_id.eq("E50")].pivot(
                index="unit_id", columns="quote_level", values="weighted_offer_price").reset_index()
            shown = shown.merge(e50_levels, on="unit_id", validate="one_to_one")
            display(shown[["unit_name", "actual_offer_price", "actual_strategy", "reference_offer_price", "low", "medium", "high"]].rename(columns={"unit_name": "机组", "actual_offer_price": "实际均价", "reference_offer_price": "原日前条件参考", "actual_strategy": "事后所属类", "low": "E50偏低类", "medium": "E50常规类", "high": "E50偏高类"}))
            links([("当日实际报价相对类别", "analysis/actual_quote_strategy_classification.csv"), ("原日前条件冻结参考", "scenarios/quote_classification_reference.csv")])
        links([("当日实际分段报价", "analysis/actual_quote_segments.csv"), ("有效申报版本", "analysis/actual_quote_summary.csv"), ("实际报价来源与口径", "analysis/actual_quote_audit.json")])
    else:
        paragraph(f"{data['reference_date']}未找到通过校验的当日实际报价，曲线图已标注缺失；不使用其他日期报价代替。")
    for name, caption in (("representative_bid_curves.png", "代表机组生成报价与当日实际报价"), ("scenario_quote_levels.png", "15场景申报价对照")):
        add("image", (f"figures/{name}", caption))
    heading("6. 场景清单与读回核对")
    frame = generated["manifest"][["scenario_id", "relative_error", "quote_level_cn", "n_units", "weighted_system_offer_price", "rt_space_mean_mw"]].copy()
    frame.relative_error = frame.relative_error.map(lambda value: f"{value:.3%}")
    frame.columns = ["场景", "生成偏差", "报价等级", "机组数", "系统加权申报价", "场景空间日均MW"]
    display(frame)
    paragraph(f"保存结果共{len(analysis['verification'])}项读回核对通过，包括日前加权中心、非负、联络线不变、场景空间重算、报价连续单调、量价积分、跨表关联、CSV/NPZ及兼容列相等。")
    paragraph("boundary_scenarios.csv中的scenario_*是规范场景列；real_time_*及NPZ的rt仅为数值相等的兼容别名，不表示实测或直接实时预测。边界权重是中心化权重，不给15组合赋予概率。")
    links([("场景清单", "scenarios/scenario_manifest.csv"), ("规范边界", "scenarios/boundary_scenarios.csv"), ("分段报价", "scenarios/bid_scenarios.csv"), ("边界诊断", "scenarios/boundary_diagnostics.csv"), ("读回核对", "analysis/saved_result_validation.json"), ("分段超差明细", "analysis/segment_tolerance_exceedances.csv")])
    independent_evidence = []
    for filename, label in (("independent_quote_position_audit.json", "另行重算的报价位置审计"),
                            ("inference_integration_audit.json", "新日推理集成核验"),
                            ("independent_transformer_training_audit.json", "Transformer训练与选轮数审计"),
                            ("transformer_cross_day_audit.json", "Transformer跨日与原模型保护核验"),
                            ("independent_catboost_verification.json", "CatBoost逐条重算及原文件保护核验"),
                            ("public_inference_verification.json", "已保存模型的公开推理入口核验"),
                            ("catboost_verification_summary.json", "CatBoost实现测试及核验汇总")):
        if (Path(config["output_dir"]) / "analysis" / filename).exists():
            independent_evidence.append((label, "analysis/" + filename))
            if catboost and filename in ("independent_catboost_verification.json", "public_inference_verification.json"):
                evidence = _read_json(Path(config["output_dir"]) / "analysis" / filename)
                passed = evidence.get("checks", {})
                paragraph(f"{label}：{sum(value is True for value in passed.values())}/{len(passed)}项通过。该计数来自落盘核验记录。")
                if filename == "public_inference_verification.json":
                    difference = evidence.get("max_absolute_differences", {})
                    if "quote_grids" in difference and "scenario" in difference:
                        paragraph(f"复用已保存模型、同一日前输入和历史状态的重复推理中，报价格网最大差{difference['quote_grids']:.3g}元/MWh，边界最大差{difference['scenario']:.3g}MW。该检查证明保存与推理入口的一致性，不是另一个运行日的预测精度。")
            if catboost and filename == "catboost_verification_summary.json":
                evidence = _read_json(Path(config["output_dir"]) / "analysis" / filename).get("unittest", {})
                paragraph(f"实现测试记录：共{evidence.get('tests', '未记录')}项，含{evidence.get('catboost_tests', '未记录')}项CatBoost测试；"
                          + ("全部通过。" if evidence.get("passed") is True else "以链接中的实际状态为准。"))
    if independent_evidence:
        paragraph("另附直接读取落盘数组与表格重新计算的核验记录；这些核验检查时间截止、类别与位置公式及文件一致性，不证明市场报价预测准确。")
        links(independent_evidence)
    heading("7. 数据来源证据与适用范围")
    paragraph("原始边界存在白天与夜间不同的共同偏差。辅助HBmerged与主CSV的负荷、水电有一小时时标差异，尚无上游字段定义裁定哪一个标签应调整；原始数据均未擅自平移或替换。日前负荷=日前总发电+日前净受入成立；实时沿用日前联络线时不闭合，差额可能包含联络线变化、时标和计量范围差异。总发电不能再加水电与新能源重复计入。")
    paragraph("csv_xlsx_data两份HBmerged的load列有数值，但共同有效部分相同；独立系统负荷Excel的‘系统负荷-实时’168行全空，省间现货列不是实时实测替代。新模型通过去除共同响应并以日前为中心定义场景，已改变生成目标；上述来源限制仍需在解释历史误差条件时保留。")
    available = []
    for filename, label in (("load_source_inventory.csv", "负荷文件盘点"), ("load_source_time_alignment.csv", "时间标签匹配"), ("load_balance_independent.csv", "负荷平衡核查")):
        if (Path(config["output_dir"]) / "analysis" / filename).exists():
            available.append((label, "analysis/" + filename))
    if available:
        links(available)
    add("list", limitations)
    heading("8. 模型复用")
    paragraph("新仿真日只需24行日前CSV：date、hour、da_load、da_hydro、da_renewable、da_net_import。hour为1至24，第24小时结束于次日00:00。日期须晚于训练历史；不需要仿真日实测。")
    model_folder = QUOTE_BACKENDS[quote_backend_key(metrics)][1]
    analysis_command = f'conda run -n huazhong_topo python "scenario generation bidding simulation/program/analyze.py" --output-dir "{config["output_dir"]}"'
    if adaptive:
        add("code", analysis_command)
    else:
        add("code", f'conda run --no-capture-output -n huazhong_topo python "scenario generation bidding simulation/program/run_pipeline.py" --stage infer --forecast-file "forecast.csv" --model-dir "scenario generation bidding simulation/{model_folder}"\n\n{analysis_command}')
    inference_folder = model_folder + "_inference_日期"
    output_note = "默认输出到" + inference_folder + "，可通过--output-dir指定独立目录。"
    paragraph("infer的生成阶段只读取已训练模型、输入日前预测及过去报价历史，不读取仿真日实际边界或报价，也不重新训练；之后的分析阶段若找到当日实际报价，仅作事后叠图与对照，不回流生成。" + output_note + "可通过新增报价历史文件更新过去状态，程序按仿真日和缺报窗口截断；更新状态不等于重新拟合模型。新增机组或改变模型参数仍需相应训练与验证。报告中的历史测试指标不能当作新日准确度。")
    links([("使用说明", "../../README.md"), ("日前输入示例", "prepared/reference_day_ahead.csv"), ("运行配置", "effective_config.json")])
    paragraph("全部分析明细：")
    links([(name, f"analysis/{name}.csv") for name in tables])
    return blocks, findings, limitations


def write_report(data: dict, generated: dict, config: dict, metrics: dict, sources: dict,
                 tables: dict, analysis: dict, figures: list[str]) -> None:
    """由同一内容结构导出Markdown、HTML和摘要JSON。"""
    output_dir = Path(config["output_dir"])
    blocks, findings, limitations = _report_blocks(data, generated, config, metrics, tables, analysis, figures)
    markdown, rendered = [], []
    for kind, value in blocks:
        if kind in ("title", "heading"):
            level = 1 if kind == "title" else 2
            markdown.append("#" * level + " " + value)
            rendered.append(f"<h{level}>{html.escape(value)}</h{level}>")
        elif kind == "paragraph":
            markdown.append(value)
            rendered.append(f"<p>{html.escape(value)}</p>")
        elif kind == "table":
            markdown.append(_markdown_table(value))
            rendered.append(value.to_html(index=False, border=0, escape=True, float_format=lambda number: f"{number:,.3f}") if not value.empty else "<p>当前没有符合条件的记录。</p>")
        elif kind == "list":
            markdown.append("\n".join(f"- {item}" for item in value))
            rendered.append("<ul>" + "".join(f"<li>{html.escape(item)}</li>" for item in value) + "</ul>")
        elif kind == "code":
            markdown.append("```text\n" + value + "\n```")
            rendered.append("<pre><code>" + html.escape(value) + "</code></pre>")
        elif kind == "image":
            filename, caption = value
            markdown.append(f"![{caption}]({filename})")
            rendered.append(f'<figure><img src="{html.escape(filename)}" alt="{html.escape(caption)}"><figcaption>{html.escape(caption)}</figcaption></figure>')
        elif kind == "links":
            markdown.append(" · ".join(f"[{label}]({target})" for label, target in value))
            rendered.append("<p>" + " · ".join(f'<a href="{html.escape(target)}">{html.escape(label)}</a>' for label, target in value) + "</p>")
    (output_dir / "report.md").write_text("\n\n".join(markdown) + "\n", encoding="utf-8")
    page = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>五区间边界与报价分析报告</title><style>
body{font:16px/1.75 'Microsoft YaHei',sans-serif;color:#203040;background:#f4f7fa;margin:0}
main{max-width:1260px;margin:24px auto;background:white;padding:36px}h1,h2{color:#173e55}
table{border-collapse:collapse;font-size:13px;margin:18px 0;display:block;overflow-x:auto}
th,td{border:1px solid #d6dee5;padding:7px 10px;text-align:left;white-space:nowrap}th{background:#eaf1f5}
img{max-width:100%;height:auto}figure{margin:25px 0}figcaption{font-size:13px;color:#607080}
pre{padding:14px;background:#f1f5f7;white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px}li{margin:8px 0}a{color:#196a8a}
</style><main>"""
    (output_dir / "report.html").write_text(page + "\n".join(rendered) + "</main></html>", encoding="utf-8")
    _write_json(sources, output_dir / "source_fingerprints.json")
    _write_json({"reference_date": data["reference_date"], **analysis["data_support"], "units": analysis["n_units"],
                 "bids": len(data["bids"]), "scenarios": analysis["n_scenarios"],
                 "boundary_test_metrics": tables["boundary_test_metrics"].to_dict(orient="records"),
                 "quote_test_metrics": tables["quote_test_metrics"].to_dict(orient="records"),
                 "validation": analysis["verification"], "network_clearing_performed": False,
                 "findings": findings, "limitations": limitations, "analysis_file": "analysis/analysis.json"}, output_dir / "summary.json")


def write_markdown_report(data: dict, generated: dict, config: dict, metrics: dict,
                          tables: dict, analysis: dict) -> Path:
    """共用报告导出时已同步写入Markdown，返回文件路径。"""
    path = Path(config["output_dir"]) / "report.md"
    if not path.exists():
        raise FileNotFoundError("请先调用write_report生成两种报告")
    return path


def analyze_results(output_dir: Path) -> dict:
    """可由主流水线调用，或独立CLI执行；仅更新分析表、图和报告。"""
    output_dir = Path(output_dir).resolve()
    data, generated, config, metrics, sources = read_results(output_dir)
    checks = verify_saved_results(data, generated, config)
    tables, analysis = build_analysis(data, generated, config, metrics, checks)
    actual_summary, actual_segments, actual_audit = read_actual_quotes(data)
    data["actual_quote_segments"] = actual_segments
    tables.update(actual_quote_summary=actual_summary, actual_quote_segments=actual_segments)
    actual_classes = classify_actual_quotes(generated.get("quote_classification_reference", pd.DataFrame()), actual_summary)
    if not actual_classes.empty:
        tables["actual_quote_strategy_classification"] = actual_classes
        data["actual_quote_strategy_classification"] = actual_classes
        actual_audit["posthoc_strategy_counts"] = actual_classes.actual_strategy.value_counts().to_dict()
        actual_audit["classification_reference"] = "frozen_original_day_ahead_condition_reference"
    sensitivity, sensitivity_summary = missing_history_sensitivity(
        generated.get("quote_missing_history_sensitivity", pd.DataFrame()), actual_summary)
    if not sensitivity.empty:
        tables["quote_missing_history_sensitivity"] = sensitivity
        tables["quote_missing_history_summary"] = sensitivity_summary
    tables.update(quote_backend_comparison(data, generated, metrics, tables))
    tables.update(catboost_prediction_analysis(data.get("quote_catboost_test_predictions", pd.DataFrame()), metrics))
    analysis["actual_quote_comparison"] = actual_audit
    destination = output_dir / "analysis"
    destination.mkdir(parents=True, exist_ok=True)
    _write_json(actual_audit, destination / "actual_quote_audit.json")
    for name, frame in tables.items():
        _write_csv(frame, destination / f"{name}.csv")
    # 保持已有报告读者使用的指标文件路径；内容均由同一个分析阶段生成。
    for name in ("boundary_test_metrics", "quote_test_metrics", "quote_history_horizon_metrics"):
        _write_csv(tables[name], output_dir / "models" / f"{name}.csv")
    _write_json(checks, destination / "saved_result_validation.json")
    _write_json(checks, output_dir / "scenarios" / "saved_csv_validation.json")
    _write_json(analysis, destination / "analysis.json")
    figures = create_figures(data, generated, output_dir)
    figures.extend(adaptive_prior_figures(metrics, tables, output_dir))
    figures.extend(quote_backend_figures(tables, output_dir))
    write_report(data, generated, config, metrics, sources, tables, analysis, figures)
    write_markdown_report(data, generated, config, metrics, tables, analysis)
    print(f"[结果分析] {len(checks)}项复核通过，{len(tables)}张分析表，{len(figures)}张图；"
          f"Markdown：{output_dir / 'report.md'}；HTML：{output_dir / 'report.html'}", flush=True)
    return analysis


def _strategy_probability_rows(value: pd.DataFrame | Path | str | None,
                               actual_required: bool) -> pd.DataFrame:
    """读取分类证据并检查每个机组日的三类概率，兼容Windows UTF-8 BOM。"""
    if value is None:
        return pd.DataFrame()
    frame = (value.copy() if isinstance(value, pd.DataFrame) else
             pd.read_csv(value, encoding="utf-8-sig", dtype={"unit_id": str, "date": str}, low_memory=False))
    if frame.empty:
        return frame
    required = {"date", "unit_id", "predicted_class", "horizon_days", "method",
                "prob_low", "prob_medium", "prob_high"}
    if actual_required:
        required.add("actual_class")
    if not required.issubset(frame):
        raise ValueError(f"分类证据缺少字段：{sorted(required-set(frame))}")
    probability = frame[["prob_low", "prob_medium", "prob_high"]].to_numpy(float)
    if (not np.isfinite(probability).all() or (probability < 0).any() or (probability > 1).any()
            or not np.allclose(probability.sum(1), 1., atol=1e-8, rtol=0)):
        raise ValueError("分类概率必须有限、在0至1内且逐行和为1。")
    labels = np.asarray(["low", "medium", "high"])
    if not np.array_equal(frame.predicted_class.to_numpy(str), labels[probability.argmax(1)]):
        raise ValueError("预测档位与三类概率最大值不一致。")
    if actual_required and not frame.actual_class.isin(labels).all():
        raise ValueError("历史评价必须有合法实际类别。")
    if not actual_required and "actual_class" in frame and frame.actual_class.notna().any():
        raise ValueError("事前预测表不应包含运行日真实档位。")
    if frame.duplicated(["date", "unit_id", "horizon_days", "method"]).any():
        raise ValueError("同一历史条件及方法下出现重复机组日，不能重复计入评价。")
    frame["horizon_days"] = pd.to_numeric(frame.horizon_days, errors="raise")
    if not frame.horizon_days.dropna().isin([1, 2, 4, 8]).all():
        raise ValueError("当前分类报告仅支持h=1、2、4、8及无历史条件。")
    return frame


def _strategy_classification_tables(frame: pd.DataFrame, split: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """独立按机组日等权重算指标和逐类可靠性，不读取任何生成曲线MAE。"""
    labels = ["low", "medium", "high"]
    rows, bins = [], []
    for (horizon, method), group in frame.groupby(["horizon_days", "method"], dropna=False, sort=False):
        truth = pd.Categorical(group.actual_class, categories=labels).codes
        probability = group[["prob_low", "prob_medium", "prob_high"]].to_numpy(float)
        prediction = probability.argmax(1)
        matrix = np.zeros((3, 3), dtype=int)
        np.add.at(matrix, (truth, prediction), 1)
        support, predicted = matrix.sum(1), matrix.sum(0)
        recall = np.divide(matrix.diagonal(), support, out=np.zeros(3), where=support > 0)
        f1 = np.divide(2.*matrix.diagonal(), support+predicted,
                       out=np.zeros(3), where=(support+predicted) > 0)
        row = {"split": split, "horizon_days": horizon, "method": method, "n_samples": len(group),
               "n_days": group.date.nunique(), "n_units": group.unit_id.nunique(),
               "accuracy": float(np.mean(truth == prediction)),
               "balanced_accuracy": float(recall[support > 0].mean()), "macro_f1": float(f1.mean()),
               "log_loss": float(-np.log(np.clip(probability[np.arange(len(group)), truth], 1e-15, 1.)).mean()),
               "brier_score": float(np.square(probability-np.eye(3)[truth]).sum(1).mean())}
        for index, label in enumerate(labels):
            row[f"recall_{label}"] = float(recall[index])
            row[f"count_{label}"] = int(support[index])
        rows.append(row)
        if split == "test" and method == "classifier" and horizon == 1:
            for index, label in enumerate(labels):
                assignment = np.minimum((probability[:, index]*10).astype(int), 9)
                for bin_id in range(10):
                    selected = assignment == bin_id
                    if selected.any():
                        bins.append({"class": label, "bin_lower": bin_id/10, "bin_upper": (bin_id+1)/10,
                                     "n_samples": int(selected.sum()),
                                     "mean_predicted_probability": float(probability[selected, index].mean()),
                                     "observed_class_frequency": float((truth[selected] == index).mean())})
    return pd.DataFrame(rows), pd.DataFrame(bins)


def write_strategy_prediction_report(output_dir: Path | str, metrics: dict,
                                     validation_rows: pd.DataFrame | Path | str,
                                     test_rows: pd.DataFrame | Path | str,
                                     predictions: pd.DataFrame | Path | str | None = None) -> dict:
    """独立生成事前档位分类报告；不修改既有森林/Transformer场景或报告。"""
    output_dir = Path(output_dir).resolve()
    destination, figure_dir = output_dir / "reports", output_dir / "reports/figures"
    figure_dir.mkdir(parents=True, exist_ok=True)
    validation = _strategy_probability_rows(validation_rows, True)
    test = _strategy_probability_rows(test_rows, True)
    forecast = _strategy_probability_rows(predictions, False)
    if validation.empty or test.empty:
        raise ValueError("分类报告需要完整验证与时间留出逐条预测，不能以训练分数代替。")
    if str(validation.date.max()) >= str(test.date.min()):
        raise ValueError("分类验证与时间留出的日期顺序不一致。")
    validation_metrics, _ = _strategy_classification_tables(validation, "validation")
    test_metrics, reliability = _strategy_classification_tables(test, "test")
    summary = pd.concat([validation_metrics, test_metrics], ignore_index=True)
    numeric_fields = ["accuracy", "balanced_accuracy", "macro_f1", "log_loss", "brier_score", "n_samples"]
    checked = 0
    for split, evaluated in (("validation", validation_metrics), ("test", test_metrics)):
        reference = pd.DataFrame(metrics.get(split, []))
        if reference.empty:
            raise ValueError(f"分类metrics缺少{split}指标。")
        paired = evaluated.merge(reference, on=["horizon_days", "method"], suffixes=("_readback", "_saved"),
                                 how="outer", indicator=True, validate="one_to_one")
        if not paired._merge.eq("both").all():
            raise ValueError(f"{split}指标条件与逐条概率记录不一致。")
        for name in numeric_fields:
            if not np.allclose(paired[name+"_readback"], paired[name+"_saved"], atol=1e-8, rtol=1e-8):
                raise ValueError(f"{split}的{name}与逐机组日独立重算不一致。")
            checked += 1
        rows = validation if split == "validation" else test
        for horizon, group in rows.groupby("horizon_days", dropna=False):
            sample_sets = [set(zip(part.date, part.unit_id)) for _, part in group.groupby("method")]
            if any(value != sample_sets[0] for value in sample_sets[1:]):
                raise ValueError("同一历史条件下不同方法的机组日集合不一致。")
    _write_csv(summary, destination / "strategy_classification_metrics.csv")
    _write_csv(reliability, destination / "strategy_probability_reliability.csv")
    audit = {"independent_numeric_checks": checked, "passed": True,
             "primary_sample_unit": "unit-day within each method and history horizon",
             "probability_calibrated": bool(metrics.get("probability_calibrated", False)),
             "test_unit_days": int(test[["date", "unit_id"]].drop_duplicates().shape[0]),
             "test_days": int(test.date.nunique()), "test_start": str(test.date.min()), "test_end": str(test.date.max())}
    _write_json(audit, destination / "strategy_report_readback.json")

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.sans-serif": ["Microsoft YaHei", "SimHei", "DejaVu Sans"],
                         "axes.unicode_minus": False, "font.size": 10})
    methods = {"classifier": "事前分类模型", "latest_quote_reclassified": "最近报价按当前条件重分类",
               "unit_frequency_prior": "训练期本机类别频率"}
    labels = ["low", "medium", "high"]
    chinese = [STRATEGY_LABELS[name] for name in labels]
    figures = []

    def save(fig, name: str) -> None:
        fig.savefig(figure_dir / name, dpi=160, bbox_inches="tight")
        plt.close(fig)
        figures.append(name)

    fig, axes = plt.subplots(1, 2, figsize=(10.5, 4.6), layout="constrained")
    for ax, method in zip(axes, ("classifier", "latest_quote_reclassified")):
        group = test.loc[test.horizon_days.eq(1) & test.method.eq(method)]
        matrix = pd.crosstab(group.actual_class, group.predicted_class).reindex(index=labels, columns=labels, fill_value=0).to_numpy()
        normalized = np.divide(matrix, matrix.sum(1, keepdims=True), out=np.zeros((3, 3)), where=matrix.sum(1, keepdims=True)>0)
        shown = ax.imshow(normalized, vmin=0, vmax=1, cmap="Blues")
        for i in range(3):
            for j in range(3):
                ax.text(j, i, f"{matrix[i, j]}\n{normalized[i, j]:.1%}", ha="center", va="center",
                        color="white" if normalized[i, j] > .55 else "#203040")
        ax.set(xticks=range(3), xticklabels=chinese, yticks=range(3), yticklabels=chinese,
               xlabel="事前预测类别", ylabel="事后实际类别", title=methods[method])
    fig.colorbar(shown, ax=axes, label="同一实际类别内比例", shrink=.85)
    fig.suptitle("固定历史留出：正常历史条件的混淆矩阵（h=1）")
    save(fig, "strategy_confusion_matrices.png")

    fig, axes = plt.subplots(1, 3, figsize=(12.5, 4.2), layout="constrained")
    palette = {"classifier": "#226998", "latest_quote_reclassified": "#d07b31", "unit_frequency_prior": "#737f86"}
    for ax, metric, title in zip(axes, ("accuracy", "macro_f1", "brier_score"),
                                  ("准确率（越高越好）", "宏平均F1（越高越好）", "三类Brier分数（越低越好）")):
        for method, group in test_metrics.groupby("method", sort=False):
            order = group.horizon_days.map({1: 0, 2: 1, 4: 2, 8: 3}).fillna(4)
            indices = np.argsort(order.to_numpy())
            ax.plot(order.iloc[indices], group[metric].iloc[indices], marker="o", label=methods.get(method, method), color=palette.get(method))
        ax.set(xticks=range(5), xticklabels=["0", "1", "3", "7", "无历史"], xlabel="连续缺最近报价日数", title=title)
        if metric != "brier_score":
            ax.set_ylim(0, 1.02)
        ax.grid(alpha=.2)
    axes[0].legend(fontsize=8, loc="best")
    fig.suptitle("同一冻结分类器的缺报压力测试；每个条件独立按机组日评价")
    save(fig, "strategy_history_comparison.png")

    fig, axes = plt.subplots(1, 3, figsize=(11, 4), layout="constrained")
    for ax, label in zip(axes, labels):
        bins = reliability.loc[reliability["class"].eq(label)]
        ax.plot([0, 1], [0, 1], "--", color="#888888", label="完全一致参考线")
        if not bins.empty:
            ax.plot(bins.mean_predicted_probability, bins.observed_class_frequency, color="#226998", alpha=.7)
            ax.scatter(bins.mean_predicted_probability, bins.observed_class_frequency,
                       s=18+85*np.sqrt(bins.n_samples/bins.n_samples.max()), color="#226998")
        ax.set(xlim=(0, 1), ylim=(0, 1), xlabel="分箱平均预测概率", ylabel="箱内实际类别频率", title=STRATEGY_LABELS[label])
        ax.grid(alpha=.2)
    fig.suptitle("正常历史条件的逐类概率可靠性；未额外校准，点大小反映样本量")
    save(fig, "strategy_probability_reliability.png")

    normal = test_metrics.loc[test_metrics.horizon_days.eq(1)].copy()
    classifier = normal.loc[normal.method.eq("classifier")].iloc[0]
    latest = normal.loc[normal.method.eq("latest_quote_reclassified")].iloc[0]
    if classifier.accuracy > latest.accuracy and classifier.macro_f1 > latest.macro_f1:
        verdict = "准确率和宏平均F1均高于最近报价重分类基线。"
    elif classifier.accuracy < latest.accuracy and classifier.macro_f1 < latest.macro_f1:
        verdict = "准确率和宏平均F1均略低于基线，尚无证据在档位识别上优于该基线。"
    else:
        verdict = "未同时提高准确率和宏平均F1，需结合各类召回率及概率评分判断，不能仅凭某一项宣布更优。"
    headings = {"method": "方法", "n_samples": "机组日数", "accuracy": "准确率", "balanced_accuracy": "平衡准确率",
                "macro_f1": "宏平均F1", "log_loss": "Log-loss", "brier_score": "Brier", "horizon_days": "历史间隔h",
                "recall_low": "偏低召回率", "recall_medium": "常规召回率", "recall_high": "偏高召回率"}
    columns = ["method", "n_samples", "accuracy", "balanced_accuracy", "macro_f1", "log_loss", "brier_score",
               "recall_low", "recall_medium", "recall_high"]

    def display(frame: pd.DataFrame, columns: list[str]) -> str:
        shown = frame[columns].copy()
        if "method" in shown:
            shown["method"] = shown.method.replace(methods)
        return _markdown_table(shown.rename(columns=headings))

    report = ["# 事前报价档位预测报告",
        f"固定历史留出：{audit['test_start']}至{audit['test_end']}，共{audit['test_days']}日、{audit['test_unit_days']:,}个机组日。主评价单位为机组日等权；不同缺报条件和不同方法反复使用同一批机组日，不能相加宣称扩大样本量。",
        "## 1. 正常历史条件下的结果",
        f"分类器准确率为{classifier.accuracy:.2%}、宏平均F1为{classifier.macro_f1:.3f}；最近报价按当天条件重分类基线分别为{latest.accuracy:.2%}和{latest.macro_f1:.3f}。"+verdict,
        display(normal, columns),
        "准确率统计预测档位与实际档位一致的比例；宏平均F1对三个类别等权，平衡准确率平均各实际类别召回率。类别数量不平衡时，应同时看常规类等少数类别，而不是只看总准确率。",
        "![正常历史条件混淆矩阵](figures/strategy_confusion_matrices.png)",
        "## 2. 预测对象、输入和时间隔离",
        "本次使用直方图梯度提升分类器（HistGradientBoostingClassifier）。输出为每个机组日的三类概率及最大概率档位；这是一项事前分类任务，与给定档位后生成完整报价曲线的任务分开。",
        "模型在报价发生前预测低、常规、高三档及其概率。类别是同一机组在当天原始日前竞价空间条件下相对于冻结参考的报价位置；不是仅按绝对价格分档，也不是先看到当天真实报价再替模型选档。真实报价仅用于训练标签和事后评价。",
        "输入包括当天日前边界、机组信息及截止日以前可见的历史报价状态；不使用当天真实报价、实际边界或实际竞价空间误差。历史训练标签使用因果时间外推参考，验证期用训练期参考，测试期用训练加验证期参考。验证集选择分类参数，测试期评价冻结方案。",
        "本次先用正常历史条件h=1训练分类器；h=2、4、8和完全无历史是同一模型的压力测试，不是分别为每种缺报重新拟合。h=1表示截至前一日的报价可见；h=2、4、8分别缺最近1、3、7日。实际可见的最近记录可能更早，不能把日历截止日当作保证有报价。",
        "这一固定历史留出已被之前的报价生成模型及结构开发反复查看，不是新的盲测。时间隔离可以防止单次拟合读取未来，但不能消除开发过程对该时期结果的了解；泛化结论仍需新运行日检验。",
        "参数选择记录：`"+json.dumps(metrics.get("selection", {}).get("selected_parameters", {}), ensure_ascii=False)+"`。选择依据为验证期Log-loss，未用测试期准确率反向选参数。",
        "## 3. 缺报条件与基线",
        "最近报价基线把最近可见真实报价均价放入当天原始日前条件的冻结阈值中重新分类，不直接沿用历史日的类别；无可见报价时使用训练期类别频率回退。本机频率基线只使用相应训练阶段的信息。各方法在同一历史条件下使用同一批机组日。",
        display(test_metrics, ["horizon_days"]+columns[:7]),
        "![缺报条件指标与基线](figures/strategy_history_comparison.png)",
        "## 4. 概率含义与可靠性",
        "三类概率逐行和为1，但本次未额外进行概率校准，不能把例如0.8直接解释为已验证的80%真实发生频率。可靠性图按每类预测概率分成10个等宽箱，比较箱内平均概率与事后实际频率；点大小反映箱内样本数，明细另存CSV。图是诊断，不会反向校准或改变模型。",
        "Brier为三类预测概率与真实one-hot标签的平方差之和，再对机组日平均，范围0至2，越低越好。Log-loss为真实类别概率的负对数均值，计算时只将该概率限制到[1e-15,1]。最近报价基线有记录时输出one-hot；错误预测会受到很大Log-loss惩罚。这个惩罚可复核，但不能据此声称分类器概率已经校准。",
        "![逐类概率可靠性诊断](figures/strategy_probability_reliability.png)",
        "## 5. 与报价曲线生成的关系",
        "本报告评价事前档位选择。此前按当天真实所属类选择生成曲线所得的报价MAE使用了事后标签，不能拿来充当本分类器的部署表现。档位预测正确也不保证对应报价曲线准确；分类概率也没有自动变成15组边界加报价场景的联合发生概率。若后续串联曲线生成，还需独立评价事前选档后的完整价格和申报范围误差。"]
    normal_rows = test.loc[test.horizon_days.eq(1) & test.method.eq("classifier")].copy()
    transition_columns = {"latest_reclassified_index", "latest_quote_offer_price"}
    if transition_columns.issubset(normal_rows):
        has_history = (np.isfinite(pd.to_numeric(normal_rows.latest_quote_offer_price, errors="coerce"))
                       & normal_rows.latest_reclassified_index.isin([0, 1, 2]))
        if "history_count" in normal_rows:
            has_history &= normal_rows.history_count.gt(0)
        if "cold_start" in normal_rows:
            has_history &= ~normal_rows.cold_start.astype(bool)
        if "last_quote_date" in normal_rows:
            has_history &= normal_rows.last_quote_date.notna()
        eligible = normal_rows.loc[has_history].copy()
        if not eligible.empty:
            actual = pd.Categorical(eligible.actual_class, categories=labels).codes
            latest_index = eligible.latest_reclassified_index.to_numpy(int)
            eligible["change_group"] = np.where(actual != latest_index, "相对近期报价改档", "相对近期报价保持")
            eligible["classifier_correct"] = eligible.predicted_class.eq(eligible.actual_class)
            eligible["latest_baseline_correct"] = actual == latest_index
            transitions = eligible.groupby("change_group", sort=False).agg(
                n_unit_days=("unit_id", "size"), classifier_accuracy=("classifier_correct", "mean"),
                latest_baseline_accuracy=("latest_baseline_correct", "mean")).reset_index()
            transitions["fraction_of_eligible"] = transitions.n_unit_days/len(eligible)
            _write_csv(transitions, destination / "strategy_transition_diagnostics.csv")
            changed = eligible.loc[eligible.change_group.eq("相对近期报价改档")]
            kept = eligible.loc[eligible.change_group.eq("相对近期报价保持")]
            if not changed.empty and not kept.empty:
                report.insert(4, f"关键限制：在有可见历史的样本中，{len(changed)}个机组日的实际档位相对于最近可见报价在当天阈值下的类别发生变化，分类器仅预测正确{int(changed.classifier_correct.sum())}个（{changed.classifier_correct.mean():.2%}）；另{len(kept)}个保持样本正确{int(kept.classifier_correct.sum())}个（{kept.classifier_correct.mean():.2%}）。总体高准确率主要依靠保持样本，当前结果不能证明已能有效预测这些策略变化。")
            transition_text = ["### 保持与改档的事后诊断",
                f"正常历史留出中，{len(eligible)}个机组日存在可见近期真实报价，另有{len(normal_rows)-len(eligible)}个无可见报价的样本不混入改档统计。这里先把最近报价放入当天原始日前条件的阈值中重分类，再比较当天实际档位；不是比较最近历史日原来所属的类别。",
                _markdown_table(transitions.rename(columns={"change_group": "样本组", "n_unit_days": "机组日数",
                    "classifier_accuracy": "分类器准确率", "latest_baseline_accuracy": "最近报价基线准确率",
                    "fraction_of_eligible": "有可见报价样本占比"})),
                "保持组和改档组由事后实际档位定义，因此最近报价基线在两组分别为100%和0%，这是分组定义本身，不是独立发现的优势。分类器在改档组的准确率有助于检查是否识别了新类别，但部署时不知道样本属于哪组；总体高准确率也可能主要来自保持组。",
                "[保持/改档诊断明细](strategy_transition_diagnostics.csv)"]
            insert_at = report.index("## 2. 预测对象、输入和时间隔离")
            report[insert_at:insert_at] = transition_text
    if not forecast.empty:
        primary = forecast.loc[forecast.method.eq("classifier")].copy()
        if primary.horizon_days.eq(1).any():
            primary = primary.loc[primary.horizon_days.eq(1)]
        elif primary.horizon_days.notna().any():
            primary = primary.loc[primary.horizon_days.eq(primary.horizon_days.min())]
        if not primary.empty:
            primary = primary.loc[primary.date.eq(primary.date.max())].copy()
            primary["maximum_probability"] = primary[["prob_low", "prob_medium", "prob_high"]].max(1)
            uncertain = primary.sort_values(["maximum_probability", "unit_id"]).head(12)
            fig, ax = plt.subplots(figsize=(9, max(4.5, len(uncertain)*.32)), layout="constrained")
            left = np.zeros(len(uncertain))
            for label, color in zip(labels, ("#447eb0", "#58a66a", "#dc9040")):
                values = uncertain["prob_"+label].to_numpy()
                ax.barh(np.arange(len(uncertain)), values, left=left, color=color, label=STRATEGY_LABELS[label])
                left += values
            unit_labels = uncertain.unit_name if "unit_name" in uncertain else uncertain.unit_id
            ax.set(yticks=np.arange(len(uncertain)), yticklabels=unit_labels, xlim=(0, 1), xlabel="未额外校准的模型概率",
                   title=f"{primary.date.iloc[0]}：最大类别概率最低的{len(uncertain)}台机组")
            ax.invert_yaxis()
            ax.legend(ncol=3, loc="upper center", bbox_to_anchor=(.5, -.12), fontsize=8)
            save(fig, "strategy_forecast_probabilities.png")
            horizon_label = "无历史" if pd.isna(primary.horizon_days.iloc[0]) else f"h={int(primary.horizon_days.iloc[0])}"
            report.extend(["## 6. 新日事前预测", f"运行日{primary.date.iloc[0]}共{len(primary)}台机组，历史条件为{horizon_label}；下图仅按模型最大类别概率选出最不确定的机组，不根据当天实际报价筛选。预测表不含当天真实类别，因此这里不报告当日准确率。",
                "![新日最不确定机组的三类概率](figures/strategy_forecast_probabilities.png)"])
    report.extend(["## 7. 核对与证据",
        f"分析程序从逐条概率独立复算验证/测试的6项数值指标，共{checked}项对照通过；同时检查概率合法性、最大概率档位、重复机组日及同条件方法样本集合。",
        "[完整指标](strategy_classification_metrics.csv) · [可靠性分箱样本量](strategy_probability_reliability.csv) · [报告读回核验](strategy_report_readback.json)"])
    stage_audit = pd.DataFrame(metrics.get("stage_audit", []))
    if not stage_audit.empty:
        stage_columns = [name for name in ("stage", "training_start", "training_end", "n_reference_rows",
                                           "n_labeled_training_rows", "warmup_rows_excluded") if name in stage_audit]
        report.append(_markdown_table(stage_audit[stage_columns].rename(columns={
            "stage": "训练阶段", "training_start": "训练起日", "training_end": "训练止日",
            "n_reference_rows": "参考报价条数", "n_labeled_training_rows": "有监督标签条数", "warmup_rows_excluded": "暖启动排除条数"})))
    evidence = []
    for relative, label in (("models/metrics.json", "冻结训练指标与选参记录"),
                            ("models/validation_predictions.csv", "验证逐机组日概率"),
                            ("models/test_predictions.csv", "留出逐机组日概率"),
                            ("models/training_labels.csv", "历史因果标签"),
                            ("inputs/forecast.csv", "本次日前输入")):
        if (output_dir / relative).exists():
            evidence.append(f"[{label}](../{relative})")
    evidence.extend(f"[运行日概率：{path.stem}](../forecasts/{path.name})" for path in sorted((output_dir / "forecasts").glob("strategy_probabilities_*.csv")))
    if evidence:
        report.append(" · ".join(evidence))
    path = destination / "strategy_prediction_report.md"
    path.write_text("\n\n".join(report)+"\n", encoding="utf-8")
    return {"report_path": str(path), "figure_paths": [str(figure_dir/name) for name in figures],
            "readback_audit": audit}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=TASK_DIR / "outputs" / "baseline")
    args = parser.parse_args()
    analyze_results(args.output_dir)


if __name__ == "__main__":
    main()
