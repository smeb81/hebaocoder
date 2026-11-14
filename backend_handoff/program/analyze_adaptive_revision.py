"""复核自适应报价融合的完整曲线结果并生成报告，不训练或改写模型。

输入 evaluation/{validation,test}/matched_predictions.csv 和选模记录；
输出 analysis/ 中的聚合、配对日期块 bootstrap、可编辑图及 report.md。
统计仅使用完整解码后的曲线误差，均价误差单独列出。
"""
from __future__ import annotations

import argparse
import hashlib
import html
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace

# Limit Windows BLAS memory use before importing numerical libraries.
for _thread_variable in ['OPENBLAS_NUM_THREADS','MKL_NUM_THREADS','OMP_NUM_THREADS','NUMEXPR_NUM_THREADS']:
    os.environ[_thread_variable] = '1'

import numpy as np
import pandas as pd

PROJECT = Path(__file__).resolve().parents[1]
METHODS = ['pure_ml', 'fixed_k4', 'legacy_k16', 'fixed_k64', 'pure_prior',
           'recent_correlated_mse', 'recent_mae_grid']
LABELS = {'pure_ml': '位置仅 ML', 'fixed_k4': '固定 k=4', 'legacy_k16': '原方案 k=16',
          'fixed_k64': '固定 k=64', 'pure_prior': '位置仅先验',
          'recent_correlated_mse': '相关 MSE 自适应', 'recent_mae_grid': 'MAE 网格自适应'}
HORIZONS = [1, 2, 4, 8, -1]
H_LABELS = {1: 'h=1', 2: 'h=2', 4: 'h=4', 8: 'h=8', -1: '无运行时历史'}
SPLIT_LABELS = {'validation': '验证集', 'test': '测试集'}
CLASS_LABELS = {'low': '低', 'medium': '中', 'high': '高'}
REQUIRED = ['split', 'date', 'unit_id', 'method', 'horizon', 'strategy', 'actual_width_mw',
            'matched_curve_mae_price', 'score_error', 'signed_score_error', 'compatible',
            'position_model_weight', 'history_age_days', 'train_end']


def digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024*1024), b''):
            hasher.update(block)
    return hasher.hexdigest()


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8-sig'))


def render_report_html(markdown: str, title: str) -> str:
    """Render the report's small Markdown subset without optional packages.

    All input is escaped before adding supported inline markup. This renderer
    handles only the headings, paragraphs, tables, links, figures, lists and
    fenced code emitted below; it does not execute raw HTML.
    """
    def inline(value: str) -> str:
        value = html.escape(value)
        value = re.sub(r'`([^`]+)`', r'<code>\1</code>', value)
        value = re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', value)
        value = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', r'<a href="\2">\1</a>', value)
        return value

    lines = markdown.splitlines()
    body, index = [], 0
    while index < len(lines):
        line = lines[index].strip()
        if not line:
            index += 1
            continue
        if line.startswith('```'):
            code = []
            index += 1
            while index < len(lines) and not lines[index].strip().startswith('```'):
                code.append(lines[index])
                index += 1
            body.append('<pre><code>'+html.escape('\n'.join(code))+'</code></pre>')
            index += 1
            continue
        heading = re.match(r'^(#{1,6})\s+(.*)$', line)
        if heading:
            level, text = len(heading[1]), heading[2]
            body.append(f'<h{level}>'+inline(text)+f'</h{level}>')
        elif line.startswith('|'):
            rows = []
            while index < len(lines) and lines[index].strip().startswith('|'):
                rows.append([cell.strip() for cell in lines[index].strip().strip('|').split('|')])
                index += 1
            if len(rows) < 2 or not all(re.fullmatch(r':?-+:?', cell.replace(' ','')) for cell in rows[1]):
                raise ValueError('报告出现不能识别的 Markdown 表格')
            head = '<tr>'+''.join('<th>'+inline(cell)+'</th>' for cell in rows[0])+'</tr>'
            cells = ['<tr>'+''.join('<td>'+inline(cell)+'</td>' for cell in row)+'</tr>' for row in rows[2:]]
            body.append('<div class="table-scroll"><table><thead>'+head+'</thead><tbody>'+''.join(cells)+'</tbody></table></div>')
            continue
        elif line.startswith('- '):
            items = []
            while index < len(lines) and lines[index].strip().startswith('- '):
                items.append('<li>'+inline(lines[index].strip()[2:])+'</li>')
                index += 1
            body.append('<ul>'+''.join(items)+'</ul>')
            continue
        elif (figure := re.fullmatch(r'!\[([^\]]*)\]\(([^)]+)\)', line)):
            body.append('<figure><img src="'+html.escape(figure[2],quote=True)+'" alt="'+html.escape(figure[1],quote=True)+'"></figure>')
        else:
            paragraph = [line]
            while index+1 < len(lines) and lines[index+1].strip():
                following = lines[index+1].strip()
                if following.startswith(('#','|','- ','```','![')):
                    break
                index += 1
                paragraph.append(following)
            text = ' '.join(paragraph)
            if text.startswith('*') and text.endswith('*') and not text.startswith('**'):
                body.append('<p class="caption">'+inline(text[1:-1])+'</p>')
            else:
                body.append('<p>'+inline(text)+'</p>')
        index += 1
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><title>'+html.escape(title)+'</title>'
        '<style>body{font:16px/1.75 "Microsoft YaHei",sans-serif;max-width:1250px;margin:32px auto;padding:0 24px;color:#263746}'
        'h1{font-size:28px}h2{margin-top:38px;border-bottom:1px solid #dce2e7;padding-bottom:8px}h3{margin-top:26px}'
        '.table-scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px;margin:18px 0}'
        'th,td{padding:8px 12px;border-bottom:1px solid #dce2e7;text-align:right;white-space:nowrap}th:first-child,td:first-child{text-align:left}'
        'a{color:#20679b}pre{overflow-x:auto;padding:18px;background:#f4f6f8;line-height:1.6}code{font-family:Consolas,monospace}'
        'figure{margin:24px 0}img{max-width:100%;height:auto}.caption{color:#526371;font-size:14px}</style></head><body>'
        +''.join(body)+'</body></html>')


def audit_experiment_sources(output: Path, selection: dict) -> dict:
    """Reject partial or mixed-version evidence before aggregating a report."""
    specification_path = output/'experiment_specification.json'
    specification = read_json(specification_path)
    context_keys = ('prepared_signature','fit_key','prediction_source_sha256',
                    'calibration_sha256','baseline_sha256')
    evidence_paths = [specification_path]
    for key in context_keys:
        if key not in selection or selection[key] != specification.get(key):
            raise ValueError(f'选模与实验定义的来源不一致：{key}')
    for name, expected in specification['prediction_source_sha256'].items():
        if digest(PROJECT/'program'/name) != expected:
            raise ValueError(f'结果对应的预测程序已改变：{name}；请恢复或重跑完整阶段')
    calibration = output/'calibration/legacy_prior_forward_calibration.csv'
    if digest(calibration) != specification['calibration_sha256']:
        raise ValueError('校准文件与保存的阶段来源不一致')
    baseline = Path(specification['baseline'])/'models/model_bundle.joblib'
    if digest(baseline) != specification['baseline_sha256']:
        raise ValueError('复用的基线模型已改变')
    for split in ['validation','test']:
        folder = output/'evaluation'/split
        path = folder/'stage_audit.json'
        stage = read_json(path)
        if stage.get('status') != 'complete':
            raise ValueError(f'{split} 尚未完成，不能生成最终报告')
        for key in context_keys:
            if stage.get(key) != specification.get(key):
                raise ValueError(f'{split} 阶段来源不一致：{key}')
        if (pd.Timestamp(stage['train_end']) >= pd.Timestamp(stage['target_start'])
                or pd.Timestamp(stage['risk_max_date']) >= pd.Timestamp(stage['target_start'])):
            raise ValueError(f'{split} 的模型或风险记录未严格早于评价窗口')
        if (not stage.get('risk_excludes_target_split')
                or stage.get('test_used_for_selection') is not False):
            raise ValueError(f'{split} 未通过时间隔离声明')
        summary = read_json(folder/'metrics.json')
        if len(summary) != len(METHODS)*len(HORIZONS):
            raise ValueError(f'{split} 汇总条目不完整')
        if any(row.get('prediction_key') != stage['prediction_key'] for row in summary):
            raise ValueError(f'{split} 汇总混用了不同版本预测')
        if split == 'validation' and selection.get('prediction_key') != stage['prediction_key']:
            raise ValueError('选模结果未对应当前完整验证结果')
        evidence_paths.extend([path,folder/'metrics.json',folder/'metrics.csv'])
    reproduction_path = output/'evaluation/test/baseline_reproduction.json'
    reproduction = read_json(reproduction_path)
    if (not reproduction.get('passed') or reproduction.get('selection_frozen') != selection
            or reproduction['absolute_difference'] >= reproduction['tolerance']):
        raise ValueError('测试基线未复现或冻结选择记录发生改变')
    evidence_paths.append(reproduction_path)
    return {'stage_contexts_consistent':True,'prediction_sources_current':True,
            'calibration_source_unchanged':True,'baseline_source_unchanged':True,
            'baseline_reproduction_passed':True,
            'evidence_sha256':{str(path.relative_to(output)):digest(path) for path in evidence_paths}}


def as_bool(values: pd.Series) -> pd.Series:
    if values.dtype == bool:
        return values
    result = values.astype(str).str.lower().map({'true': True, 'false': False, '1': True, '0': False})
    if result.isna().any():
        raise ValueError('布尔列含不能识别的值')
    return result.astype(bool)


