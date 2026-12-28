# -*- coding: utf-8 -*-
"""Hive 流水线 reformat 步骤：从沙箱日志和本地网关记录导出 Roller / PanguML 产物。

与 scripts/task_status.py:run_stats 末尾的内嵌导出是同一套逻辑（export_roller /
export_panguml，同样的输入与输出目录），只是挪成独立步骤，由 Hive 在 rollout 之后、
同一个沙箱里调用。rollout 步骤此时带 HIVE_SKIP_INLINE_EXPORT=1，不再内嵌导出。

接口（hive.step-input/v1 → hive.step-result/v1，见 openclaw-hive/utils/pipeline.py）：
  输入  HIVE_STEP_INPUT 指向的 input.json，必需的三个 inputs：
          task_root   代码目录（含 logs/、logs_proxy/）
          stats       logs/traj_stats_result.json（主会话路径在里面）
          proxy_logs  logs_proxy/（本地网关记录，export_roller 经 task_root 读取）
        step.params.formats: ["roller", "panguml"] 的子集，缺省两者都导出
  输出  HIVE_STEP_OUTPUT 指向的 result.json：
          decision  pass = 至少一条 ACTF；reject = 没有可用轨迹；error = 导出异常
          outputs   roller / panguml 目录（相对 task_root）
          params    sft_count / segment_count，供下游使用

命令行（沙箱外手工重跑）：
  python scripts/step_reformat.py --step-input in.json --step-output out.json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import traceback
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

RESULT_SCHEMA = "hive.step-result/v1"
FORMATS = ("roller", "panguml")


def _count_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    with path.open("rb") as f:
        return sum(1 for line in f if line.strip())


def _apply_path_map(stats: dict, path_map: dict) -> dict:
    """换沙箱时把 stats 里记录的原沙箱绝对路径改写到新位置（同沙箱时 path_map 为空）。"""
    if not path_map:
        return stats

    def norm(p: str) -> str:
        # Windows 沙箱记录的是 C:\Users\...，统一成正斜杠再比前缀。
        return str(p).replace("\\", "/").rstrip("/")

    prefixes = sorted(((norm(k), norm(v)) for k, v in path_map.items()),
                      key=lambda kv: len(kv[0]), reverse=True)
    for agent in stats.get("agents") or []:
        traj = agent.get("trajectory")
        if not traj:
            continue
        t = norm(traj)
        for old, new in prefixes:
            if t == old or t.startswith(old + "/"):
                agent["trajectory"] = new + t[len(old):]
                break
    return stats


def _input_path(step_input: dict, name: str) -> Path:
    spec = (step_input.get("inputs") or {}).get(name)
    if not spec or not spec.get("local_path"):
        raise ValueError(f"input.json 缺少必需输入 {name}")
    return Path(spec["local_path"])


def run(step_input: dict) -> dict:
    task_root = _input_path(step_input, "task_root")
    stats_path = _input_path(step_input, "stats")
    proxy_logs = _input_path(step_input, "proxy_logs")
    params = (step_input.get("step") or {}).get("params") or {}
    formats = [f for f in (params.get("formats") or FORMATS) if f in FORMATS]
    if "panguml" in formats and "roller" not in formats:
        # export_panguml 复用 roller/ 下的转换结果，必须先导出 roller。
        formats.insert(0, "roller")

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    stats = _apply_path_map(stats, step_input.get("path_map") or {})

    from scripts.task_status import EXPORT_HARNESSES
    harness = stats.get("harness")
    if harness not in EXPORT_HARNESSES:
        return {"decision": "reject", "outputs": {}, "params": {}, "metrics": {},
                "error": f"harness={harness} 不支持 Roller 导出"}
    if not (proxy_logs / "traj" / "data").is_dir():
        print(f"[reformat] 警告：{proxy_logs}/traj/data 不存在，只能按会话文件导出")

    if harness == "opencode":
        # 旧实例的 SQLite 是与任务目录同名的单个对象，restore 只查目录内的 opencode.db。
        missing = [a for a in stats["agents"] if not a.get("trajectory") or not Path(a["trajectory"]).is_file()]
        db = task_root / "opencode.db"
        root = params.get("legacy_opencode_obs_root")
        if missing and root and not db.is_file():
            if not root.startswith("obs://"):
                raise ValueError("legacy_opencode_obs_root 需要完整的 obs:// 源目录")
            exe = shutil.which("obsutil") or str(Path.home() / "obsutil/obsutil")
            uri = root.rstrip("/") + "/" + Path(step_input["task"]["config_name"]).stem
            subprocess.run([exe, "cp", uri, str(db), "-f"], check=True)
        for agent in missing:
            agent["trajectory"] = str(db) if db.is_file() else None

    # 输出目录与 run_stats 的内嵌导出完全一致：traj_stats_result.json 同级目录下。
    logs_dir = stats_path.parent
    roller_dir = logs_dir / "roller"
    panguml_dir = logs_dir / "panguml"
    outputs = {}
    if "roller" in formats:
        from traj.export_roller import export_roller
        export_roller(stats, task_root, roller_dir, allow_valid_prefix=params.get("allow_valid_prefix", True))
        outputs["roller"] = {"path": os.path.relpath(roller_dir, task_root), "kind": "dir"}
    if "panguml" in formats:
        from traj.export_panguml import export_panguml
        export_panguml(stats, task_root, panguml_dir)
        outputs["panguml"] = {"path": os.path.relpath(panguml_dir, task_root), "kind": "dir"}

    actf = sum(1 for _ in roller_dir.rglob("trace_ACTF.json")) if roller_dir.is_dir() else 0
    sft = _count_lines(roller_dir / "sft.jsonl")
    segments = _count_lines(roller_dir / "sft_segments.jsonl")
    metrics = {"actf": actf, "sft": sft, "segments": segments,
               "panguml_files": sum(1 for p in panguml_dir.rglob("*") if p.is_file()) if panguml_dir.is_dir() else 0}
    error = None if actf else "没有转换出可用的 ACTF 轨迹"
    if actf and params.get("require_sft") and not (sft or segments):
        error = "仅生成 ACTF，没有有效 SFT 或分段"
    return {
        "decision": "reject" if error else "pass",
        "outputs": outputs,
        "params": {"sft_count": sft, "segment_count": segments, "harness": harness},
        "metrics": metrics,
        "error": error,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Hive 流水线 reformat 步骤")
    parser.add_argument("--step-input", default=os.environ.get("HIVE_STEP_INPUT", ""))
    parser.add_argument("--step-output", default=os.environ.get("HIVE_STEP_OUTPUT", ""))
    args = parser.parse_args()
    if not args.step_input or not args.step_output:
        print("[reformat] 需要 --step-input/--step-output 或 HIVE_STEP_INPUT/HIVE_STEP_OUTPUT")
        return 2

    step_input = {}
    try:
        step_input = json.loads(Path(args.step_input).read_text(encoding="utf-8"))
        result = run(step_input)
        code = 0
    except Exception as exc:
        traceback.print_exc()
        result = {"decision": "error", "outputs": {}, "params": {}, "metrics": {},
                  "error": f"{type(exc).__name__}: {exc}"}
        code = 1

    step = step_input.get("step") or {}
    result = {"schema": RESULT_SCHEMA, "step": step.get("id", "reformat"),
              "attempt": step.get("attempt", 1), **result}
    out = Path(args.step_output)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(out)
    print(f"[reformat] decision={result['decision']} metrics={result.get('metrics')}")
    return code


if __name__ == "__main__":
    sys.exit(main())
