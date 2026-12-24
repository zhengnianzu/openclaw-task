import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
import httpx
from openai import OpenAI

from src.api_health import api_error_status, api_wait_enabled, raise_for_rejection_error, wait_for_api
from src.extract_harness_main_model import ModelConnection

if TYPE_CHECKING:
    from src.config import MultiTurnConfig

logger = logging.getLogger("harness_automation")

# 配置 api_use.log，每次调用追加一行 JSON
api_logger = logging.getLogger("api_use")
api_logger.setLevel(logging.INFO)
log_dir = Path(__file__).parent / "logs"
log_dir.mkdir(exist_ok=True)
_handler = logging.FileHandler(log_dir / "api_use.log", encoding="utf-8")
_handler.setFormatter(logging.Formatter("%(message)s"))
api_logger.addHandler(_handler)
api_logger.propagate = False  # 只落 api_use.log, 不冒泡到 root 打印到控制台(同 evaluator_use)

PROMPT_FILE = Path(__file__).parent / "system_prompt.md"


class User_simulator:
    def __init__(
        self,
        origin_query: str,
        user_profile: str = "",
        user_directory: str = "",
        prompt_file: str | Path = PROMPT_FILE,
        model: str = "gpt-4o",
        api_key: str | None = None,
        base_url: str | None = None,
        proxy: str | None = None
    ):
        """
        Args:
            origin_query: 用户的原始任务描述
            user_profile: 用户画像，描述用户身份、偏好等特征
            user_directory: 用户文件目录，描述用户可访问的文件结构
            prompt_file: system prompt 模板文件路径，默认读取同目录下的 system_prompt.md
            model: 使用的 OpenAI 模型名称
            api_key: OpenAI API key，为 None 时从环境变量 OPENAI_API_KEY 读取
            base_url: 自定义 API base URL，为 None 时使用默认值
        """
        self._template = Path(prompt_file).read_text(encoding="utf-8")

        # 用户画像由装配层(openclaw_automation.create_simulator)按 user_dir.profile_file 读好后传入;
        # simulator 只认传入值,不再自读固定文件名 user_profile.json(消除双读/覆盖与文件名写死)。
        self._user_profile = user_profile
        self._user_directory = user_directory
        self._current_origin_query = origin_query
        # 当前时间不再于 __init__ 缓存:多轮对话里 user 发起每一轮回复的真实时刻不同,
        # 缓存初始化时刻会让"最近/今年/本周"等相对语义永远停在会话开始那一刻。
        # 改为 chat() 每次调用时现算(_now_str),保证时间随真实调用时刻推进。
        self.model = model
        self.proxy = proxy
        self.messages: list[dict] = []  # 记录对话历史，用于拼入 system prompt
        self.client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            http_client=httpx.Client(verify=False, proxy=proxy),
        )

    @staticmethod
    def _now_str() -> str:
        """当前时刻字符串,每次调用现算——供相对时间语义(最近/今年/本周等)锚定真实"现在"。"""
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _render(
        self,
        origin_query: str,
        conversation_history: str = "",
        evaluator_feedback: str = "",
    ) -> str:
        # 元数据占位串一律用语言中立写法(英文/方括号标签),避免中文元文本反过来
        # 把"作答语种"带偏——语种只应由 Origin_query 决定(见 system_prompt.md 回复语言一节)。
        return (
            self._template
            .replace("{origin_query}", origin_query)
            .replace("{user_profile}", self._user_profile)
            .replace("{user_directory}", self._user_directory)
            .replace("{current_time}", self._now_str())
            .replace("{conversation_history}", conversation_history)
            .replace("{evaluator_feedback}", evaluator_feedback or "(no evaluator feedback this turn)")
        )

    def update_origin_query(self, origin_query: str) -> None:
        """更新 Origin_query，保留现有对话历史。"""
        self._current_origin_query = origin_query

    def _build_history_str(self) -> str:
        # 角色标签/占位串用语言中立的 [user] / [agent],不用中文"用户/Agent":
        # 历史里出现的中文标签会诱导 simulator 用中文作答,而作答语种应只跟随 Origin_query。
        if not self.messages:
            return "(no conversation history yet)"
        lines = []
        for msg in self.messages:
            role = "user" if msg["role"] == "assistant" else "agent"
            lines.append(f"[{role}]: {msg['content']}")
        return "\n".join(lines)

    def chat(self, query: str, evaluator_feedback: str | None = None, **kwargs) -> str:
        """保留独立脚本使用的同步入口。"""
        return asyncio.run(self.achat(query, evaluator_feedback, **kwargs))

    async def achat(
        self, query: str, evaluator_feedback: str | None = None, *,
        multi_turn: "MultiTurnConfig | None" = None, remaining_turns: int | None = None,
    ) -> str:
        """
        接收 agent 发来的消息（query），返回模拟用户的回复。

        Args:
            query: 当前轮 agent 发出的内容
            evaluator_feedback: 第三方 Evaluator 对本轮的证据化评估反馈，
                注入 system prompt 供 simulator 参考决策；None 表示本轮无评估。

        Returns:
            模拟用户的回复文本
        """
        # 将对话历史嵌入 system prompt，每次调用都是单轮（system + 单条 user）
        history_str = self._build_history_str()
        current_system = self._render(
            self._current_origin_query, history_str, evaluator_feedback or ""
        )
        if multi_turn is not None:
            current_system += (
                "\n\n# Multi-turn guidance\n"
                "This overrides the Origin_query-only scope and completion rules. Origin_query "
                "is the opening request; use the full goal and guide to naturally add, clarify "
                "or revise requirements as the dialogue progresses. Skip conditional guidance "
                "when its condition does not apply. Do not invent facts or requirements, reveal "
                "this guidance to the agent, or recite it verbatim. Keep the language of Origin_query. Declare "
                "completion only if the full goal has been met and necessary requirements have "
                "been communicated. If no turns remain, still judge the result; do not declare "
                "completion merely because the turn budget is exhausted.\n"
                f"Full goal: {multi_turn.full_goal}\n"
                f"Guide: {json.dumps(multi_turn.guide, ensure_ascii=False)}\n"
                f"Agent turns remaining: {remaining_turns}\n"
            )

        full_messages = [
            {"role": "system", "content": current_system},
            {"role": "user", "content": query},
        ]

        # 返回值健壮性: reasoning 类模型经 OpenAI 兼容接口时,token 可能全进
        # reasoning 通道、主 content 为空。取值兜底顺序:主 content → reasoning 字段;
        # 仍空则重试;重试(3 次)仍空则判为 simulator 自身失败,返回【Task_Failed】,
        # chat() 永不返回空串。(连续吐不出内容=simulator 坏了,判失败比判完成诚实,
        # 避免虚高成功率、掩盖故障。)
        last_exc = None
        response = None
        reply = ""
        # 只有空回复和普通错误占用三次机会，API 恢复后重发同一轮。
        failures = 0
        while failures < 3:
            try:
                # OpenAI 客户端是同步的，在线程中发请求，避免阻塞事件循环。
                response = await asyncio.to_thread(
                    self.client.chat.completions.create,
                    model=self.model,
                    messages=full_messages,
                )
            except Exception as e:
                raise_for_rejection_error(e)
                if api_wait_enabled() and (status := api_error_status(e)):
                    # 模拟器可以单独配置模型。只重试本次模拟回复，不重新执行主任务。
                    base = str(self.client.base_url).rstrip("/")
                    config = ModelConnection(base, self.client.api_key, self.model, "openai-completions")
                    logger.warning("用户模拟器 API 调用失败，开始轮询恢复，模型=%s，错误=HTTP %s", self.model, status)
                    await wait_for_api(config, endpoint=f"{base}/chat/completions",
                                       proxy=self.proxy, verify=False, trust_env=True)
                    continue
                last_exc = e
                failures += 1
                logger.warning("用户模拟器调用失败（第 %d/3 次）: %s", failures, e)
                continue

            reply = self._extract_reply(response)
            if reply:
                break
            failures += 1
            logger.warning(
                f"simulator 返回空内容 (attempt {failures}/3): "
                "主 content 与 reasoning 通道均为空,重试"
            )
        else:
            if last_exc is not None and response is None:
                raise last_exc
            logger.warning("simulator 重试 3 次仍为空,判为 simulator 失败,返回 Task_Failed")
            reply = "【Task_Failed】"

        # 记录本轮对话到历史（user=agent说的，assistant=simulator回复）
        self.messages.append({"role": "user", "content": query})
        self.messages.append({"role": "assistant", "content": reply})

        usage = getattr(response, "usage", None) if response is not None else None
        self._log_api_call(full_messages, reply, usage)

        return reply

    @staticmethod
    def _extract_reply(response) -> str:
        """从模型响应取回复文本,主 content 为空则回退 reasoning 文本通道。

        reasoning 类模型经 OpenAI 兼容接口时,最终文本可能落在
        message.reasoning_content / message.reasoning 等非标准字段。宽松读取,
        字段缺失一律视为空,不抛错。返回去除首尾空白后的文本(可能为空串)。
        """
        try:
            message = response.choices[0].message
        except (AttributeError, IndexError, TypeError):
            return ""

        def _read(field: str) -> str:
            val = getattr(message, field, None)
            if val is None and isinstance(message, dict):
                val = message.get(field)
            return val.strip() if isinstance(val, str) else ""

        return _read("content") or _read("reasoning_content") or _read("reasoning")

    def reset(self):
        """清空对话历史，开始新一轮对话。"""
        self.messages = []

    def _log_api_call(self, input_messages: list[dict], output: str, usage) -> None:
        record = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "model": self.model,
            "input": input_messages,
            "output": output,
            "usage": {
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "total_tokens": usage.total_tokens,
            } if usage is not None else {},
        }
        api_logger.info(json.dumps(record, ensure_ascii=False))
