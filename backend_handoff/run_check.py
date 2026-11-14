# -*- coding: utf-8 -*-
"""验收脚本：用本包自带的模型，重新生成 2026-10-09 的 15 套场景并与冻结结果比对。

    python run_check.py            # 重新生成并比对
    python run_check.py --reuse    # 复用上次 runs/check_20261009 只做比对

成功退出码 0；任何一项不一致退出码 1。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
RUN = HERE / "runs" / "check_20261009"
EXPECTED = HERE / "expected"
TARGETS = ("bid_scenarios.csv", "boundary_scenarios.csv", "scenario_manifest.csv")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def compare(name: str) -> tuple[bool, str]:
    produced = RUN / "scenarios" / name
    frozen = EXPECTED / name
    if not produced.is_file():
        return False, f"未生成 {produced}"
    if sha256(produced) == sha256(frozen):
        return True, "字节完全一致"

    left = pd.read_csv(produced, encoding="utf-8-sig")
    right = pd.read_csv(frozen, encoding="utf-8-sig")
    missing = [column for column in right.columns if column not in left.columns]
    if missing:
        return False, f"缺少列 {missing}"
    extra = [column for column in left.columns if column not in right.columns]
    if len(left) != len(right):
        return False, f"行数不一致 {len(left)} vs {len(right)}"

    worst, worst_column = 0.0, ""
    for column in right.columns:
        if pd.api.types.is_numeric_dtype(right[column]) and pd.api.types.is_numeric_dtype(left[column]):
            delta = (left[column].astype(float) - right[column].astype(float)).abs().max()
            if pd.notna(delta) and delta > worst:
                worst, worst_column = float(delta), column
        elif not left[column].astype(str).equals(right[column].astype(str)):
            return False, f"文本列 {column} 不一致"
    note = f"多出诊断列 {extra}" if extra else "末位格式差异"
    if worst <= 1e-9:
        return True, f"数值一致（最大偏差 {worst:.3e}，列 {worst_column}）；{note}"
    return False, f"数值超差 {worst:.6g}，列 {worst_column}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reuse", action="store_true", help="跳过生成，只比对已有输出")
    arguments = parser.parse_args()

    if not (HERE / "model" / "models" / "model_bundle.joblib").is_file():
        print("缺少 model/models/model_bundle.joblib，请先放入模型文件")
        return 1

    if not arguments.reuse:
        if RUN.exists():
            shutil.rmtree(RUN)
        env = dict(os.environ)
        env.update(
            OPENBLAS_NUM_THREADS="1",
            MKL_NUM_THREADS="1",
            OMP_NUM_THREADS="1",
            NUMEXPR_NUM_THREADS="1",
        )
        command = [
            sys.executable,
            "-X",
            "utf8",
            str(HERE / "program" / "run_pipeline.py"),
            "--stage",
            "infer",
            "--forecast-file",
            str(HERE / "inputs" / "forecast_20261009.csv"),
            "--model-dir",
            str(HERE / "model"),
            "--output-dir",
            str(RUN),
            "--jobs",
            "1",
        ]
        print("运行: run_pipeline.py --stage infer", flush=True)
        result = subprocess.run(command, cwd=HERE, env=env)
        if result.returncode != 0:
            print(f"生成失败，退出码 {result.returncode}")
            return 1

    failures = 0
    for name in TARGETS:
        ok, detail = compare(name)
        print(f"{'PASS' if ok else 'FAIL'}  {name}  [{detail}]")
        failures += 0 if ok else 1

    print()
    if failures:
        print(f"{failures} 个文件与冻结结果不一致")
        return 1
    print("验收通过：本包可在当前环境完整复现冻结场景")
    print(f"输出目录: {RUN}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
