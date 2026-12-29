import os
import sys
import json
import argparse
import unicodedata
from itertools import zip_longest
from pathlib import Path
from typing import Literal, Optional
from pydantic import BaseModel, Field


INDEX_FILENAME = "index.jsonl"
TRAJECTORY_DIR = Path("logs_proxy/traj")


def check_date_range(file: Path, date_start: str, date_end: str):
    """判断日志是否符合筛选日期"""
    file_date = file.name.split('_')[0]
    return True if date_start <= file_date <= date_end else False


def find_first_key_value(obj, target_key, value_type):
    """
    深度优先递归遍历 JSON 对象（dict/list），
    返回第一个键为 target_key 且符合 value_type 类型的值，
    若未找到则返回 None。
    """
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == target_key and isinstance(value, value_type):
                if value_type == str:
                    return value
                elif value_type == int and value > 0:
                    return value
            if isinstance(value, (dict, list)):
                result = find_first_key_value(value, target_key, value_type)
                if result is not None:
                    return result
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                result = find_first_key_value(item, target_key, value_type)
                if result is not None:
                    return result
    return None


class DataItem(BaseModel):
    """对应 /statistic 返回的 data 列表中的单个记录"""
    model: str
    date_start: str
    date_end: str
    status: Literal['success', 'error']
    count: int = 0
    input_token_num: int = 0
    output_token_num: int = 0
    cache_read_token_num: int = 0
    cache_write_token_num: int = 0
    reject_count: int = 0
    reject_fallback: int = 0
    reject_tok_in: int = 0
    reject_tok_out: int = 0
    usage_missing: int = 0
    error_counts: dict[str, int] = Field(default_factory=dict)
    error_examples: dict[str, str] = Field(default_factory=dict)
    stream_counts: dict[str, int] = Field(default_factory=dict)


class SummaryItem(BaseModel):
    """对应 /statistic 返回的 summary 列表中的单个汇总项"""
    count: int = 0
    status: Literal['success', 'error']
    total_input: int = 0
    total_output: int = 0
    total_cache_read: int = 0
    total_cache_write: int = 0


def find_files(filter_suffix="*-res.json"):
    """扫描旧版按请求保存的响应文件。"""
    for _dir in os.listdir():
        if os.path.isdir(_dir) and _dir.startswith("logs_"):
            for file in Path(_dir).rglob(filter_suffix):
                yield file


