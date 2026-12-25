"""轨迹文件的读写与路径清理。"""

# 来源：Roller 0.8.0（Valen-Team/Roller），Apache-2.0（https://www.apache.org/licenses/LICENSE-2.0）。
# 本项目从 storage、capture 提取并调整，仅保留任务端转换所需逻辑。
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError(f"non-object record in {path.name}")
                rows.append(row)
    return rows


def safe_component(value: str, max_length: int = 80) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._-") or "item"
    if cleaned == value and len(cleaned) <= max_length:
        return cleaned
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
    prefix = cleaned[: max_length - len(digest) - 1].rstrip("._-") or "item"
    return f"{prefix}-{digest}"


def atomic_write_json(path: Path, payload: Any, *, jsonl: bool = False) -> None:
    """先在同目录写完整文件，再原子替换。保留 Roller 的缩进和 JSONL 分隔符。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            if jsonl:
                for row in payload:
                    stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            else:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    atomic_write_json(path, rows, jsonl=True)