def read_predictions(path: Path, split: str) -> pd.DataFrame:
    columns = pd.read_csv(path, nrows=0).columns
    missing = set(REQUIRED)-set(columns)
    if missing:
        raise ValueError(f'{path.name} 缺少字段：{sorted(missing)}')
    data = pd.read_csv(path, usecols=REQUIRED, dtype={'unit_id': str}, low_memory=False)
    data['horizon'] = data.horizon.fillna(-1).astype(int)
    data['compatible'] = as_bool(data.compatible)
    if data.empty or set(data.split) != {split} or set(data.method) != set(METHODS):
        raise ValueError(f'{split} 数据为空、分区不一致或未包含预先确定的全部7个候选')
    if set(data.horizon) != set(HORIZONS) or not set(data.strategy) <= set(CLASS_LABELS):
        raise ValueError('历史条件或真实策略标签不完整')
    if data.duplicated(['date','unit_id','method','horizon']).any():
        raise ValueError('存在重复机组日/候选/历史条件')
    numeric = data[['actual_width_mw','matched_curve_mae_price','score_error',
                    'signed_score_error','position_model_weight']].to_numpy(float)
    if (not np.isfinite(numeric).all() or (numeric[:, :3] < 0).any()
            or (numeric[:, 0] <= 0).any() or (numeric[:, 4] < -1e-10).any()
            or (numeric[:, 4] > 1+1e-10).any()):
        raise ValueError('误差、申报宽度或融合权重无效')
    if (pd.to_datetime(data.train_end) >= pd.to_datetime(data.date)).any():
        raise ValueError('评估模型使用了目标日或之后的数据')
    # Every method and every horizon must retain exactly the same unit-days.
    base = data[(data.method == 'legacy_k16') & (data.horizon == 1)].set_index(['date','unit_id']).sort_index()
    for _, part in data.groupby(['method','horizon'], observed=True):
        actual = part.set_index(['date','unit_id']).sort_index()
        if not actual.index.equals(base.index) or not np.array_equal(actual.strategy, base.strategy):
            raise ValueError('候选/历史条件使用了不同的样本或真实类别')
        if not np.allclose(actual.actual_width_mw, base.actual_width_mw, atol=1e-9, rtol=0):
            raise ValueError('候选之间的实际申报宽度不一致')
    return data