def _load_index_file(index_path: str) -> Optional[list]:
    """从 index.jsonl 加载条目。文件不存在时返回 None。"""
    if not os.path.exists(index_path):
        return None
    entries = []
    with open(index_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
                if isinstance(entry, dict):
                    entries.append(entry)
            except json.JSONDecodeError:
                pass
    return entries


def _collect_index_files() -> list[Path]:
    """收集网关索引和 Lite 旧版的索引。"""
    index_files: list[Path] = []
    gateway_index = TRAJECTORY_DIR / INDEX_FILENAME
    if gateway_index.is_file():
        index_files.append(gateway_index)
    for d in os.listdir():
        if os.path.isdir(d) and d.startswith("logs_"):
            idx = Path(d) / INDEX_FILENAME
            if idx.is_file():
                index_files.append(idx)
    return index_files


def _matches_model(model: str, model_filter: str) -> bool:
    """按逗号分隔的模型名过滤，忽略大小写。"""
    return not model_filter or model.casefold() in {name.strip().casefold() for name in model_filter.split(",")}


def cache_tokens_from_usage(usage: dict) -> tuple[int, int]:
    """读取 Responses、Chat Completions、Messages 的缓存 token。"""
    details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
    cache_creation = usage.get("cache_creation") or {}
    read = usage.get("cache_read_input_tokens") or usage.get("cached_tokens") or details.get("cached_tokens") or 0
    write = usage.get("cache_creation_input_tokens") or 0
    write = write or (cache_creation.get("ephemeral_5m_input_tokens") or 0) + (cache_creation.get("ephemeral_1h_input_tokens") or 0)
    return int(read), int(write)


def _cache_tokens_from_trace(index_file: Path, entry: dict) -> tuple[int, int]:
    """新索引直接读取；旧索引按 offset 从原始响应恢复缓存用量。"""
    if "tok_cache_read" in entry or "tok_cache_write" in entry:
        return entry.get("tok_cache_read") or 0, entry.get("tok_cache_write") or 0
    try:
        data_file = index_file.parent / entry["file"]
        with data_file.open("rb") as f:
            f.seek(entry["offset"])
            trace = json.loads(f.read(entry["length"]))
    except (KeyError, OSError, ValueError, TypeError, json.JSONDecodeError):
        return 0, 0

    response = trace.get("res") or {}
    cache_read = cache_write = 0
    for chunk in [response.get("json") or {}, *(response.get("chunks") or [])]:
        if not isinstance(chunk, dict):
            continue
        for usage in (chunk.get("usage"), (chunk.get("message") or {}).get("usage"),
                      (chunk.get("response") or {}).get("usage")):
            if isinstance(usage, dict):
                read, write = cache_tokens_from_usage(usage)
                cache_read = read or cache_read
                cache_write = write or cache_write
    return cache_read, cache_write


def _aggregate_index_entries(entries, model_filter, date_start, date_end, status, model_count_data, index_file: Path):
    """将 index 条目聚合到 model_count_data 字典中。"""
    for entry in entries:
        ts = entry.get("ts", "")
        entry_date = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}" if ts.isdigit() else ts[:10]
        if not (date_start <= entry_date <= date_end):
            continue

        _model = entry.get("model", "") or ""
        if not _model:
            continue

        if not _matches_model(_model, model_filter):
            continue

        tok_in = entry.get("tok_in", 0) or 0
        tok_out = entry.get("tok_out", 0) or 0
        tok_cache_read, tok_cache_write = _cache_tokens_from_trace(index_file, entry)
        stream_status = entry.get("stream_status")

        # 新索引用 HTTP 和流完成状态记录成败，旧索引沿用原有口径。
        is_success = bool(entry.get("success", False)) and ("status_code" in entry or tok_out > 0)

        if _model not in model_count_data:
            model_count_data[_model] = {
                "success": DataItem(model=_model, date_start=date_start, date_end=date_end, status="success"),
                "error": DataItem(model=_model, date_start=date_start, date_end=date_end, status="error"),
            }

        if status not in ("全部", "成功" if is_success else "失败"):
            continue
        item = model_count_data[_model]["success" if is_success else "error"]
        # 失败步骤拆出的拒采用量归到成功生成的 Token，不增加放行次数或实际采样次数。
        if entry.get("record_type") != "rejected_usage":
            item.count += 1
        # tok_in/out 已包含拒采，下面的拒采字段只用于明细，不能再次加进总量。
        item.input_token_num += tok_in
        item.output_token_num += tok_out
        item.cache_read_token_num += tok_cache_read
        item.cache_write_token_num += tok_cache_write
        if "reject_count" in entry:
            item.reject_count += entry["reject_count"]
            item.reject_tok_in += entry.get("reject_tok_in", 0)
            item.reject_tok_out += entry.get("reject_tok_out", 0)
        item.reject_fallback += int(bool(entry.get("reject_fallback")))
        item.usage_missing += entry.get("usage_missing", 0)
        if is_success:
            if stream_status:
                item.stream_counts[stream_status] = item.stream_counts.get(stream_status, 0) + 1
        else:
            reason = entry.get("error_message")
            error_type = entry.get("error_type")
            if not error_type and isinstance(reason, dict):
                exception = reason.get("exception")
                if isinstance(exception, list) and exception:
                    error_type = str(exception[-1]).strip().split("\n", 1)[0].split(":", 1)[0].rsplit(".", 1)[-1]
            if stream_status:
                reason = stream_status
            elif (entry.get("status_code") or 0) >= 400:
                reason = f"HTTP {entry['status_code']}"
            elif error_type:
                reason = f"请求取消（{error_type}）" if error_type == "CancelledError" else error_type
            else:
                reason = reason if isinstance(reason, str) and reason else "未记录失败原因"
            errors = item.error_counts
            errors[reason] = errors.get(reason, 0) + 1
            if entry.get("id"):
                item.error_examples.setdefault(reason, entry["id"])


