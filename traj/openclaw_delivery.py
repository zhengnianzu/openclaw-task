"""识别 OpenClaw 的重复回复，避免重复计算用量。"""

# 来源：Roller 0.8.0（Valen-Team/Roller），Apache-2.0（https://www.apache.org/licenses/LICENSE-2.0）。
# 本项目从 openclaw_usage、openclaw_delivery 提取并调整，仅保留任务端转换所需逻辑。
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Any, Literal


TOKEN_FIELDS = ("input", "output", "cacheRead", "cacheWrite", "totalTokens")
_ALIASES = {"input": "input_tokens", "output": "output_tokens"}
TokenCounts = tuple[int | float, ...]


def _valid_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value >= 0
        and (not isinstance(value, float) or isfinite(value))
    )


@dataclass(frozen=True)
class OpenClawUsage:
    counts: TokenCounts
    # 计数异常时仍保留合法字段，但不能据此判定两次调用重复。
    matchable: bool

    @classmethod
    def parse(cls, raw: Any) -> OpenClawUsage | None:
        if not isinstance(raw, dict):
            return None
        # 原生字段优先，不能用别名掩盖异常计数。
        components = [
            raw.get(key, raw.get(_ALIASES.get(key, key), 0))
            for key in TOKEN_FIELDS[:-1]
        ]
        matchable = all(_valid_number(value) for value in components)
        components = [value if _valid_number(value) else 0 for value in components]
        total = raw.get("totalTokens")
        # 某些 CLI 的 totalTokens 只代表最后一次请求，只有缺失或非法时才求和。
        if not _valid_number(total):
            matchable = matchable and total is None
            total = sum(components)
        return cls(counts=(*components, total), matchable=matchable)


@dataclass(frozen=True)
class DeliveryDecision:
    skip_message: bool = False
    skip_usage: bool = False


def _stop_reason(message: dict[str, Any]) -> Any:
    return message.get("stopReason", message.get("stop_reason"))


def _same_source(left: dict[str, Any], right: dict[str, Any]) -> bool:
    # Missing identifiers match only other missing identifiers in legacy raw.
    return all(left.get(key) == right.get(key) for key in ("provider", "model"))


def block_separator(message: dict[str, Any]) -> str:
    """Chat Completions 把同一段文字切成多个片段，拼接时不额外插入换行。"""
    return "" if message.get("api") == "openai-completions" else "\n"


def _text(message: dict[str, Any], *, plain_only: bool) -> str | None:
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return None
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif (
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ):
            parts.append(block["text"])
        elif (
            not plain_only
            and isinstance(block, dict)
            and block.get("type") in {"thinking", "reasoning"}
        ):
            continue
        else:
            # Never discard a CLI message carrying tools, media or new reasoning.
            return None
    return block_separator(message).join(parts).strip()


def _visible_text(message: dict[str, Any]) -> str:
    """Text blocks of a provider row, ignoring its reasoning and tool calls."""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return (
        block_separator(message)
        .join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )
        .strip()
    )


@dataclass
class _ProviderRecord:
    message: dict[str, Any]
    usage: OpenClawUsage | None


_MatchScope = Literal["last_call", "turn_total"]


def _match_usage(
    usage: OpenClawUsage | None, records: list[_ProviderRecord]
) -> _MatchScope | None:
    if usage is None or not usage.matchable or not any(usage.counts) or not records:
        return None
    last = records[-1].usage
    if last is not None and last.matchable and usage.counts == last.counts:
        return "last_call"
    known = [
        record.usage.counts
        for record in records
        if record.usage is not None and record.usage.matchable
    ]
    if len(known) == len(records):
        total = tuple(sum(column) for column in zip(*known))
        if usage.counts == total:
            return "turn_total"
        # CLI 可能上报整轮累计的分项计数，却只上报最后一次请求的总数。
        components, reported_total = usage.counts[:-1], usage.counts[-1]
        latest_total = known[-1][-1]
        if (
            any(components)
            and components == total[:-1]
            and latest_total > 0
            and reported_total == latest_total
        ):
            return "turn_total"
    return None


class OpenClawDeliveryTracker:
    """按用户轮次记录模型回复，识别 CLI 重复投递。

    只有同来源的最近回复可以去重。sessions_yield 可能合并整轮文本，
    此时还需核对整轮用量，避免误删工具调用或新回复。
    """

    def __init__(self) -> None:
        self._providers: list[_ProviderRecord] = []
        self._latest: dict[str, Any] | None = None
        self._delivered_text: str | None = None
        # Visible text of this turn's provider rows, in order.
        self._turn_texts: list[str] = []

    def _invalidate_delivery(self) -> None:
        self._latest = None
        self._delivered_text = None

    def _reset(self) -> None:
        self._providers.clear()
        self._turn_texts.clear()
        self._invalidate_delivery()

    def _delivers_yielded_turn(self, latest: dict[str, Any], visible: str) -> bool:
        content = latest.get("content")
        yielded = isinstance(content, list) and any(
            isinstance(block, dict)
            and block.get("type") == "toolCall"
            and block.get("name") == "sessions_yield"
            for block in content
        )
        return yielded and visible in {
            separator.join(self._turn_texts) for separator in ("\n", "\n\n")
        }

    def observe(self, event: dict[str, Any]) -> DeliveryDecision:
        if event.get("type") in {"session", "compaction"}:
            self._reset()
        if event.get("type") != "message":
            return DeliveryDecision()
        message = event.get("message")
        if not isinstance(message, dict):
            return DeliveryDecision()
        if message.get("role") == "user":
            self._reset()
            return DeliveryDecision()
        if message.get("role") != "assistant":
            return DeliveryDecision()
        if message.get("api") != "cli":
            usage = OpenClawUsage.parse(message.get("usage"))
            self._providers.append(_ProviderRecord(message, usage))
            self._latest = message
            self._delivered_text = (
                _text(message, plain_only=False)
                if _stop_reason(message) in {None, "stop", "end_turn"}
                else None
            )
            emitted = _visible_text(message)
            if emitted:
                self._turn_texts.append(emitted)
            return DeliveryDecision()

        latest = self._latest
        visible = _text(message, plain_only=True)
        if (
            latest is None
            or not _same_source(message, latest)
            or _stop_reason(latest) in {"error", "aborted"}
            or visible is None
            or _stop_reason(message) not in {None, "stop", "end_turn"}
        ):
            self._invalidate_delivery()
            return DeliveryDecision()

        # 重试成功的累计用量可能包含之前失败的调用。
        source_rows = [
            row for row in self._providers if _same_source(message, row.message)
        ]
        usage = OpenClawUsage.parse(message.get("usage"))
        scope = _match_usage(usage, source_rows)
        same_text = bool(visible) and (
            visible == self._delivered_text
            or (scope == "turn_total" and self._delivers_yielded_turn(latest, visible))
        )
        no_usage = message.get("usage") is None or (
            usage is not None and usage.matchable and not any(usage.counts)
        )
        skip_message = same_text and (scope is not None or no_usage)
        if not skip_message and scope is None:
            self._invalidate_delivery()
            return DeliveryDecision()

        self._delivered_text = visible
        return DeliveryDecision(skip_message=skip_message, skip_usage=True)