def aggregate(data: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    rows = []
    for key, part in data.groupby(keys, dropna=False, observed=True, sort=True):
        if not isinstance(key, tuple):
            key = (key,)
        width = part.actual_width_mw.to_numpy(float)
        weight = part.position_model_weight.to_numpy(float)
        rows.append({**dict(zip(keys, key)), 'n_unit_days': len(part), 'n_days': part.date.nunique(),
            'n_units': part.unit_id.nunique(), 'actual_width_sum_mw': width.sum(),
            'curve_mw_weighted_mae_price': np.average(part.matched_curve_mae_price, weights=width),
            'curve_equal_unitday_mae_price': part.matched_curve_mae_price.mean(),
            'mean_mw_weighted_mae_price': np.average(part.score_error, weights=width),
            'mean_equal_unitday_mae_price': part.score_error.mean(),
            'mean_mw_weighted_bias_price': np.average(part.signed_score_error, weights=width),
            'mean_ml_weight': weight.mean(), 'weight_q05': np.quantile(weight,.05),
            'weight_median': np.median(weight), 'weight_q95': np.quantile(weight,.95),
            'fraction_pure_prior': np.mean(weight <= 1e-10),
            'fraction_pure_ml': np.mean(weight >= 1-1e-10)})
    return pd.DataFrame(rows)


def audit_curve_arrays(output: Path, data: pd.DataFrame) -> pd.DataFrame:
    """逐文件重算全部70套解码数组；任何时刻仅保留一套预测曲线。"""
    records = []
    for split in ['validation','test']:
        folder = output/'evaluation'/split
        with np.load(folder/'actual_curves.npz',allow_pickle=False) as archive:
            actual = archive['curves']
            actual_dates,actual_units = archive['date'],archive['unit_id']
            actual_classes = archive['actual_strategy_index'].astype(int)
            actual_qmin,actual_qmax = archive['qmin'],archive['qmax']
            actual_width = actual_qmax-actual_qmin
        saved_metrics = {(row['method'],int(row['horizon'])):row for row in read_json(folder/'metrics.json')}
        keys = pd.MultiIndex.from_arrays([actual_dates,actual_units],names=['date','unit_id'])
        n = len(actual)
        for method in METHODS:
            for horizon in HORIZONS:
                path = folder/'curves'/f'{method}_h{horizon}.npz'
                rows = data[(data.split==split)&(data.method==method)&(data.horizon==horizon)].set_index(['date','unit_id']).loc[keys]
                with np.load(path,allow_pickle=False) as archive:
                    predicted,scores = archive['curves'],archive['target_scores']
                    qmin,qmax = archive['qmin'],archive['qmax']
                    weights = archive['model_weight']
                    identities = (np.array_equal(archive['date'],actual_dates)
                        and np.array_equal(archive['unit_id'],actual_units)
                        and np.array_equal(archive['actual_strategy_index'],actual_classes))
                if predicted.shape != (3,n,actual.shape[1]) or not identities:
                    raise ValueError(f'{path.name} 数组形状或样本顺序不一致')
                chosen = predicted[actual_classes,np.arange(n)]
                curve_error = np.abs(chosen-actual).mean(1)
                signed_mean_error = chosen.mean(1)-actual.mean(1)
                curve_diff = float(np.max(np.abs(curve_error-rows.matched_curve_mae_price.to_numpy())))
                mean_diff = float(np.max(np.abs(signed_mean_error-rows.signed_score_error.to_numpy())))
                weight_diff = float(np.max(np.abs(weights[actual_classes,np.arange(n)]-rows.position_model_weight.to_numpy())))
                mean_shape_diff = float(np.max(np.abs(predicted.mean(2)-scores)))
                qmin_error = np.abs(qmin[actual_classes,np.arange(n)]-actual_qmin)
                qmax_error = np.abs(qmax[actual_classes,np.arange(n)]-actual_qmax)
                quantity_metrics = {
                    'matched_qmin_mae_mw':float(qmin_error.mean()),
                    'matched_qmax_mae_mw':float(qmax_error.mean()),
                    'matched_qmin_mw_weighted_mae_mw':float(np.average(qmin_error,weights=actual_width)),
                    'matched_qmax_mw_weighted_mae_mw':float(np.average(qmax_error,weights=actual_width))}
                quantity_difference = max(abs(value-saved_metrics[(method,horizon)][key])
                    for key,value in quantity_metrics.items())
                checks = {'identities_equal':identities,'csv_curve_errors_reproduced':curve_diff<1e-7,
                    'csv_mean_errors_reproduced':mean_diff<1e-7,'csv_weights_reproduced':weight_diff<1e-10,
                    'quantity_errors_reproduced':quantity_difference<1e-7,
                    'actual_mw_widths_equal':bool(np.allclose(actual_width,rows.actual_width_mw,atol=1e-9,rtol=0)),
                    'mean_shape_consistent':mean_shape_diff<1e-7,'finite_curves':bool(np.isfinite(predicted).all()),
                    'monotone_curves':bool((np.diff(predicted,axis=2)>=-1e-8).all()),
                    'ordered_strategy_scores':bool(np.isfinite(scores).all() and (np.diff(scores,axis=0)>=-1e-8).all()),
                    'bounded_all_class_weights':bool(np.isfinite(weights).all() and (weights>=-1e-10).all() and (weights<=1+1e-10).all()),
                    'valid_quantities':bool(np.isfinite(qmin).all() and np.isfinite(qmax).all() and (qmin>=-1e-8).all() and (qmax>qmin).all())}
                records.append({'split':split,'method':method,'horizon':horizon,'n_unit_days':n,
                    'curve_error_max_difference':curve_diff,'mean_error_max_difference':mean_diff,
                    'weight_max_difference':weight_diff,'mean_shape_max_difference':mean_shape_diff,
                    'quantity_error_max_difference':quantity_difference,
                    'recomputed_curve_mw_weighted_mae':float(np.average(curve_error,weights=actual_width)),
                    **checks,'all_passed':all(checks.values()),'curve_array_sha256':digest(path)})
                if not all(checks.values()):
                    raise ValueError(f'{split}/{method}/h={horizon} 独立数组核验失败：{checks}')
                del predicted,scores,qmin,qmax,weights,chosen
        print(f'{split} 全部35套完整曲线数组独立核验通过',flush=True)
    return pd.DataFrame(records)


def paired_statistics(data: pd.DataFrame, selected: str, reps: int, seed: int, block_days: int):
    """配对重采样完整日历日期块；同日全部机组一起进入，缺测日期贡献为0。

    非循环 moving-block bootstrap：所有可用连续7日历日窗口均可抽取，
    拼接后截至原日历跨度。CI 为条件于已选方法的回顾性百分位区间。
    """
    results, daily_records = [], []
    for split_index, (split, split_data) in enumerate(data.groupby('split', sort=True)):
        dates = pd.date_range(split_data.date.min(), split_data.date.max(), freq='D')
        span = len(dates)
        if span < block_days:
            raise ValueError('日期跨度小于 bootstrap 块长度')
        rng = np.random.default_rng(seed+split_index)
        starts = rng.integers(0, span-block_days+1, size=(reps, math.ceil(span/block_days)))
        draws = (starts[...,None]+np.arange(block_days)).reshape(reps,-1)[:,:span]
        for horizon in HORIZONS:
            part = split_data[split_data.horizon == horizon]
            chosen = part[part.method == selected].set_index(['date','unit_id'])
            for reference in ['legacy_k16','pure_prior']:
                other = part[part.method == reference].set_index(['date','unit_id'])
                matched = chosen[['actual_width_mw','matched_curve_mae_price']].join(
                    other[['matched_curve_mae_price']], rsuffix='_reference', validate='one_to_one')
                if matched.isna().any().any():
                    raise ValueError('配对比较丢失机组日')
                matched['loss_delta_mw'] = matched.actual_width_mw*(matched.matched_curve_mae_price-matched.matched_curve_mae_price_reference)
                matched['selected_loss_mw'] = matched.actual_width_mw*matched.matched_curve_mae_price
                matched['reference_loss_mw'] = matched.actual_width_mw*matched.matched_curve_mae_price_reference
                daily = matched.reset_index().groupby('date').agg(
                    n_unit_days=('unit_id','size'), width=('actual_width_mw','sum'),
                    delta=('loss_delta_mw','sum'), chosen=('selected_loss_mw','sum'),
                    reference=('reference_loss_mw','sum'))
                daily.index = pd.to_datetime(daily.index)
                full = daily.reindex(dates, fill_value=0)
                sampled_width = full.width.to_numpy()[draws].sum(1)
                if (sampled_width <= 0).any():
                    raise ValueError('bootstrap 抽样没有任何有效机组日')
                distribution = full.delta.to_numpy()[draws].sum(1)/sampled_width
                delta = daily.delta.sum()/daily.width.sum()
                lower, upper = np.quantile(distribution,[.025,.975])
                daily_delta = daily.delta/daily.width
                results.append({'split':split,'horizon':horizon,'selected_method':selected,
                    'reference_method':reference,'n_days':len(daily),'n_calendar_days':span,
                    'n_unit_days':int(daily.n_unit_days.sum()),'paired_delta_curve_mae':delta,
                    'ci_95_lower':lower,'ci_95_upper':upper,'days_improved':int((daily_delta < -1e-9).sum()),
                    'days_worsened':int((daily_delta > 1e-9).sum()),'bootstrap_replicates':reps,
                    'block_calendar_days':block_days,'seed':seed+split_index,
                    'interpretation':'Retrospective paired moving-calendar-block percentile interval; selection uncertainty not included'})
                for day, row in daily.iterrows():
                    daily_records.append({'split':split,'horizon':horizon,'selected_method':selected,
                        'reference_method':reference,'date':day.strftime('%Y-%m-%d'),
                        'n_unit_days':int(row.n_unit_days),'actual_width_sum_mw':row.width,
                        'selected_curve_mae':row.chosen/row.width,'reference_curve_mae':row.reference/row.width,
                        'paired_delta_curve_mae':row.delta/row.width})
    return pd.DataFrame(results), pd.DataFrame(daily_records)


def table_markdown(table: pd.DataFrame, decimals: int = 2) -> str:
    def render(value):
        if pd.isna(value):
            return '—'
        if isinstance(value,(float,np.floating)):
            return f'{value:.{decimals}f}'
        return str(value).replace('|','／').replace('\n',' ')
    lines = ['| '+' | '.join(map(str,table.columns))+' |', '| '+' | '.join(['---']*len(table.columns))+' |']
    lines.extend('| '+' | '.join(render(x) for x in row)+' |' for row in table.itertuples(index=False,name=None))
    return '\n'.join(lines)


def comparison_table(metrics: pd.DataFrame, split: str) -> pd.DataFrame:
    part = metrics[metrics.split == split]
    table = part.pivot(index='method',columns='horizon',values='curve_mw_weighted_mae_price').reindex(METHODS)[HORIZONS]
    table['h=1/4/无历史平均'] = table[[1,4,-1]].mean(axis=1)
    table.index = [LABELS[x] for x in table.index]
    table.columns = [H_LABELS.get(x,x) for x in table.columns]
    return table.rename_axis('方法').reset_index()


def refresh_saved_scenario_checks(output: Path) -> dict:
    """Read back this run's CSV/NPZ artifacts without loading any model.

    The general reader additionally assumes the older report metric schema, so
    reconstruct only the inputs needed by its independent export validator.
    This path is shared by the training and future-day inference reports.
    """
    from analyze import verify_saved_results
    prepared,scenarios = output/'prepared',output/'scenarios'
    def read_csv(path: Path) -> pd.DataFrame:
        return pd.read_csv(path,encoding='utf-8-sig',low_memory=False,
            dtype={'unit_id':str,'bid_id':str,'date':str})
    with np.load(prepared/'prepared_arrays.npz',allow_pickle=False) as stored:
        data = {key:stored[key] for key in ['reference_da','reference_date','errors']}
    data['reference_date'] = str(data['reference_date'].item())
    data['units'] = read_csv(prepared/'unit_registry.csv')
    generated = {key:read_csv(scenarios/filename) for key,filename in [
        ('boundaries','boundary_scenarios.csv'),('bids','bid_scenarios.csv'),
        ('scores','unit_quote_summary.csv'),('manifest','scenario_manifest.csv'),
        ('hourly','indicative_supply_stack.csv'),('quantiles','error_quantiles.csv')]}
    generated['audit'] = read_json(scenarios/'validation.json')
    with np.load(scenarios/'scenario_arrays.npz',allow_pickle=False) as stored:
        generated['scenario'] = stored['scenario'] if 'scenario' in stored else stored['rt']
        for key in ['rt','quote_grids','boundary_weights','rt_initial']:
            if key in stored:
                generated[key] = stored[key]
        if not np.array_equal(stored['units'],data['units'].unit_id.to_numpy(str)):
            raise ValueError('场景 NPZ 与机组注册表顺序不一致')
        if not np.allclose(stored['da'],data['reference_da'],rtol=0,atol=1e-7):
            raise ValueError('场景 NPZ 与原始日前输入不一致')
    config = read_json(output/'effective_config.json')
    reference = read_csv(prepared/'reference_day_ahead.csv').sort_values('hour')
    columns = ['da_load','da_hydro','da_renewable','da_net_import']
    reference_matches = (len(reference)==24 and set(reference.hour)==set(range(1,25))
        and reference.date.astype(str).eq(data['reference_date']).all()
        and np.allclose(reference[columns].to_numpy(float),data['reference_da'],rtol=0,atol=1e-7))
    dates_match = (str(config['reference_date'])==data['reference_date']
        and generated['manifest'].reference_date.astype(str).eq(data['reference_date']).all())
    policy = config['quote_position_prior_policy']
    policies_match = (generated['audit'].get('quote_position_prior_policy')==policy
        and generated['scores'].position_prior_policy.eq(policy).all())
    if not reference_matches or not dates_match or not policies_match:
        raise ValueError('场景读回的日前 CSV、运行日期或先验策略与原始生成输入不一致')
    checks = verify_saved_results(data,generated,config)
    checks.update(analysis_npz_unit_order_matches_registry=True,
        analysis_npz_day_ahead_matches_prepared=True,
        analysis_reference_day_ahead_csv_matches_npz=bool(reference_matches),
        analysis_reference_dates_consistent=bool(dates_match),
        analysis_position_policies_consistent=bool(policies_match))
    path = scenarios/'saved_csv_validation.json'
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(checks,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
    temporary.replace(path)
    return checks


def scene_audit(output: Path) -> tuple[pd.DataFrame,dict]:
    refresh_saved_scenario_checks(output)
    rows, evidence = [], {}
    for relative in ['scenarios/validation.json','scenarios/saved_csv_validation.json']:
        path = output/relative
        if not path.exists():
            rows.append({'source':relative,'check':'file_present','passed':False})
            continue
        payload = read_json(path)
        evidence[relative] = payload
        checks = payload.get('checks',payload)
        booleans = {key:value for key,value in checks.items() if isinstance(value,bool)}
        if not booleans:
            rows.append({'source':relative,'check':'nonempty_boolean_checks','passed':False})
        for key,value in booleans.items():
            rows.append({'source':relative,'check':key,'passed':value})
    manifest = output/'scenarios/scenario_manifest.csv'
    if manifest.exists():
        scenarios = pd.read_csv(manifest)
        rows.append({'source':'scenarios/scenario_manifest.csv','check':'exactly_15_manifest_rows','passed':len(scenarios)==15})
    else:
        rows.append({'source':'scenarios/scenario_manifest.csv','check':'file_present','passed':False})
    return pd.DataFrame(rows), evidence


def plot_results(metrics: pd.DataFrame, paired: pd.DataFrame, selected: str, folder: Path, qa_tools: Path|None):
    """两张互补图：整体性能对照，以及配对差值的不确定性。"""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    font = next((name for name in ['Microsoft YaHei','SimHei','Noto Sans CJK SC']
                 if any(item.name == name for item in font_manager.fontManager.ttflist)),None)
    if font is None:
        raise RuntimeError('绘图需要可用中文字体')
    plt.rcParams.update({'font.family':'sans-serif','font.sans-serif':[font,'DejaVu Sans'],
        'font.size':10,'axes.titlesize':11,'axes.labelsize':10,'xtick.labelsize':9,'ytick.labelsize':9,
        'axes.unicode_minus':False,'axes.spines.top':False,'axes.spines.right':False,
        'pdf.fonttype':42,'svg.fonttype':'none','figure.facecolor':'white','axes.facecolor':'white',
        'savefig.facecolor':'white','legend.frameon':False})
    require_matplotlib_panel_alignment = None
    if qa_tools is not None:
        spec = importlib.util.spec_from_file_location('adaptive_figure_alignment',qa_tools/'audit_panel_alignment.py')
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        require_matplotlib_panel_alignment = module.require_matplotlib_panel_alignment
    def save(fig, name):
        fig.canvas.draw()
        if require_matplotlib_panel_alignment:
            require_matplotlib_panel_alignment(fig,json_out=folder/f'{name}.alignment.json',tolerance_pt=1.5,gutter_tolerance_pt=1.5,
                      require_panel_labels=True,strict=True)
        else:
            (folder/f'{name}.alignment.json').write_text(json.dumps({'status':'NOT_AUDITED',
                'reason':'No external alignment helper provided','axes_rectangles':[ax.get_position().bounds for ax in fig.axes]},indent=2),encoding='utf-8')
        fig.savefig(folder/f'{name}.pdf',facecolor='white')
        fig.savefig(folder/f'{name}.svg',facecolor='white')
        fig.savefig(folder/f'{name}.png',dpi=300,facecolor='white')
        plt.close(fig)
    palette = {'pure_ml':'#a0a0a0','fixed_k4':'#878787','legacy_k16':'#343434','fixed_k64':'#b5b5b5',
               'pure_prior':'#bb8138','recent_correlated_mse':'#54a6a0','recent_mae_grid':'#20679b'}
    fig, axes = plt.subplots(1,2,figsize=(180/25.4,3.9),sharey=True)
    fig.subplots_adjust(left=.115,right=.98,bottom=.33,top=.80,wspace=.18)
    for index,(ax,split) in enumerate(zip(axes,['validation','test'])):
        for method in METHODS:
            values = metrics[(metrics.split == split)&(metrics.method == method)].set_index('horizon').reindex(HORIZONS)
            ax.plot(np.arange(5),values.curve_mw_weighted_mae_price,color=palette[method],
                    linewidth=2.1 if method==selected else 1.1,marker='o' if method==selected else '.',
                    markersize=5 if method==selected else 4,linestyle='--' if method.startswith('fixed') or method=='pure_ml' else '-',
                    label=LABELS[method])
        n = metrics[(metrics.split==split)&(metrics.method==selected)&(metrics.horizon==1)].iloc[0]
        ax.set_title(f'{SPLIT_LABELS[split]}：{int(n.n_days)} 日，{int(n.n_unit_days):,} 个机组日',pad=11)
        ax.set_xticks(np.arange(5),['h=1','h=2','h=4','h=8','无历史'])
        ax.set_xlabel('可见历史条件')
        ax.grid(axis='y',color='#e5e5e5',linewidth=.6)
        ax.annotate(chr(97+index),xy=(0,1),xycoords='axes fraction',xytext=(-22,22),textcoords='offset points',weight='bold',fontsize=11)
    # Set shared limits after both splits have contributed their data. Setting
    # only a lower bound inside the first panel disables subsequent autoscaling.
    curve_limit = float(metrics.curve_mw_weighted_mae_price.max())*1.08
    axes[0].set_ylim(0., curve_limit)
    axes[0].set_ylabel('完整曲线 MW 加权 MAE（元/MWh）')
    handles,labels = axes[0].get_legend_handles_labels()
    fig.legend(handles,labels,loc='lower center',bbox_to_anchor=(.52,.015),ncol=3,fontsize=9,columnspacing=1.2,handlelength=2.1)
    fig.suptitle('保留最近兼容报价先验后的完整曲线对照',y=.97,fontsize=11)
    save(fig,'adaptive_curve_comparison')
    fig,axes = plt.subplots(1,2,figsize=(180/25.4,3.7),sharex=True,sharey=True)
    fig.subplots_adjust(left=.12,right=.97,bottom=.23,top=.78,wspace=.23)
    subset = paired[paired.split=='test']
    lower,upper = min(0.,subset.ci_95_lower.min()),max(0.,subset.ci_95_upper.max())
    pad = max(1.,(upper-lower)*.12)
    for index,(ax,reference) in enumerate(zip(axes,['legacy_k16','pure_prior'])):
        values = subset[subset.reference_method==reference].set_index('horizon').reindex(HORIZONS)
        center = values.paired_delta_curve_mae.to_numpy()
        # Percentile intervals need not contain the observed estimate; draw the
        # interval and estimate separately instead of manufacturing nonnegative xerr.
        positions = np.arange(5)
        ax.hlines(positions,values.ci_95_lower,values.ci_95_upper,color='#20679b',linewidth=1.5)
        ax.scatter(center,positions,color='#20679b',s=28,zorder=3)
        ax.axvline(0,color='#555555',linewidth=.9,linestyle='--')
        ax.set_yticks(positions,['h=1','h=2','h=4','h=8','无历史'])
        ax.set_title(f'相对{LABELS[reference]}',pad=13)
        ax.set_xlabel('所选方法 − 对照（元/MWh）')
        ax.set_xlim(lower-pad,upper+pad)
        ax.grid(axis='y',color='#eeeeee',linewidth=.6)
        ax.annotate(chr(97+index),xy=(0,1),xycoords='axes fraction',xytext=(-22,22),textcoords='offset points',weight='bold',fontsize=11)
    axes[0].invert_yaxis()
    fig.suptitle('测试期配对差值与回顾性 95% 区间',y=.96,fontsize=11)
    fig.text(.5,.025,'负值表示所选方法误差较低；按 7 个日历日移动块重采样，全部同日机组共同进入。',ha='center',fontsize=9)
    save(fig,'adaptive_paired_intervals')
    return {'font':font,'external_alignment_audit':require_matplotlib_panel_alignment is not None,
            'figures':['adaptive_curve_comparison','adaptive_paired_intervals']}


def report_text(output: Path, selected: str, selection: dict, metrics: pd.DataFrame,
                classes: pd.DataFrame, contexts: pd.DataFrame, paired: pd.DataFrame,
                checks: pd.DataFrame, calibration: dict, old_v1: pd.DataFrame,
                stages: pd.DataFrame, array_audit: pd.DataFrame, quantity: pd.DataFrame,
                reps: int, seed: int) -> str:
    test = metrics[metrics.split=='test'].set_index(['method','horizon'])
    new,old = test.loc[(selected,1)],test.loc[('legacy_k16',1)]
    change = new.curve_mw_weighted_mae_price-old.curve_mw_weighted_mae_price
    percent = 100*change/old.curve_mw_weighted_mae_price
    history_improvements = sum(test.loc[(selected,h),'curve_mw_weighted_mae_price']
        < test.loc[('legacy_k16',h),'curve_mw_weighted_mae_price']-1e-9 for h in [1,2,4,8])
    cold_change = (test.loc[(selected,-1),'curve_mw_weighted_mae_price']
        -test.loc[('legacy_k16',-1),'curve_mw_weighted_mae_price'])
    composite = {method:float(np.mean([test.loc[(method,h),'curve_mw_weighted_mae_price']
        for h in [1,4,-1]])) for method in [selected,'legacy_k16','pure_prior']}
    prior_h1_change = (new.curve_mw_weighted_mae_price
        -test.loc[('pure_prior',1),'curve_mw_weighted_mae_price'])
    prior_composite_change = composite[selected]-composite['pure_prior']
    prior_composite_percent = 100*prior_composite_change/composite['pure_prior']
    lines = ['# 保留近期状态的分层风险自适应融合：完整验证与结果分析','',
        f'本轮按完整验证集选择 **{LABELS[selected]}**（`{selected}`）。测试期 h=1 的完整曲线 MW 加权 MAE 为 **{new.curve_mw_weighted_mae_price:.2f} 元/MWh**，'
        f'原方案 k=16 为 **{old.curve_mw_weighted_mae_price:.2f} 元/MWh**，变化 **{change:+.2f} 元/MWh（{percent:+.2f}%）**。',
        '', '**评价边界：**以下曲线指标来自完整曲线解码，不是均价代理。真实低/中/高类别只用于事后匹配评估，'
        '不表示事前已经预测对类别，也不表示“类别预测→报价→出清”的端到端效果。本历史测试集已在多轮开发中查看，'
        '应视为回顾性对照，不能宣称全新盲测。本轮候选与规则先冻结，以验证集选模，测试期没有用于选择候选。',
        '', '历史报价回测还给定了当日历史实际相对误差及其组码，因此它衡量的是**给定误差条件下的报价条件生成**。'
        '新日推理使用生成边界、历史代表误差与对应组码；上述测试指标不包含边界场景生成误差，不能作为日前输入到最终报价的端到端准确率。',
        '', '## 1. 本轮具体改动','',
        '保留原先验的近期状态：最近可见报价落在当前冻结参考定义的相应类别内时，使用该报价的类内均价位置；'
        '不兼容或缺少可见报价时，使用原来拟合的本机类内位置，无本机支持时采用策略池位置。'
        '**本轮的“分层”主要发生在误差风险估计层，不再把最新兼容报价强行平均进长期分层位置先验。**',
        '', '```text',
        'u_hat = w × u_ML + (1 − w) × u_prior',
        'mean_price = lower + u_hat × (upper − lower)',
        'e_ML,j = (u_ML,j − u_actual,j) × (upper_j − lower_j)',
        'e_prior,j = (u_prior,j − u_actual,j) × (upper_j − lower_j)',
        'L_j(w) = |w × e_ML,j + (1 − w) × e_prior,j|',
        '',
        'R_i(w) = Σ_j [time_weight_j × offered_width_j × L_j(w)]',
        '         / Σ_j [time_weight_j × offered_width_j]',
        'I_i = KishESS_i × 2^(−age_of_latest_evidence_i / 30)',
        'a_i = I_i / (I_i + 32)',
        'S_i = Σ_peer I_peer / (I_peer + 32)',
        'b_i = S_i / (S_i + 3)',
        'R_hat_i(w) = a_i × R_i(w)',
        '           + (1 − a_i) × [b_i × R_peers_excluding_i(w)',
        '                         + (1 − b_i) × R_pool_excluding_i(w)]',
        'w_i = argmin_w R_hat_i(w),  w ∈ {0, 0.1, …, 1}',
        '```','',
        '`u` 是低/中/高各自区间内的均价位置，`w` 是机器学习部分的权重。风险只由前向样本外历史误差计算，'
        '使用申报出力范围和 30 天半衰期权重。风险先按机组估计，再向同容量组和同类别/历史间隔/先验兼容状态的风险池收缩；'
        '没有兼容状态样本时回退到类别/历史间隔，完全没有风险证据时回到原 n/(n+16)。本机风险收缩常数为 32，组层常数为 3。',
        '', '同类机组与全策略池内的单位权重为 `min(I,32)×历史平均申报宽度`；有其他机组证据时排除本机，'
        '仅本机有证据时采用其可识别的风险。KishESS 反映时间权重不均导致的有效样本量减少，不完全校正时间自相关，'
        '再乘新鲜度避免整批旧证据只因数量多而一直被高度信任。这里的“置信度”是历史风险可靠性，不是已校准的概率。',
        '', '容量组按训练前缀本机历史申报上限 qmax 的中位数作为容量代理，分界为 **150、450、800 MW**，'
        '并非独立核验的铭牌容量，也没有依据燃料类型分组。所有类/间隔/兼容状态风险均来自当次可用的过去记录。',
        '', 'MAE 网格方法在预先固定的 `w=0,0.1,…,1` 上选择分层估计风险最小的权重；并列时选择最接近原权重者。'
        '相关 MSE 对照使用价格误差二阶矩 A=E[e_ML²]、B=E[e_prior²]、C=E[e_ML e_prior]，'
        '按 `clip((B−C)/(A+B−2C),0,1)` 融合。二阶矩包含偏差，不能写成仅估计误差方差。',
        '', '**自适应仅改变类内均价位置的融合。**形状模型会读取新的融合均价，重新预测非负形状增量；'
        '形状和报量仍保留原 n/(n+16) 支持度收缩及物理约束。“位置仅先验”对照指 `w=0` 的均价位置，'
        '其曲线仍经同一个形状/报量模型恢复，不等于直接复制整条昨天报价。报量头也读取新的均价特征，'
        '因此报量输出与误差可能随之变化，不能把权重公式不变理解为报量结果不变。',
        '', '### 可用于论文的方法表述','',
        '本文采用保留近期状态的分层风险自适应融合方法。针对同一机组、同等竞价空间下的低、中、高报价策略，'
        '分别获取 ExtraTrees 预测与近期兼容或拟合历史先验的类内均价位置。利用严格前向样本外误差，'
        '按时间衰减和历史申报出力范围计算候选融合权重的价格绝对损失；根据有效样本量及证据新鲜度，'
        '将本机风险向同容量组和策略风险池收缩，再在预设权重网格上选择估计风险最小的权重。'
        '融合后的均价用于完整曲线恢复。此处置信度描述历史样本外风险估计的相对可靠性，'
        '不是策略概率或预测区间覆盖率。',
        '', '## 2. 训练、校准与完整验证口径','',
        '| 阶段 | 日期范围 | 有效日 | 机组日 | 用途 |',
        '| --- | --- | --- | --- | --- |',
        '| train | 2025-10-09—2026-05-15 | 219 | 15,441 | 外层验证专家训练 |',
        '| validation | 2026-05-16—2026-07-26 | 72 | 5,254 | 选择融合方法 |',
        '| test | 2026-07-28—2026-10-07 | 67 | 4,943 | 冻结方法后的回顾性对照 |','',
        f'风险校准文件包含 {calibration.get("n_rows",0):,} 条记录、{calibration.get("n_unit_days",0):,} 个不同机组日，'
        '每个机组日分别模拟 h=1/2/4/8/无历史。校准训练部分有 127 个严格完整日，校准验证部分只有 34 个严格完整日；'
        '**这些校准子集不等于本报告的 72 日完整验证集。**原先存在插补的目标日保留在完整外层评价中。',
        '', '全部 72 个验证日中有 38 日含插补小时，并非 72 个严格完整观测日。恢复这些日期的风险记录是合法的前向校准：'
        '原预处理参数只在原训练期拟合，外层验证专家截至 2026-05-15；这一处理与更早的内部 OOF 前缀有别，'
        '内部 OOF 不能直接使用由其未来窗口选定的插补规则，因而此前排除了插补日。',
        '', '测试风险库使用“严格训练 OOF＋全部 72 日验证期的原先验前向风险”，完整验证风险**替换**旧 34 日验证 OOF，'
        '避免重复计入。测试评价期间不会纳入当前或未来测试残差；生产模型在测试评价结束后，才可再吸收已完成测试期的真实历史风险，'
        '为之后的新日使用。各阶段风险时间支持如下：','',table_markdown(stages),
        '', 'h=1 表示允许 D−1 及以前的报价；h=2/4/8 分别缺少最近 1/3/7 日报价。无历史表示运行时不读取最近报价，'
        '仍可使用训练阶段冻结的模型和先验参数。相邻测试日允许使用当时已公布的早期测试日报价，属于因果滚动输入，不是重训。',
        '', '选模主指标为 h=1、h=4、无历史三个条件的 **完整曲线 MW 加权 MAE 的等权平均**。候选固定为位置仅 ML、'
        'k=4、k=16、k=64、位置仅先验、相关 MSE 自适应和 MAE 网格自适应；k 对照与新方法使用同一个先验和同一组原始专家。',
        '', '## 3. 完整曲线结果','',
        '每个机组日先对 64 个归一化申报出力点计算曲线绝对误差均值，再用该日真实 `qmax−qmin` 加权。'
        '这里的权重是实际申报出力范围，不是额定容量。均价 MAE 单独导出，不能替代完整曲线 MAE。',
        '', f'已独立读取并重算 **{len(array_audit)} 套**完整预测数组（2 分区×7候选×5历史条件），'
        '逐条核对曲线误差、均价误差、权重、样本身份、单调形状与报量。详见[数组独立核验](analysis/curve_array_audit.csv)。',
        '', '### 3.1 验证集：用于选模','',table_markdown(comparison_table(metrics,'validation')),
        '', '### 3.2 测试集：冻结选择后的回顾性对照','',table_markdown(comparison_table(metrics,'test')),
        '', f'在 h=1/2/4/8 四个有历史条件中，所选方法相对原 k=16 有 **{history_improvements}/4 个条件误差下降**；'
        f'无历史条件变化为 **{cold_change:+.2f} 元/MWh**，'
        +('未改善。' if cold_change >= -1e-9 else '误差有所下降。')
        +f'以 h=1、h=4、无历史等权平均的测试主综合指标为 **{composite[selected]:.2f} 元/MWh**，'
        f'原 k=16 为 **{composite["legacy_k16"]:.2f} 元/MWh**。',
        '', f'相对更强的“位置仅先验”对照，h=1 变化仅 **{prior_h1_change:+.3f} 元/MWh**；'
        f'测试主综合指标变化为 **{prior_composite_change:+.3f} 元/MWh（{prior_composite_percent:+.3f}%）**。'
        '本轮相对强先验的整体增益很小，h=1 几乎持平。完整对照说明近期先验本身贡献很大，'
        '**不能将相对原 k=16 的全部改善归因于复杂自适应机制，也不能声称普遍优于强先验。**',
        '', '![完整曲线方法对照](analysis/adaptive_curve_comparison.png)','',
        '*图 1｜同一原始 ExtraTrees 专家及同一近期先验下的完整曲线对照。所有候选保留同一批机组日；'
        '折线连接的是不同信息条件，不表示连续时间插值。此图展示汇总点估计，配对日期相关性与不确定性见图 2。*',
        '', '### 3.3 报量误差与代价','',
        '以下为事后真实类别匹配的机组日等权 qmin/qmax 绝对误差（MW）。报价曲线误差改善不等于报量也改善，'
        '物理约束通过同样不能替代准确率比较。完整验证与测试报量表见[报量误差](analysis/quantity_error_comparison.csv)。','']
    qtest = quantity[quantity.split=='test'].copy()
    qtable = pd.DataFrame({'horizon':HORIZONS})
    for method,prefix in [('legacy_k16','原k16'),(selected,'所选')]:
        part = qtest[qtest.method==method][['horizon','matched_qmin_mae_mw','matched_qmax_mae_mw']].rename(columns={
            'matched_qmin_mae_mw':prefix+' qmin MAE','matched_qmax_mae_mw':prefix+' qmax MAE'})
        qtable = qtable.merge(part,on='horizon',validate='one_to_one')
    qtable['qmin变化'] = qtable['所选 qmin MAE']-qtable['原k16 qmin MAE']
    qtable['qmax变化'] = qtable['所选 qmax MAE']-qtable['原k16 qmax MAE']
    qtable['历史条件'] = qtable.horizon.map(H_LABELS)
    qdisplay = qtable.drop(columns='horizon').copy()
    for column in qdisplay.select_dtypes(include='number'):
        qdisplay[column] = qdisplay[column].map(lambda value: f'{value:.6f}')
    largest_quantity_change = float(np.abs(qtable[['qmin变化','qmax变化']].to_numpy()).max())
    lines.extend([table_markdown(qdisplay), '',
        f'所选方法在 {int((qtable.qmin变化>1e-9).sum())}/5 个历史条件下 qmin 误差增加，'
        f'在 {int((qtable.qmax变化>1e-9).sum())}/5 个条件下 qmax 误差增加。'
        f'这些报量误差改变量的最大绝对值为 **{largest_quantity_change:.3g} MW**；表中保留六位小数以显示其实际量级。',
        '', '## 4. 三类报价及先验兼容状态分解','',
        '下表仅展示 h=1；全部条件保存在 [分类别统计](analysis/metrics_by_class.csv) 与 '
        '[兼容状态统计](analysis/metrics_by_compatibility.csv)。兼容状态在预测时由可见历史报价和冻结参考阈值确定，'
        '不使用当天真实报价。低/中/高列是评价时的真实匹配类别。',''])
    class_rows = classes[(classes.split=='test') & (classes.horizon==1) & classes.method.isin(['legacy_k16','pure_prior',selected])].copy()
    class_rows['方法'] = class_rows.method.map(LABELS)
    class_rows['真实类别'] = class_rows.strategy.map(CLASS_LABELS)
    lines.extend([table_markdown(class_rows[['方法','真实类别','n_unit_days','curve_mw_weighted_mae_price','mean_ml_weight']].rename(columns={
        'n_unit_days':'机组日','curve_mw_weighted_mae_price':'曲线加权 MAE','mean_ml_weight':'平均 ML 权重'})),''])
    context_rows = contexts[(contexts.split=='test') & (contexts.method==selected)].copy()
    context_rows['历史条件'] = context_rows.horizon.map(H_LABELS)
    context_rows['先验状态'] = np.where(context_rows.compatible,'最新报价兼容','拟合先验回退')
    lines.extend([table_markdown(context_rows[['历史条件','先验状态','n_unit_days','curve_mw_weighted_mae_price','mean_ml_weight','fraction_pure_prior']].rename(columns={
        'n_unit_days':'机组日','curve_mw_weighted_mae_price':'曲线加权 MAE','mean_ml_weight':'平均 ML 权重','fraction_pure_prior':'w=0 占比'})),
        '', '## 5. 逐日配对与回顾性区间','',
        f'以 **7 个日历日**为移动块，固定基础 seed={seed}，进行 {reps:,} 次重采样；各分区使用可复现的独立随机流。'
        '同一日期所有机组及两个比较方法一起进入；缺测日历日期保留为零贡献，不伪造观察值。统计量仍为重采样后总加权误差之比，'
        '不是先把每日 MAE 简单平均。区间为 2.5%—97.5% 百分位。',
        '', '**这些是已选方法在既有时间窗内的回顾性、条件区间，未计入模型选择的不确定性，也不是未来泛化保证。**'
        '验证集已参与选模；历史测试集也已多次查看，因此不以区间是否跨零宣称未经偏差影响的显著性。',''])
    interval = paired[paired.split=='test'].copy()
    interval['历史条件'] = interval.horizon.map(H_LABELS)
    interval['对照'] = interval.reference_method.map(LABELS)
    lines.extend([table_markdown(interval[['历史条件','对照','paired_delta_curve_mae','ci_95_lower','ci_95_upper','days_improved','n_days']].rename(columns={
        'paired_delta_curve_mae':'所选−对照','ci_95_lower':'95% 下界','ci_95_upper':'95% 上界','days_improved':'改善日数','n_days':'总日数'})),
        '', '![逐日配对区间](analysis/adaptive_paired_intervals.png)','',
        '*图 2｜测试期完整曲线误差的逐日配对差值。点为实际总 MW 加权误差差，线为 7 日历日移动块 bootstrap 的回顾性 95% 区间。'
        '负值表示所选方法误差较低；区间包含时间窗内的日期相关性，但不包含模型选择或研究过程反复查看数据所带来的不确定性。*',
        '', '## 6. 旧版分层先验为什么退化','',
        '旧版把最近兼容报价加入半衰期 30 天的长期历史均值，再混入相似容量机组位置。'
        '它改变了先验本身，不能将旧版退化归结为自适应权重的概念必然失败。旧版 h=1 对照证据如下；'
        '曲线为 MW 加权误差，均价为机组日等权误差。',''])
    if len(old_v1):
        lines.append(table_markdown(old_v1))
    lines.extend(['', '旧版相关 MSE 权重部分抵消了弱先验的影响，但高类往往退到 w=1，仍失去了原来有用的近期报价信息。'
        '风险校准的最新观测日期在测试阶段仅到 2026-06-19，距测试首日 39 天、末日 110 天，亦存在时变失配。'
        '本轮先恢复可用的近期状态，再以相同先验比较权重策略；固定 k 与位置仅先验对照用于判断收益是否只来自更信任历史。',
        '', '## 7. 15 套场景与核验','',
        f'已读取场景核验项目 **{len(checks)} 项**，其中 **{int(checks.passed.sum())} 项通过**。'
        '这些核验检查数量、结构和数学一致性，不代表新日预测准确率；仿真日没有真实报价时不能计算该日准确率。',
        '', table_markdown(checks.rename(columns={'source':'来源','check':'检查','passed':'通过'})),
        '', '五套边界与三类报价组合为 15 套场景。边界继续使用已有五组 ExtraTrees 日前中心模型；'
        '报价输入对应生成边界、历史代表误差及组码、机组信息和当时可见历史报价。'
        '历史代表误差不是强制生成边界必须达到的误差；生成误差单独核对。15 套场景未赋予联合概率。',
        '', '## 8. 模型使用与复现','',
        '训练需要历史日前/实际边界和历史完整报价；低/中/高参考按同机组、同等竞价空间下的相对报价水平定义。'
        '推理需要仿真日 24 小时日前负荷、水电、新能源、净受入，机组标识与容量，以及截止可见日的历史报价。'
        '实际负荷、真实误差和当天真实报价不属于新日推理输入。联络线继续按实时与日前一致处理。',
        '', '```powershell',
        'conda run -n huazhong_topo python "scenario generation bidding simulation/program/analyze_adaptive_revision.py"',
        '```','',
        '程序只分析已保存的完整数值结果，不训练、不选择新的超参数、不改写模型或源结果。'
        '常规绘图不依赖私有工具；可选 `--qa-tools` 提供独立对齐审计，未提供时明确记录未执行完整外部对齐审计。',
        '', '证据入口：',
        '', '- [全部候选汇总](analysis/metrics_all_methods.csv)',
        '- [配对日期块区间](analysis/paired_block_bootstrap.csv)',
        '- [逐日配对结果](analysis/paired_daily.csv)',
        '- [风险权重分布](analysis/weight_distribution.csv)',
        '- [各阶段风险覆盖](analysis/risk_stage_support.csv)',
        '- [全部曲线数组独立核验](analysis/curve_array_audit.csv)',
        '- [场景核验表](analysis/scenario_checks.csv)',
        '- [分析数据与代码哈希](analysis/analysis_audit.json)',
        '- [验证集原始逐条结果](evaluation/validation/matched_predictions.csv)',
        '- [测试集原始逐条结果](evaluation/test/matched_predictions.csv)',
        '- [选模记录](evaluation/validation/selection.json)',''])
    return '\n'.join(lines)


def analyze_revision(output_dir: Path, *, bootstrap_replicates: int = 3000,
                     seed: int = 20261106, qa_tools: Path | None = None,
                     skip_figures: bool = False) -> dict:
    """统一入口使用的完整训练结果分析函数；不修改训练或生成结果。"""
    args = SimpleNamespace(output_dir=Path(output_dir),bootstrap_replicates=bootstrap_replicates,
                           seed=seed,qa_tools=qa_tools,skip_figures=skip_figures)
    if args.bootstrap_replicates < 100:
        raise ValueError('bootstrap 次数至少100')
    output,folder = args.output_dir,args.output_dir/'analysis'
    folder.mkdir(parents=True,exist_ok=True)
    selection_path = output/'evaluation/validation/selection.json'
    selection = read_json(selection_path)
    selected = selection['selected_method']
    if selected not in METHODS or selection.get('test_used_for_selection') is not False:
        raise ValueError('选模记录无效或未明确排除测试集选模')
    provenance = audit_experiment_sources(output,selection)
    files = [output/f'evaluation/{split}/matched_predictions.csv' for split in ['validation','test']]
    fingerprints = {str(path.relative_to(output)):digest(path) for path in [*files,selection_path]}
    fingerprints.update(provenance['evidence_sha256'])
    data = pd.concat([read_predictions(path,split) for path,split in zip(files,['validation','test'])],ignore_index=True)
    expected = {'validation':(72,5254),'test':(67,4943)}
    for split,(n_days,n_rows) in expected.items():
        sample = data[(data.split==split)&(data.method==selected)&(data.horizon==1)]
        if len(sample)!=n_rows or sample.date.nunique()!=n_days:
            raise ValueError(f'{split}不是完整既定评价集：{len(sample)}机组日/{sample.date.nunique()}日')
    metrics = aggregate(data,['split','method','horizon'])
    classes = aggregate(data,['split','method','horizon','strategy'])
    contexts = aggregate(data,['split','method','horizon','compatible'])
    weights = aggregate(data[data.method==selected],['split','horizon','strategy','compatible'])
    paired,daily = paired_statistics(data,selected,args.bootstrap_replicates,args.seed,7)
    checks,_ = scene_audit(output)
    calibration_path = output/'calibration/legacy_prior_calibration_audit.json'
    calibration = read_json(calibration_path)
    stages_list = []
    for split in ['validation','test']:
        stage = read_json(output/f'evaluation/{split}/stage_audit.json')
        stages_list.append({'阶段':SPLIT_LABELS[split],'专家训练截止':stage['train_end'],
            '风险最后观测日期':stage['risk_max_date'],'风险记录数':stage['n_risk_rows'],
            '评价日期数':stage['n_target_days'],'评价机组日':stage['n_target_bids']})
    production_path = output/'production_audit.json'
    if production_path.exists():
        production = read_json(production_path)
        stages_list.append({'阶段':'生产（评价完成后）','专家训练截止':'2026-10-07',
            '风险最后观测日期':production['risk_max_date'],'风险记录数':production['risk_rows'],
            '评价日期数':None,'评价机组日':None})
    stages = pd.DataFrame(stages_list)
    array_audit = audit_curve_arrays(output,data)
    quantity_parts = []
    for split in ['validation','test']:
        part = pd.DataFrame(read_json(output/f'evaluation/{split}/metrics.json'))[[
            'method','horizon','matched_qmin_mae_mw','matched_qmax_mae_mw']]
        part['split'] = split
        quantity_parts.append(part[part.method.isin(['legacy_k16',selected])])
    quantity = pd.concat(quantity_parts,ignore_index=True)
    old_path = PROJECT/'outputs/adaptive_prior/analysis/quote_adaptive_position_components.csv'
    old_curve_path = PROJECT/'outputs/adaptive_prior/analysis/quote_adaptive_methods_comparison.csv'
    old_v1 = pd.DataFrame()
    if old_path.exists() and old_curve_path.exists():
        positions,curves = pd.read_csv(old_path),pd.read_csv(old_curve_path)
        old_v1 = positions[positions.horizon_days==1].merge(
            curves[(curves.split=='test')&(curves.horizon_days==1)][['mode','matched_strategy_curve_mw_weighted_mae_price']],on='mode',validate='one_to_one')
        old_v1 = old_v1[['mode','raw_model_score_mae_price','prior_score_mae_price','fused_score_mae_price','matched_strategy_curve_mw_weighted_mae_price']]
        old_v1.columns = ['旧版模式','原始 ML 均价 MAE','先验均价 MAE','融合均价 MAE','完整曲线加权 MAE']
    for name,table in [('metrics_all_methods',metrics),('metrics_by_class',classes),('metrics_by_compatibility',contexts),
                       ('weight_distribution',weights),('paired_block_bootstrap',paired),('paired_daily',daily),
                       ('scenario_checks',checks),('old_v1_failure_evidence',old_v1),
                       ('risk_stage_support',stages),('curve_array_audit',array_audit),
                       ('quantity_error_comparison',quantity)]:
        table.to_csv(folder/f'{name}.csv',index=False,encoding='utf-8-sig',float_format='%.15g')
    # Check selection against independently recomputed full-curve aggregates.
    scores = metrics[(metrics.split=='validation')&metrics.horizon.isin([1,4,-1])].groupby('method').curve_mw_weighted_mae_price.mean()
    recomputed = str(scores.idxmin())
    if scores.loc[selected] > scores.min()+1e-8:
        raise ValueError(f'保存的选模结果{selected}与重新汇总的主指标最优{recomputed}不一致')
    scores.rename('selection_score').to_csv(folder/'validation_selection_recomputed.csv',encoding='utf-8-sig')
    figure = {'skipped':True} if args.skip_figures else plot_results(metrics,paired,selected,folder,args.qa_tools)
    report = report_text(output,selected,selection,metrics,classes,contexts,paired,checks,calibration,old_v1,
                         stages,array_audit,quantity,args.bootstrap_replicates,args.seed)
    (output/'report.md').write_text(report,encoding='utf-8')
    (output/'report.html').write_text(render_report_html(report,'自适应报价融合：完整验证与结果分析'),encoding='utf-8')
    unchanged = all(digest(output/path)==value for path,value in fingerprints.items())
    audit = {'selected_method':selected,'selection_recomputed':recomputed,'test_used_for_selection':False,
        'full_curve_metrics_from_saved_decoded_predictions':True,'actual_class_matched_posthoc':True,
        'previously_viewed_test_not_blind':True,'evaluation_samples':expected,'bootstrap':{
            'calendar_block_days':7,'replicates':args.bootstrap_replicates,'base_seed':args.seed,
            'interval':'95% retrospective percentile; no model-selection correction'},
        'source_files':fingerprints,'source_files_unchanged':unchanged,'figures':figure,
        'experiment_provenance':provenance,
        'source_program_sha256':digest(Path(__file__)),'scenario_check_count':len(checks),
        'curve_array_count':len(array_audit),'all_curve_array_checks_passed':bool(array_audit.all_passed.all()),
        'scenario_check_passed':int(checks.passed.sum()),'all_scenario_checks_passed':bool(checks.passed.all()),
        'figure_contract':{'backend':'Python/matplotlib','archetype':'quantitative grid',
            'question':'Does adaptive weighting improve full bid curves beyond fixed shrinkage and a pure prior?',
            'panel_roles':['full validation/test comparison','paired retrospective temporal uncertainty'],
            'exports':['PNG 300 dpi','editable PDF','editable SVG'],'minimum_font_pt':9,
            'exclusions':'None from the prescribed full validation/test samples'}}
    (folder/'analysis_audit.json').write_text(json.dumps(audit,ensure_ascii=False,indent=2),encoding='utf-8')
    if not unchanged:
        raise RuntimeError('分析期间源结果发生变化，请在计算结束后重新分析')
    print(f'分析完成：{output / "report.md"}')
    print(f'所选方法：{selected}；场景核验 {int(checks.passed.sum())}/{len(checks)}')
    return audit


def write_inference_report(output_dir: Path, training_model_dir: Path) -> dict:
    """新日独立报告：只写当前输入、生成分布与一致性检查，不继承旧成绩。"""
    output, training = Path(output_dir), Path(training_model_dir)
    config = read_json(output/'effective_config.json')
    forecast_path = output/'prepared/reference_day_ahead.csv'
    forecast = pd.read_csv(forecast_path)
    manifest = pd.read_csv(output/'scenarios/scenario_manifest.csv')
    quotes = pd.read_csv(output/'scenarios/unit_quote_summary.csv',dtype={'unit_id':str})
    checks,_ = scene_audit(output)
    date = str(config.get('reference_date',forecast.date.iloc[0]))
    if len(forecast)!=24 or forecast.hour.nunique()!=24 or forecast.date.astype(str).nunique()!=1:
        raise ValueError('新日推理报告需要完整的24小时日前输入')
    if len(manifest)!=15 or quotes.scenario_id.nunique()!=15:
        raise ValueError('当前文件没有完整的15套场景')
    source_paths = [forecast_path,output/'scenarios/scenario_manifest.csv',output/'scenarios/unit_quote_summary.csv']
    source_hashes = {str(path.relative_to(output)):digest(path) for path in source_paths}
    boundary_rows = []
    for column,name in [('da_load','日前负荷'),('da_hydro','日前水电'),('da_renewable','日前新能源'),('da_net_import','日前净受入')]:
        values = forecast[column].to_numpy(float)
        boundary_rows.append({'输入':name,'均值/MW':values.mean(),'最小值/MW':values.min(),'最大值/MW':values.max()})
    input_summary = pd.DataFrame(boundary_rows)
    quote_rows = []
    for scenario,part in quotes.groupby('scenario_id',sort=False):
        values = part.weighted_offer_price.to_numpy(float)
        width = part.qmax_mw.to_numpy(float)-part.qmin_mw.to_numpy(float)
        quote_rows.append({'场景':scenario,'机组数':part.unit_id.nunique(),
            '单机整曲线均价中位数':np.median(values),'均价P10':np.quantile(values,.1),'均价P90':np.quantile(values,.9),
            '按申报宽度加权的报价均价':np.average(values,weights=width)})
    quote_summary = pd.DataFrame(quote_rows)
    folder = output/'analysis'
    folder.mkdir(exist_ok=True)
    input_summary.to_csv(folder/'inference_input_summary.csv',index=False,encoding='utf-8-sig')
    quote_summary.to_csv(folder/'inference_quote_distribution.csv',index=False,encoding='utf-8-sig')
    checks.to_csv(folder/'inference_scenario_checks.csv',index=False,encoding='utf-8-sig')
    report_link = Path(os.path.relpath(training/'report.md',output)).as_posix()
    md = '\n'.join([f'# {date} 自适应报价场景推理','',
        f'已使用“保留近期状态的分层风险自适应融合”生成 **15 套边界＋报价场景**，每套覆盖 **{quotes.unit_id.nunique()} 台机组**。',
        '', '本页只汇总新日输入、生成报价分布与一致性核验。**未用未知的当日实际报价计算预测误差，未把训练报告中的历史成绩记作本日成绩。**',
        '',f'冻结模型的完整历史验证与限制见[训练报告]({report_link})。',
        '', '## 当日前输入','',table_markdown(input_summary),
        '', '联络线按实际与日前一致假设。新日实际边界、真实误差与当天真实报价不是推理输入；历史报价仅取可见截止日及之前。',
        '', '## 15 套报价场景的均价分布','',table_markdown(quote_summary),
        '', '表中均价来自生成的单机完整申报曲线，P10/P90 描述该场景内机组间分布，不是预测置信区间；系统加权报价均价不是市场出清价格。'
        '低、中、高按同机组同竞价空间下的相对报价水平定义。15 套组合未赋联合概率。',
        '', '## 场景一致性检查','',f'通过 **{int(checks.passed.sum())}/{len(checks)}** 项；检查通过表示结构和数学一致，不代表预测准确。',
        '',table_markdown(checks.rename(columns={'source':'来源','check':'检查','passed':'通过'})),
        '', '[场景清单](scenarios/scenario_manifest.csv) · [逐机组报价摘要](scenarios/unit_quote_summary.csv) · [逐段报价](scenarios/bid_scenarios.csv)',''])
    (output/'report.md').write_text(md,encoding='utf-8')
    # Small self-contained HTML, with no remote scripts or inherited metric page.
    body = (f'<h1>{html.escape(date)} 自适应报价场景推理</h1>'
        f'<p>15 套边界＋报价场景，每套 {quotes.unit_id.nunique()} 台机组。</p>'
        '<p><strong>本页没有当日未知真实报价的预测误差，也不展示继承的历史测试成绩。</strong></p>'
        f'<p>历史验证与评价限制见 <a href="{html.escape(report_link)}">训练报告</a>。</p>'
        '<h2>当日前输入</h2>'+input_summary.to_html(index=False,float_format=lambda x:f'{x:.2f}',border=0)
        +'<h2>15 套场景的报价均价分布</h2>'+quote_summary.to_html(index=False,float_format=lambda x:f'{x:.2f}',border=0)
        +'<p>P10/P90 是机组间分布，不是置信区间；报价均价不是出清价格。15 套组合未赋联合概率。</p>'
        +f'<h2>一致性核验：{int(checks.passed.sum())}/{len(checks)}</h2>'+checks.to_html(index=False,border=0)
        +'<p>完整说明与数据链接见 <a href="report.md">Markdown 报告</a>。</p>')
    page = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>新日自适应报价场景</title><style>body{font:16px/1.7 "Microsoft YaHei",sans-serif;max-width:1200px;margin:32px auto;padding:0 24px;color:#263746}'
        'table{border-collapse:collapse;width:100%;font-size:14px;margin:18px 0}th,td{padding:8px 12px;border-bottom:1px solid #dce2e7;text-align:right}'
        'th:first-child,td:first-child{text-align:left}a{color:#20679b}h2{margin-top:32px}</style><body>'+body+'</body></html>')
    (output/'report.html').write_text(page,encoding='utf-8')
    audit = {'reference_date':date,'n_scenarios':len(manifest),'n_units':int(quotes.unit_id.nunique()),
        'no_unknown_actual_evaluation':True,'no_inherited_baseline_scores':True,
        'training_report':report_link,'source_files':source_hashes,
        'scenario_checks_passed':int(checks.passed.sum()),'scenario_checks_total':len(checks)}
    (folder/'inference_analysis_audit.json').write_text(json.dumps(audit,ensure_ascii=False,indent=2),encoding='utf-8')
    return audit


def analyze_training_support(output: Path, *, replicates: int = 2000, seed: int = 20261107) -> dict:
    """按冻结训练支持量分层复核位置融合，不读取或重新选择模型。"""
    output = Path(output).resolve()
    destination = output / 'analysis/training_support'
    destination.mkdir(parents=True, exist_ok=True)
    label_path = PROJECT / 'outputs/baseline/models/quote_strategy_labels.csv'
    registry_path = output / 'prepared/unit_registry.csv'
    labels = pd.read_csv(label_path, encoding='utf-8-sig', dtype={'unit_id': str, 'date': str})
    registry = pd.read_csv(registry_path, encoding='utf-8-sig', dtype={'unit_id': str})
    source_paths = [label_path, registry_path]
    methods = ('legacy_k16', 'pure_prior', 'recent_mae_grid')
    predictions = []
    for method in methods:
        path = output / f'evaluation/test/batches/{method}_h1.csv'
        frame = pd.read_csv(path, encoding='utf-8-sig', dtype={'unit_id': str, 'date': str})
        if frame.duplicated(['date', 'unit_id']).any():
            raise ValueError(f'{path}: duplicate evaluation rows')
        if set(frame.method) != {method} or set(frame.horizon) != {1}:
            raise ValueError(f'{path}: method/horizon mismatch')
        predictions.append(frame)
        source_paths.append(path)
    reference = predictions[0].sort_values(['date', 'unit_id']).reset_index(drop=True)
    train_ends = reference.train_end.astype(str).unique()
    if len(train_ends) != 1 or not reference.date.gt(train_ends[0]).all():
        raise ValueError('Expected one frozen training prefix preceding all evaluation dates')
    train_end = train_ends[0]
    index = pd.MultiIndex.from_product([registry.unit_id, ['low', 'medium', 'high']],
                                     names=['unit_id', 'strategy'])
    eligible = labels.loc[labels.date.le(train_end) & labels.strategy_index.ge(0)]
    support = eligible.groupby(['unit_id', 'strategy']).size().reindex(index, fill_value=0).rename('n_training_bids').reset_index()
    support = support.merge(registry[['unit_id', 'unit_name', 'qmax']], on='unit_id', validate='many_to_one')
    cut1, cut2 = np.quantile(support.n_training_bids, [1/3, 2/3])
    support['support_group'] = np.select([support.n_training_bids.le(cut1), support.n_training_bids.le(cut2)],
                                         ['low', 'medium'], default='high')
    support['train_end'] = train_end
    support.to_csv(destination / 'unit_strategy_training_support.csv', index=False, encoding='utf-8-sig')
    support_summary = support.groupby('support_group', sort=False).agg(
        n_unit_strategy_pairs=('unit_id', 'size'), min_training_bids=('n_training_bids', 'min'),
        median_training_bids=('n_training_bids', 'median'), max_training_bids=('n_training_bids', 'max'),
        zero_support_pairs=('n_training_bids', lambda x: int(x.eq(0).sum()))).reset_index()
    support_summary.to_csv(destination / 'support_distribution.csv', index=False, encoding='utf-8-sig')
    paired = reference[['date', 'unit_id', 'strategy', 'actual_width_mw', 'actual_offer_price', 'support_count']].copy()
    paired = paired.merge(support[['unit_id', 'strategy', 'n_training_bids', 'support_group']],
                          on=['unit_id', 'strategy'], validate='many_to_one', how='left')
    if paired.n_training_bids.isna().any():
        raise ValueError('Evaluation includes an unknown unit/strategy pair')
    if not np.array_equal(paired.support_count.to_numpy(), paired.n_training_bids.to_numpy()):
        raise ValueError('Saved model support differs from counted frozen-prefix strategy labels')
    for method, frame in zip(methods, predictions):
        frame = frame.sort_values(['date', 'unit_id']).reset_index(drop=True)
        for column in ('date', 'unit_id', 'strategy', 'actual_width_mw', 'actual_offer_price', 'support_count'):
            if not np.array_equal(reference[column].to_numpy(), frame[column].to_numpy()):
                raise ValueError(f'{method}: evaluation alignment mismatch in {column}')
        paired[f'{method}_curve_mae'] = frame.matched_curve_mae_price.to_numpy()
        paired[f'{method}_mean_mae'] = frame.score_error.to_numpy()
    if not np.isfinite(paired.select_dtypes('number').to_numpy()).all() or not paired.actual_width_mw.gt(0).all():
        raise ValueError('Invalid numerical evaluation inputs')
    rows, differences = [], []
    rng = np.random.default_rng(seed)
    partitions = [('all', 'all', paired)]
    partitions.extend(('support_group', str(key), part) for key, part in paired.groupby('support_group', sort=False))
    partitions.extend(('support_and_strategy', f'{key[0]}_{key[1]}', part)
                      for key, part in paired.groupby(['support_group', 'strategy'], sort=False))
    for dimension, group, part in partitions:
        weights = part.actual_width_mw.to_numpy(float)
        for method in methods:
            rows.append(dict(dimension=dimension, group=group, method=method, n_rows=len(part),
                n_dates=part.date.nunique(), n_units=part.unit_id.nunique(), width_weight_mw=float(weights.sum()),
                curve_mw_weighted_mae_price=float(np.average(part[f'{method}_curve_mae'], weights=weights)),
                curve_equal_row_mae_price=float(part[f'{method}_curve_mae'].mean()),
                mean_mw_weighted_mae_price=float(np.average(part[f'{method}_mean_mae'], weights=weights))))
        for control in ('legacy_k16', 'pure_prior'):
            contribution = (part.recent_mae_grid_curve_mae - part[f'{control}_curve_mae']) * weights
            day = pd.DataFrame({'date': part.date, 'numerator': contribution, 'denominator': weights}).groupby('date').sum()
            indices = rng.integers(0, len(day), size=(replicates, len(day)))
            draws = day.numerator.to_numpy()[indices].sum(1) / day.denominator.to_numpy()[indices].sum(1)
            lower, upper = np.quantile(draws, [.025, .975])
            differences.append(dict(dimension=dimension, group=group, control=control, n_rows=len(part),
                n_dates=len(day), adaptive_minus_control=float(contribution.sum()/weights.sum()),
                paired_date_bootstrap_ci95_lower=float(lower), paired_date_bootstrap_ci95_upper=float(upper)))
    metrics, intervals = pd.DataFrame(rows), pd.DataFrame(differences)
    paired.to_csv(destination / 'paired_test_rows.csv', index=False, encoding='utf-8-sig')
    metrics.to_csv(destination / 'support_metrics.csv', index=False, encoding='utf-8-sig')
    intervals.to_csv(destination / 'support_paired_intervals.csv', index=False, encoding='utf-8-sig')
    # 保存所有机组的条件阈值，按预先给定的容量/历史规则列出三台示例。
    scene_path = PROJECT / 'outputs/residual_low_rank_revision/scenarios/unit_quote_summary.csv'
    boundary_path = PROJECT / 'outputs/residual_low_rank_revision/scenarios/boundary_scenarios.csv'
    scene = pd.read_csv(scene_path, encoding='utf-8-sig', dtype={'unit_id': str})
    boundary = pd.read_csv(boundary_path, encoding='utf-8-sig')
    group_keys = ['unit_id', 'unit_name', 'boundary_id']
    selected_columns = ['reference_offer_price', 'strategy_lower_threshold', 'strategy_upper_threshold']
    if scene.groupby(group_keys)[selected_columns].nunique().gt(1).any().any():
        raise ValueError('The three strategies do not share the same conditional classification reference')
    response = scene.groupby(group_keys)[selected_columns].first().reset_index()
    for level in ('low', 'medium', 'high'):
        values = scene.loc[scene.quote_level.eq(level), group_keys + ['weighted_offer_price']].rename(
            columns={'weighted_offer_price': f'{level}_generated_offer_price'})
        response = response.merge(values, on=group_keys, validate='one_to_one')
    space = boundary.groupby('boundary_id').agg(
        mean_competitive_space_mw=('scenario_space_mw', 'mean'),
        generated_daily_relative_error=('generated_relative_error', 'first')).reset_index()
    response = response.merge(space, on='boundary_id', validate='many_to_one')
    response.to_csv(destination / 'all_unit_conditional_thresholds.csv', index=False, encoding='utf-8-sig')
    history_days = labels.groupby('unit_id').date.nunique().rename('n_history_days')
    candidates = registry.merge(history_days, on='unit_id', how='left').fillna({'n_history_days': 0})
    candidates = candidates.loc[candidates.n_history_days.ge(300)].copy()
    examples, used = [], set()
    for target in (300., 600., 1000.):
        candidate = candidates.loc[~candidates.unit_id.isin(used)].copy()
        candidate['capacity_distance'] = abs(candidate.qmax-target)
        chosen = candidate.sort_values(['capacity_distance', 'n_history_days', 'unit_id'], ascending=[True, False, True]).iloc[0]
        used.add(chosen.unit_id)
        examples.append(dict(unit_id=chosen.unit_id, unit_name=chosen.unit_name, target_capacity_mw=target,
                             registered_max_offer_mw=float(chosen.qmax), n_history_days=int(chosen.n_history_days)))
    response.loc[response.unit_id.isin(used)].to_csv(destination / 'example_conditional_thresholds.csv', index=False, encoding='utf-8-sig')
    source_paths.extend([scene_path, boundary_path])
    audit = dict(training_end=train_end, n_units=len(registry), n_unit_strategy_pairs=len(support),
        n_zero_support_pairs=int(support.n_training_bids.eq(0).sum()), support_tercile_boundaries=[float(cut1), float(cut2)],
        thresholds_use_training_support_only=True, model_support_matches_counted_labels=True,
        all_three_methods_identically_aligned=True, n_test_rows=len(paired), n_test_dates=paired.date.nunique(),
        bootstrap_replicates=replicates, bootstrap_seed=seed, example_selection=examples,
        sources_sha256={str(p.relative_to(PROJECT)): digest(p) for p in source_paths},
        limitations=['Actual competitive-space error and ex-post class are given.',
            'Support strata describe existing samples; they do not isolate support causally from unit or class differences.',
            'Effective sample count here means labeled fit records, not an autocorrelation-adjusted information sample size.',
            'Date bootstrap assumes exchangeability of dates and is not a fresh blind test.'])
    (destination / 'audit.json').write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding='utf-8')
    md = ['# 训练支持量与条件阈值补算', '',
        f'冻结训练截止日 {train_end}；{len(registry)} 台机组×3类，共 {len(support)} 个组合。有效训练数指完成类别标注并实际进入拟合的记录数，不是校正自相关后的有效样本量。', '',
        f'仅用训练期组合计数的 1/3、2/3 分位点划分低、中、高支持组：≤{cut1:.3f}、({cut1:.3f},{cut2:.3f}]、>{cut2:.3f}。零支持组合保留，组数因并列计数不要求相等。', '',
        table_markdown(support_summary), '', '## h=1 条件报价恢复', '',
        '三种方法在相同测试机组日上比较；仍给定实际误差并事后匹配实际类别。各支持组的机组、类别组成不同，分层结果不是控制其他因素后的稀疏性因果消融。', '',
        table_markdown(metrics.loc[metrics.dimension.isin(['all', 'support_group'])]), '',
        '## 配对日期重采样', '', '差值为自适应减对照，负值表示自适应误差更低；95%区间覆盖零时不表述为稳定优势。', '',
        table_markdown(intervals.loc[intervals.dimension.isin(['all', 'support_group'])]), '',
        '## 条件阈值与类别均价', '',
        '完整保存78台机组在五组边界下的分类参考、上下阈值及三档生成均价，共390行。示例按历史不少于300日、距300/600/1000 MW最近、历史最多、机组ID排序选取，不使用预测误差或改善程度挑选。参考容量是历史最大申报功率。', '',
        table_markdown(pd.DataFrame(examples)), '',
        '[全部条件参考](all_unit_conditional_thresholds.csv) · [示例条件参考](example_conditional_thresholds.csv) · [逐行配对](paired_test_rows.csv) · [核对记录](audit.json)', '']
    (destination / 'report.md').write_text('\n'.join(md), encoding='utf-8')
    return audit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir',type=Path,default=PROJECT/'outputs/adaptive_revision')
    parser.add_argument('--bootstrap-replicates',type=int,default=3000)
    parser.add_argument('--seed',type=int,default=20261106)
    parser.add_argument('--qa-tools',type=Path)
    parser.add_argument('--skip-figures',action='store_true')
    parser.add_argument('--support-only',action='store_true',help='只补算冻结训练支持分层与条件阈值，不重写原报告')
    args = parser.parse_args()
    if args.support_only:
        print(json.dumps(analyze_training_support(args.output_dir, replicates=args.bootstrap_replicates, seed=args.seed),
                         ensure_ascii=False, indent=2))
        return
    analyze_revision(args.output_dir,bootstrap_replicates=args.bootstrap_replicates,seed=args.seed,
                     qa_tools=args.qa_tools,skip_figures=args.skip_figures)


if __name__ == '__main__':
    main()