def _table(headers, rows):
    """用等宽纯文本排版，中文全角字符占两列，数字靠右。"""
    def width(text):
        return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)

    cells = [headers, *rows]
    widths = [max(width(str(v)) for v in col) for col in zip(*cells)]
    line = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
    lines = [line]
    for i, row in enumerate(cells):
        fields = []
        for value, w in zip(row, widths):
            text = str(value)
            pad = " " * (w - width(text))
            fields.append(pad + text if isinstance(value, int) else text + pad)
        lines.append("| " + " | ".join(fields) + " |")
        if i == 0:
            lines.append(line)
    lines.append(line)
    return "\n".join(lines)


def statistic_tokens(model: str = '', date_start: str = '', date_end: str = '', status: str = '全部', **kwargs) -> dict:
    """
    统计token数。优先从 index.jsonl 快速加载，不存在时降级扫描 res 文件。
    :param model: 过滤模型，忽略大小写，多个模型用,拼接
    :param date_start: 过滤日期-开启，格式YYYY-MM-DD
    :param date_end: 过滤日期-结束，格式YYYY-MM-DD
    :param status: 过滤状态: 全部、成功、失败
    :return: dict
    """
    if not date_start:
        date_start = '2000-01-01'
    if not date_end:
        date_end = '9999-12-31'

    model_count_data = dict()
    res_data = list()

    # ---- 快速路径：index.jsonl ----
    index_files = _collect_index_files()
    if index_files:
        for index_file in index_files:
            entries = _load_index_file(str(index_file))
            if entries is not None:
                _aggregate_index_entries(entries, model, date_start, date_end, status, model_count_data, index_file)
    else:
        # ---- 降级路径：扫描所有 res 文件 ----
        for file in find_files():
            if not check_date_range(file, date_start, date_end):
                continue
            with open(file, 'r', encoding='utf8') as f:
                raw_data = f.read()
            try:
                data = json.loads(raw_data)
            except Exception as e:
                print(f"{file} json load error: {e}", file=sys.stderr)
                continue
            _model = find_first_key_value(data, 'model', str)
            if not isinstance(_model, str):
                continue
            if not _matches_model(_model, model):
                continue

            if _model not in model_count_data:
                model_count_data[_model] = {
                    "success": DataItem(model=_model, date_start=date_start, date_end=date_end, status="success"),
                    "error": DataItem(model=_model, date_start=date_start, date_end=date_end, status="error"),
                }

            token_key_in = ['input_tokens', 'prompt_tokens']
            for key_in in token_key_in:
                token_in = find_first_key_value(data, key_in, int)
                if token_in:
                    break
            else:
                token_in = 0

            token_key_out = ['output_tokens', 'completion_tokens']
            for key_out in token_key_out:
                token_out = find_first_key_value(data, key_out, int)
                if token_out:
                    break
            else:
                token_out = 0

            if status in ["全部", "成功"] and token_out > 0:
                model_count_data[_model]["success"].count += 1
                model_count_data[_model]["success"].input_token_num += token_in
                model_count_data[_model]["success"].output_token_num += token_out
            elif status in ["全部", "失败"] and token_out == 0:
                model_count_data[_model]["error"].count += 1
                model_count_data[_model]["error"].input_token_num += token_in
                reason = (find_first_key_value(data, 'message', str) or find_first_key_value(data, 'error', str)
                          or find_first_key_value(data, 'detail', str) or "未记录失败原因")
                errors = model_count_data[_model]["error"].error_counts
                errors[reason] = errors.get(reason, 0) + 1

    for groups in model_count_data.values():
        for item in groups.values():
            # 兼容失败步骤单独记录的拒采用量。
            if not item.count and not item.reject_count:
                continue
            exclude = {"error_counts", "error_examples"} if item.status == "success" else {"stream_counts"}
            # 旧索引和未开启拒采的任务保持原有 /statistic 响应结构。
            if not item.reject_count:
                exclude.update(("reject_count", "reject_tok_in", "reject_tok_out"))
            if not item.reject_fallback:
                exclude.add("reject_fallback")
            if not item.usage_missing:
                exclude.add("usage_missing")
            res_data.append(item.model_dump(exclude=exclude))

    summary_success = SummaryItem(status="success")
    summary_error = SummaryItem(status="error")
    for data in res_data:
        if data['status'] == 'success':
            summary_success.count += data['count']
            summary_success.total_input += data['input_token_num']
            summary_success.total_output += data['output_token_num']
            summary_success.total_cache_read += data['cache_read_token_num']
            summary_success.total_cache_write += data['cache_write_token_num']
        elif data['status'] == 'error':
            summary_error.count += data['count']
            summary_error.total_input += data['input_token_num']
            summary_error.total_output += data['output_token_num']
            summary_error.total_cache_read += data['cache_read_token_num']
            summary_error.total_cache_write += data['cache_write_token_num']

    res = {"data": res_data, "summary": [summary_success.model_dump(), summary_error.model_dump()]}

    rejected = sum(d.get("reject_count", 0) for d in res_data)
    reject_in = sum(d.get("reject_tok_in", 0) for d in res_data)
    reject_out = sum(d.get("reject_tok_out", 0) for d in res_data)
    missing = sum(d.get("usage_missing", 0) for d in res_data)
    total_in = summary_success.total_input + summary_error.total_input
    total_out = summary_success.total_output + summary_error.total_output
    total = total_in + total_out

    # Hive 逐行读取这四个“名称: 数值”字段，保留原标签，且每行只放一个。
    overview = [
        f"成功调用次数: {summary_success.count}",
        f"失败调用次数: {summary_error.count}",
        f"总输入 Tokens: {total_in}",
        f"总输出 Tokens: {total_out}",
        f"总 Tokens: {total}",
        f"总缓存读取 Tokens: {summary_success.total_cache_read + summary_error.total_cache_read}",
        f"总缓存写入 Tokens: {summary_success.total_cache_write + summary_error.total_cache_write}",
    ]
    fallbacks = sum(d.get("reject_fallback", 0) for d in res_data)
    tables = ["API 调用统计摘要"]
    if rejected or fallbacks:
        # 耗尽放行的最后一轮已经是一次成功调用，不能再算一次拒采。
        samples = summary_success.count + rejected
        sampling = [
            f"采样次数: {samples}",
            f"拒绝采样次数: {rejected}",
            f"拒采率: {rejected / samples:.2%}" if samples else "拒采率: -",
            f"耗尽放行次数: {fallbacks}",
            f"拒采 Token 占比: {(reject_in + reject_out) / total:.2%}" if total else "拒采 Token 占比: -",
        ]
        tables.append(_table(["调用与用量", "逐步拒采"], zip_longest(overview, sampling, fillvalue="")))
    else:
        tables.append(_table(["调用与用量"], [(v,) for v in overview]))

    usage = [("成功", summary_success.total_input, summary_success.total_output),
             ("失败", summary_error.total_input, summary_error.total_output)]
    if rejected:
        usage.extend([("其中拒采", reject_in, reject_out),
                      ("非拒采", total_in - reject_in, total_out - reject_out)])
    tables.append(_table(["用量分类", "输入 Tokens", "输出 Tokens", "合计 Tokens"],
                         [(label, tin, tout, tin + tout) for label, tin, tout in usage]))
    if missing:
        tables.append(f"用量上报不完整的响应次数: {missing}（仅统计上游已返回的用量）")

    models, details = [], []
    for data in res_data:
        name = data["model"]
        tin, tout = data["input_token_num"], data["output_token_num"]
        ok = data["status"] == "success"
        models.append((name, "成功" if ok else "失败", data["count"], tin, tout, tin + tout,
                       data["cache_read_token_num"], data["cache_write_token_num"]))
        for reason, count in data["stream_counts" if ok else "error_counts"].items():
            example = data.get("error_examples", {}).get(reason, "")
            details.append((name, "流式" if ok else "失败", " ".join(reason.splitlines()), count, example))
    if models:
        tables.append(_table(["模型", "状态", "次数", "输入 Tokens", "输出 Tokens", "合计 Tokens",
                              "缓存读取", "缓存写入"], models))
    if details:
        tables.append(_table(["模型", "类型", "流状态或失败原因", "次数", "示例请求 ID"], details))
    print("\n\n".join(tables))
    return res


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", "-m", type=str, default="", help="过滤模型，忽略大小写，多个模型用,拼接")
    parser.add_argument("--date_start", "-s", type=str, default="", help="过滤日期-开启，格式YYYY-MM-DD")
    parser.add_argument("--date_end", "-e", type=str, default="", help="过滤日期-结束，格式YYYY-MM-DD")
    parser.add_argument("--status", "-t", type=str, default="全部", help="过滤状态: 全部、成功、失败")
    args = parser.parse_args()

    statistic_tokens(**args.__dict__)
