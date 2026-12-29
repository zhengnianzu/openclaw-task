"""
统一自动化任务执行系统 (Harness Automation)

通过配置文件中的 harness_type 字段切换 :
- openclaw 
- openclaw-local
- hermes 
- claude-code
- openjiuwen
- opencode
- codex
- jiuwenswarm-dev
- jiuwenswarm-xiaoyi
- pi agent
- grok
- codebuddy (CodeBuddy Code)
- deepseek harness(dsh)
共享部分: Simulator 工厂、main/CLI 入口。
特有部分: WorkspaceManager / AgentManager 由 src/ 下的模块提供。
统一查询执行器: src.executor.execute_queries (回调注入差异)。
配置模型: src.config (AutomationConfig / ConfigLoader 等)。
"""

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from user_simulator import User_simulator

from src.api_health import api_wait_context
from src.config import AutomationConfig, ConfigLoader, load_agent_model_configs
from src.eval_isolation import (
    EVAL_ISOLATION_HARDENED as _EVAL_ISOLATION_HARDENED,
    RuntimeConfigRedactor,
    isolate_file_vault,
    restore_file_vault,
)
from scripts.task_status import run_stats

import time as _time
_RUN_ID = _time.strftime("%Y%m%dT%H%M%S")

PROJECT_ROOT = Path(__file__).parent.resolve()


# ============================================================================
# Logger
# ============================================================================

def _configure_windows_utf8_stdio() -> None:
    """避免 Windows 控制台/重定向输出使用本地代码页而产生中文乱码。"""
    if os.name != "nt":
        return

    # reconfigure 对原生控制台和重定向输出均有效；部分测试/嵌入环境的
    # stream 不提供该接口，因此按能力检测。
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except (OSError, ValueError):
                # IDE/服务宿主可能暴露一个不可重配置的包装流，不影响主流程。
                pass

    # 保证由本程序启动的 Python 子进程也沿用 UTF-8。
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")


def setup_logger(config_file: Optional[str] = None) -> logging.Logger:
    logger = logging.getLogger("harness_automation")
    logger.setLevel(logging.DEBUG)

    if logger.handlers:
        return logger

    log_dir = Path(__file__).parent / "logs"
    log_dir.mkdir(exist_ok=True)

    if config_file:
        log_name = Path(config_file).stem + ".log"
    else:
        log_name = "harness_automation.log"

    fh = logging.FileHandler(log_dir / log_name, encoding="utf-8", mode="w")
    fh.setLevel(logging.DEBUG)

    ch = logging.StreamHandler()
    ch.setLevel(logging.DEBUG)

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    fh.setFormatter(fmt)
    ch.setFormatter(fmt)

    logger.addHandler(fh)
    logger.addHandler(ch)
    logger.propagate = False  # 已有控制台输出，避免根日志再打印一次。
    return logger


logger = logging.getLogger("harness_automation")


# ============================================================================
# Simulator 工厂函数
# ============================================================================

def create_simulator(
    config: AutomationConfig,
    simulator_model_cfg=None,
) -> Optional[User_simulator]:
    """根据配置创建 User_simulator 实例,无配置则返回 None。

    simulator_model_cfg: AgentModelConfig(model/api_key/base_url),
    由 HarnessAutomation 从 simulator_config JSON 顶层解析后传入;
    未提供则回退到 SIMULATOR_MODEL / SIMULATOR_OPENAI_* 环境变量。
    """

    user_profile = config.user_profile
    user_dir_cfg = config.input_dir.user_dir
    if user_dir_cfg:
        profile_filename = user_dir_cfg.profile_file or "user_profile.json"
        profile_path = Path(user_dir_cfg.path) / profile_filename
        if profile_path.exists():
            profile_data = json.loads(profile_path.read_text(encoding="utf-8"))
            user_profile = json.dumps(profile_data, ensure_ascii=False, indent=2)
        elif user_dir_cfg.profile_file:
            logger.warning("profile_file 不存在: %s,回退到 config.user_profile", profile_path)

    if simulator_model_cfg is None and not config.simulator_config:
        logger.info("simulator_config 未配置,将跳过多轮对话(仅执行单轮)")
        return None

    # 从 AgentModelConfig 取三元组;缺项回退环境变量
    cfg_model    = simulator_model_cfg.model    if simulator_model_cfg else None
    cfg_api_key  = simulator_model_cfg.api_key  if simulator_model_cfg else None
    cfg_base_url = simulator_model_cfg.base_url if simulator_model_cfg else None

    model    = cfg_model    or os.environ.get("SIMULATOR_MODEL", "gpt-4o")
    api_key  = cfg_api_key  or os.environ.get("SIMULATOR_OPENAI_API_KEY")
    base_url = cfg_base_url or os.environ.get("SIMULATOR_OPENAI_BASE_URL")
    proxy    = os.environ.get("SIMULATOR_PROXY")

    # 参与"文件隔离"的评审文件(oracle/rubrics/scoring)绝不能出现在注入 simulator 的目录树里,
    # 否则 simulator 会把 oracle.json 等路径透给 agent → 答案泄露(bug: file-leak)。
    # 收集所有 query 中 isolate_eval_files=True 的 evaluate.file_vault 绝对路径,从目录树剔除。
    isolated_paths = set(config.isolated_eval_paths())

    user_directory = ""
    if user_dir_cfg:
        root = Path(user_dir_cfg.path)
        if root.exists():
            lines = []
            for p in sorted(root.rglob("*")):
                if str(p.resolve()) in isolated_paths:
                    continue  # 隔离文件不入目录树
                depth = len(p.relative_to(root).parts) - 1
                indent = "    " * depth
                lines.append(f"{indent}{'└── ' if p.is_file() else ''}{p.name}{'/' if p.is_dir() else ''}")
            user_directory = "\n".join(lines)

    return User_simulator(
        origin_query="",
        user_profile=user_profile,
        user_directory=user_directory,
        model=model,
        api_key=api_key,
        base_url=base_url,
        proxy=proxy,
    )


# ============================================================================
# 主执行器
# ============================================================================

class HarnessAutomation:
    """统一自动化任务执行主类,根据 harness_type 选择实现"""

    def __init__(self, config: AutomationConfig):
        self.config = config
        self.harness_type = config.harness_type
        # 从 simulator_config JSON 一次加载全部:{"user_simulator": AgentModelConfig, "<agent>": ...}
        all_cfgs = load_agent_model_configs(config.simulator_config)
        # user_simulator 段单独取出给 create_simulator 用;剩下的按 agent_name 传给 harness
        self.simulator_model_cfg = all_cfgs.pop("user_simulator", None)
        self.agent_overrides = all_cfgs

        if self.harness_type == "openclaw-tui":
            from src.openclaw_local_client import OpenclawLocalWorkspaceManager
            self.workspace_manager = OpenclawLocalWorkspaceManager()
        elif self.harness_type == "hermes":
            from src.hermes_client import HermesWorkspaceManager
            self.workspace_manager = HermesWorkspaceManager("~/.hermes")
        elif self.harness_type == "opencode":
            from src.opencode_client import OpenCodeWorkspaceManager
            self.workspace_manager = OpenCodeWorkspaceManager("~/.config/opencode/workspace")
        elif self.harness_type == "claude-code":
            from src.claudecode_client import ClaudecodeWorkspaceManager
            self.workspace_manager = ClaudecodeWorkspaceManager("~/.claude/workspace")
        elif self.harness_type == "openjiuwen":
            from src.openjiuwen_client import OpenjiuwenWorkspaceManager
            self.workspace_manager = OpenjiuwenWorkspaceManager("~/.openjiuwen/workspace")
        elif self.harness_type == "codex":
            from src.codex_client import CodexWorkspaceManager
            self.workspace_manager = CodexWorkspaceManager("~/.codex/workspace")
        elif self.harness_type == "pi":
            from src.pi_client import PiWorkspaceManager
            self.workspace_manager = PiWorkspaceManager("~/.pi/workspace")
        elif self.harness_type == "grok":
            from src.grok_client import GrokWorkspaceManager
            self.workspace_manager = GrokWorkspaceManager("~/.grok/workspace")
        elif self.harness_type == "codebuddy":
            from src.codebuddy_client import CodebuddyWorkspaceManager
            self.workspace_manager = CodebuddyWorkspaceManager("~/.codebuddy/workspace")
        elif self.harness_type == "dsh":
            from src.dsh_client import DshWorkspaceManager
            self.workspace_manager = DshWorkspaceManager("~/.dsh/workspace")
        elif self.harness_type == "jiuwenswarm-dev":
            from src.jiuwenswarm_client import JiuwenSwarmWorkspaceManager
            self.workspace_manager = JiuwenSwarmWorkspaceManager("~/.jiuwenswarm/service_default/agent_default/agent/jiuwenclaw_workspace")
        elif self.harness_type == "jiuwenswarm-xiaoyi":
            from src.jiuwenswarm_client import JiuwenSwarmWorkspaceManager
            self.workspace_manager = JiuwenSwarmWorkspaceManager("~/.jiuwenswarm/agent/workspace")
        elif self.harness_type == "taichu":
            from src.taichu_client import TaichuWorkspaceManager
            self.workspace_manager = TaichuWorkspaceManager(platform=self.config.system.platform)
        else:
            from src.openclaw_client import OpenclawWorkspaceManager
            self.workspace_manager = OpenclawWorkspaceManager("~/.openclaw/workspace")

    async def run(self) -> Dict[str, Any]:
        """运行自动化流程"""
        logger.info("=" * 60)
        logger.info("自动化任务系统 (harness_type=%s)", self.harness_type)
        logger.info("=" * 60)

        try:
            if self.harness_type == "openclaw-tui":
                return await self._run_openclaw_local()
            elif self.harness_type == "hermes":
                return await self._run_hermes()
            elif self.harness_type == "opencode":
                return await self._run_opencode()
            elif self.harness_type == "claude-code":
                return await self._run_claudecode()
            elif self.harness_type == "openjiuwen":
                return await self._run_openjiuwen()
            elif self.harness_type == "codex":
                return await self._run_codex()
            elif self.harness_type == "pi":
                return await self._run_pi()
            elif self.harness_type == "grok":
                return await self._run_grok()
            elif self.harness_type == "codebuddy":
                return await self._run_codebuddy()
            elif self.harness_type == "dsh":
                return await self._run_dsh()
            elif self.harness_type in (
                "jiuwenswarm-dev",
                "jiuwenswarm-xiaoyi",
            ):
                return await self._run_jiuwenswarm()
            elif self.harness_type == "taichu":
                return await self._run_taichu()
            else:
                return await self._run_openclaw()
        finally:
            if hasattr(self.config, "all_isolated_eval_vault"):
                restore_file_vault(self.config.all_isolated_eval_vault())

    async def _run_openclaw(self) -> Dict[str, Any]:
        from src.openclaw_client import (
            build_openclaw_client,
            OpenclawAgentManager,
            make_openclaw_execute_with_retry,
            openclaw_check_readyz,
        )
        from src.executor import execute_queries

        reconnect_config = {
            "gateway_ws_url": self.config.gateway_ws_url,
            "api_key": self.config.api_key,
            "gateway_timeout": self.config.gateway_timeout,
        }
        logger.debug("reconnect_config: %s", reconnect_config)

        async with await build_openclaw_client(**reconnect_config) as client:
            self.client = client
            await self._setup_workspaces()

            agent_manager = OpenclawAgentManager(client, self.workspace_manager, agent_overrides=self.agent_overrides)
            for agent_config in self.config.agents:
                await agent_manager.setup_agent(agent_config)

            simulator_factory = lambda: create_simulator(self.config, self.simulator_model_cfg)
            agent_system_prompts = {
                a.name: a.system_prompt for a in self.config.agents if a.system_prompt
            }
            results = await execute_queries(
                queries=self.config.queries,
                client=client,
                get_agent_fn=lambda name, session: client.get_agent(name, session),
                execute_with_retry_fn=make_openclaw_execute_with_retry(client),
                simulator_factory=simulator_factory,
                max_turn=self.config.user_max_turn,
                agent_system_prompts=agent_system_prompts,
                run_id=_RUN_ID,
                pre_query_hook=lambda: openclaw_check_readyz(client),
            )
            return results

    async def _run_hermes(self) -> Dict[str, Any]:
        from src.hermes_client import (
            build_hermes_client,
            HermesAgentManager,
            make_hermes_execute_with_retry,
            make_hermes_get_agent,
        )
        from src.executor import execute_queries

        async with await build_hermes_client() as client:
            self.client = client
            await self._setup_workspaces()

            agent_manager = HermesAgentManager(client, self.workspace_manager, agent_overrides=self.agent_overrides)
            for agent_config in self.config.agents:
                await agent_manager.setup_agent(agent_config)

            simulator_factory = lambda: create_simulator(self.config, self.simulator_model_cfg)
            agent_system_prompts = {
                a.name: a.system_prompt for a in self.config.agents if a.system_prompt
            }
            results = await execute_queries(
                queries=self.config.queries,
                client=client,
                get_agent_fn=make_hermes_get_agent(client, workspace_manager=self.workspace_manager, agent_overrides=self.agent_overrides),
                execute_with_retry_fn=make_hermes_execute_with_retry(client),
                simulator_factory=simulator_factory,
                agent_system_prompts=agent_system_prompts,
                max_turn=self.config.user_max_turn,
                run_id=_RUN_ID,
            )
            return results

    async def _run_opencode(self) -> Dict[str, Any]:
        from src.opencode_client import (
            build_opencode_client,
            OpenCodeAgentManager,
            make_opencode_execute_with_retry,
            make_opencode_get_agent,
        )
        from src.executor import execute_queries

        async with await build_opencode_client(
            platform=self.config.system.platform
        ) as client:
            self.client = client

            await self._setup_workspaces()

            agent_manager = OpenCodeAgentManager(client, self.workspace_manager, agent_overrides=self.agent_overrides)
            for agent_config in self.config.agents:
                await agent_manager.setup_agent(agent_config)

            simulator_factory = lambda: create_simulator(self.config, self.simulator_model_cfg)
            agent_system_prompts = {
                a.name: a.system_prompt for a in self.config.agents if a.system_prompt
            }
            results = await execute_queries(
                queries=self.config.queries,
                client=client,
                get_agent_fn=make_opencode_get_agent(client, workspace_manager=self.workspace_manager, agent_overrides=self.agent_overrides),
                execute_with_retry_fn=make_opencode_execute_with_retry(client),
                simulator_factory=simulator_factory,
                agent_system_prompts=agent_system_prompts,
                max_turn=self.config.user_max_turn,
                run_id=_RUN_ID
            )
            return results

    async def _run_claudecode(self) -> Dict[str, Any]:
        from src.claudecode_client import (
            build_claudecode_client,
            ClaudecodeAgentManager,
            make_claudecode_execute_with_retry,
            make_claudecode_get_agent,
        )
        from src.executor import execute_queries

        async with await build_claudecode_client(
            platform=self.config.system.platform
        ) as client:
            self.client = client
            await self._setup_workspaces()

            agent_manager = ClaudecodeAgentManager(client, self.workspace_manager, agent_overrides=self.agent_overrides)
            for agent_config in self.config.agents:
                await agent_manager.setup_agent(agent_config)

            simulator_factory = lambda: create_simulator(self.config, self.simulator_model_cfg)
            agent_system_prompts = {
                a.name: a.system_prompt for a in self.config.agents if a.system_prompt
            }
            results = await execute_queries(
                queries=self.config.queries,
                client=client,
                get_agent_fn=make_claudecode_get_agent(client, workspace_manager=self.workspace_manager),
                execute_with_retry_fn=make_claudecode_execute_with_retry(client),
                simulator_factory=simulator_factory,
                agent_system_prompts=agent_system_prompts,
                max_turn=self.config.user_max_turn,
                run_id=_RUN_ID,
            )
            return results
    
    async def _run_openjiuwen(self) -> Dict[str, Any]:
        from src.openjiuwen_client import (
            OpenjiuwenAgentManager,
            build_openjiuwen_client,
            make_openjiuwen_execute_with_retry
        )
        from src.executor import execute_queries

        async with await build_openjiuwen_client() as client:
            self.client = client
            await self._setup_workspaces()
            agent_manager = OpenjiuwenAgentManager(client, self.workspace_manager, agent_overrides=self.agent_overrides)
            for agent_config in self.config.agents:
                await agent_manager.setup_agent(agent_config)
            
            simulator_factory = lambda: create_simulator(self.config, self.simulator_model_cfg)
            agent_system_prompts = {
                a.name: a.system_prompt for a in self.config.agents if a.system_prompt
            }
            results = await execute_queries(
                queries=self.config.queries,
                client=client,
                get_agent_fn=lambda name, session: client.get_agent(name, session),
                execute_with_retry_fn=make_openjiuwen_execute_with_retry(client),
                simulator_factory=simulator_factory,
                agent_system_prompts=agent_system_prompts,
                max_turn=self.config.user_max_turn,
                run_id=_RUN_ID,
            )
            return results

    async def _run_codex(self) -> Dict[str, Any]:
        from src.codex_client import (
            CodexAgentManager,
            build_codex_client,
            make_codex_execute_with_retry,
            make_codex_get_agent,
        )
        from src.executor import execute_queries

        # 标准 ~/.codex/config.toml 由部署流程预先准备；此处只启动并复用 SDK。
        async with await build_codex_client() as client:
            self.client = client
            await self._setup_workspaces()

            agent_manager = CodexAgentManager(
                client,
                self.workspace_manager,
                agent_overrides=self.agent_overrides,
            )
            for agent_config in self.config.agents:
                await agent_manager.setup_agent(agent_config)

            simulator_factory = lambda: create_simulator(
                self.config, self.simulator_model_cfg
            )
            agent_system_prompts = {
                a.name: a.system_prompt
                for a in self.config.agents
                if a.system_prompt
            }
            results = await execute_queries(
                queries=self.config.queries,
                client=client,
                get_agent_fn=make_codex_get_agent(client),
                execute_with_retry_fn=make_codex_execute_with_retry(client),
                simulator_factory=simulator_factory,
                agent_system_prompts=agent_system_prompts,
                max_turn=self.config.user_max_turn,
                run_id=_RUN_ID,
            )
            return results
    
    async def _run_pi(self) -> Dict[str, Any]:
        from src.pi_client import (
            PiAgentManager,
            build_pi_client,
            make_pi_execute_with_retry,
            make_pi_get_agent,
        )
        from src.executor import execute_queries

        # Pi CLI、models.json/settings.json 由部署流程预先准备。
        async with await build_pi_client(
            platform=self.config.system.platform
        ) as client:
            self.client = client
            await self._setup_workspaces()

            agent_manager = PiAgentManager(
                client,
                self.workspace_manager,
                agent_overrides=self.agent_overrides,
            )
            for agent_config in self.config.agents:
                await agent_manager.setup_agent(agent_config)

            simulator_factory = lambda: create_simulator(
                self.config, self.simulator_model_cfg
            )
            agent_system_prompts = {
                a.name: a.system_prompt
                for a in self.config.agents
                if a.system_prompt
            }
            return await execute_queries(
                queries=self.config.queries,
                client=client,
                get_agent_fn=make_pi_get_agent(client),
                execute_with_retry_fn=make_pi_execute_with_retry(client),
                simulator_factory=simulator_factory,
                agent_system_prompts=agent_system_prompts,
                max_turn=self.config.user_max_turn,
                run_id=_RUN_ID,
            )

    async def _run_grok(self) -> Dict[str, Any]:
        from src.grok_client import (
            GrokAgentManager,
            build_grok_client,
            execute_grok
        )
        from src.executor import execute_queries

        # 标准 $GROK_HOME/config.toml 由部署流程准备；harness 只调用 CLI。
        async with await build_grok_client(
            platform=self.config.system.platform
        ) as client:
            self.client = client
            await self._setup_workspaces()

            agent_manager = GrokAgentManager(
                client,
                self.workspace_manager,
                agent_overrides=self.agent_overrides,
            )
            for agent_config in self.config.agents:
                await agent_manager.setup_agent(agent_config)

            simulator_factory = lambda: create_simulator(
                self.config, self.simulator_model_cfg
            )
            agent_system_prompts = {
                a.name: a.system_prompt
                for a in self.config.agents
                if a.system_prompt
            }
            return await execute_queries(
                queries=self.config.queries,
                client=client,
                get_agent_fn=client.get_agent,
                execute_with_retry_fn=execute_grok,
                simulator_factory=simulator_factory,
                agent_system_prompts=agent_system_prompts,
                max_turn=self.config.user_max_turn,
                run_id=_RUN_ID,
            )

    async def _run_codebuddy(self) -> Dict[str, Any]:
        from src.codebuddy_client import (
            CodebuddyAgentManager,
            build_codebuddy_client,
            make_codebuddy_execute_with_retry,
            make_codebuddy_get_agent,
        )
        from src.executor import execute_queries

        async with await build_codebuddy_client() as client:
            self.client = client
            await self._setup_workspaces()

            agent_manager = CodebuddyAgentManager(
                client,
                self.workspace_manager,
                agent_overrides=self.agent_overrides,
            )
            for agent_config in self.config.agents:
                await agent_manager.setup_agent(agent_config)

            simulator_factory = lambda: create_simulator(
                self.config, self.simulator_model_cfg
            )
            agent_system_prompts = {
                a.name: a.system_prompt
                for a in self.config.agents
                if a.system_prompt
            }
            return await execute_queries(
                queries=self.config.queries,
                client=client,
                get_agent_fn=make_codebuddy_get_agent(client),
                execute_with_retry_fn=make_codebuddy_execute_with_retry(client),
                simulator_factory=simulator_factory,
                agent_system_prompts=agent_system_prompts,
                max_turn=self.config.user_max_turn,
                run_id=_RUN_ID,
            )

    async def _run_dsh(self) -> Dict[str, Any]:
        from src.dsh_client import (
            build_dsh_client,
            DshAgentManager,
            execute_dsh,
            build_serper_env
        )
        from src.executor import execute_queries
        # DSH subprocess 会按名称启发式擦除含 KEY/PASSWORD/SECRET/TOKEN 的环境变量,
        # 把serper变量从沙箱 env 里取出来、写进技能源码读取的 .env 文件即可绕开擦除。
        build_serper_env()

        async with await build_dsh_client() as client:
            self.client = client
            await self._setup_workspaces()

            agent_manager = DshAgentManager(
                client,
                self.workspace_manager,
                agent_overrides=self.agent_overrides,
            )
            for agent_config in self.config.agents:
                await agent_manager.setup_agent(agent_config)

            simulator_factory = lambda: create_simulator(self.config, self.simulator_model_cfg)
            agent_system_prompts = {
                a.name: a.system_prompt for a in self.config.agents if a.system_prompt
            }
            results = await execute_queries(
                queries=self.config.queries,
                client=client,
                get_agent_fn=client.get_agent,
                execute_with_retry_fn=execute_dsh,
                simulator_factory=simulator_factory,
                agent_system_prompts=agent_system_prompts,
                max_turn=self.config.user_max_turn,
                run_id=_RUN_ID,
            )
            return results

    async def _run_openclaw_local(self) -> Dict[str, Any]:
        from src.openclaw_local_client import build_openclaw_local_client, execute_openclaw_local
        from src.executor import execute_queries

        async with await build_openclaw_local_client(
            self.workspace_manager, platform=self.config.system.platform
        ) as client:
            self.client = client
            for agent_config in self.config.agents:
                client.setup_agent(agent_config, self.agent_overrides.get(agent_config.name))
            await self._setup_workspaces()
            client.evaluator_names = {
                q.evaluate.agent_name for q in self.config.queries if q.evaluate is not None
            }
            return await execute_queries(
                queries=self.config.queries,
                client=client,
                get_agent_fn=client.get_agent,
                execute_with_retry_fn=execute_openclaw_local,
                simulator_factory=lambda: create_simulator(self.config, self.simulator_model_cfg),
                agent_system_prompts={
                    a.name: a.system_prompt for a in self.config.agents if a.system_prompt
                },
                max_turn=self.config.user_max_turn,
                run_id=_RUN_ID,
            )

    async def _run_jiuwenswarm(self) -> Dict[str, Any]:
        from src.jiuwenswarm_client import (
            build_serper_env,
            build_jiuwenswarm_client,
            JiuwenSwarmAgentManager,
            make_jiuwenswarm_execute_with_retry,
        )
        from src.executor import execute_queries

        async with await build_jiuwenswarm_client(
            harness_type=self.harness_type,
        ) as client:
            self.client = client
            await self._setup_workspaces()
            # 写入当前分支默认 workspace 的 skills/serper/.env。
            build_serper_env(self.workspace_manager)

            agent_manager = JiuwenSwarmAgentManager(
                client,
                self.workspace_manager
            )
            for agent_config in self.config.agents:
                await agent_manager.setup_agent(agent_config)

            simulator_factory = lambda: create_simulator(
                self.config, self.simulator_model_cfg
            )
            agent_system_prompts = {
                a.name: a.system_prompt for a in self.config.agents if a.system_prompt
            }
            return await execute_queries(
                queries=self.config.queries,
                client=client,
                get_agent_fn=client.get_agent,
                execute_with_retry_fn=make_jiuwenswarm_execute_with_retry(client),
                simulator_factory=simulator_factory,
                agent_system_prompts=agent_system_prompts,
                max_turn=self.config.user_max_turn,
                run_id=_RUN_ID,
            )

    async def _run_taichu(self) -> Dict[str, Any]:
        from src.taichu_client import (
            build_taichu_client,
            TaichuAgentManager,
            make_taichu_execute,
        )
        from src.executor import execute_queries

        # 容器、镜像与 .taichu.json 由交付目录决定；provider 在 .taichu.json 预定义。
        async with await build_taichu_client(platform=self.config.system.platform) as client:
            self.client = client
            await self._setup_workspaces()

            agent_manager = TaichuAgentManager(
                client, self.workspace_manager, agent_overrides=self.agent_overrides
            )
            for agent_config in self.config.agents:
                await agent_manager.setup_agent(agent_config)

            simulator_factory = lambda: create_simulator(
                self.config, self.simulator_model_cfg
            )
            agent_system_prompts = {
                a.name: a.system_prompt for a in self.config.agents if a.system_prompt
            }
            return await execute_queries(
                queries=self.config.queries,
                client=client,
                get_agent_fn=client.get_agent,
                # 单轮失败直接抛出；taichu 内部恢复轮由 --max-turns 控制。
                execute_with_retry_fn=make_taichu_execute(client),
                simulator_factory=simulator_factory,
                agent_system_prompts=agent_system_prompts,
                max_turn=self.config.user_max_turn,
                run_id=_RUN_ID,
            )

    async def _setup_workspaces(self) -> None:
        """设置工作空间"""
        logger.info("设置工作空间...")

        # TEAM-455 P0: 在复制任何文件到 workspace 之前,先将已加载入内存的敏感评测文件从源目录隔离删除,
        # 并无条件向 setup_from_map / setup_agent_files 传入 excluded_content。
        excluded = self.config.isolated_eval_paths()
        exclude_sensitive = not (
            hasattr(self.config, "_isolation_disabled_explicitly")
            and self.config._isolation_disabled_explicitly()
        )
        if hasattr(self.config, "all_isolated_eval_vault"):
            isolate_file_vault(self.config.all_isolated_eval_vault())

        user_dir_config = self.config.input_dir.user_dir
        content_root_path: Optional[str] = None

        if user_dir_config:
            # content_root 唯一来源:UserDirConfig.content_root(user_workspace 三档语义)。
            content_root = user_dir_config.content_root

            if not content_root.exists() or not content_root.is_dir():
                assert not user_dir_config.map_file, (
                    "input_dir.user_dir.map_file must be omitted when "
                    "content_root does not exist"
                )
            elif user_dir_config.map_file:
                map_path = self._resolve_map_file(user_dir_config.path, user_dir_config.map_file)
                data_dir = str(content_root)
                self.workspace_manager.setup_from_map(
                    map_path,
                    base_dir=data_dir,
                    agent_name=self._primary_agent_name(),
                    excluded_content=excluded,
                    exclude_sensitive_eval=exclude_sensitive,
                )
            else:
                content_root_path = str(content_root)

        for agent_config in self.config.agents:
            self.workspace_manager.setup_agent_files(
                agent_name=agent_config.name,
                config_files=agent_config.config,
                skill_base_dir=self.config.input_dir.skill_dir,
                agent_skills=agent_config.skills,
                agent_dir=self.config.input_dir.agent_dir,
                content_root=content_root_path,
                excluded_content=excluded,
            )

    @staticmethod
    def _resolve_map_file(base_path: str, map_file: str) -> str:
        p = Path(base_path) / map_file
        if not p.suffix:
            p = p.with_suffix('.json')
        return str(p)

    def _primary_agent_name(self) -> str:
        for query in self.config.queries:
            if query.agent_name != "evaluator":
                return query.agent_name
        return "main"

# ============================================================================
# 主入口函数
# ============================================================================

async def main(
    config_file: Optional[str] = None,
    config_dict: Optional[Dict] = None,
    harness_type: Optional[str] = None,
    traj_stats_result: Optional[str] = None
) -> None:
    """主入口函数"""
    setup_logger(config_file)

    if config_file:
        config = ConfigLoader.load_from_file(config_file)
    elif config_dict:
        config = ConfigLoader.load_from_dict(config_dict)
    else:
        raise ValueError("必须提供 config_file 或 config_dict")

    # CLI 覆盖:显式传入的 harness_type 优先于配置文件
    if harness_type:
        config.harness_type = harness_type

    automation = HarnessAutomation(config)
    # 评估器按当前 Harness 和自己的模型配置探测服务。
    token = api_wait_context.set((automation.harness_type, automation.agent_overrides))
    try:
        # TEAM-455 P0: 运行期脱敏磁盘上的 config_file,结束后还原以便 run_stats 与调试复核不受影响。
        with RuntimeConfigRedactor([config_file] if config_file else [], restore=True):
            results = await automation.run()
    except Exception:
        logger.exception("任务执行过程中出现异常,仍将执行统计兜底")
        raise
    finally:
        api_wait_context.reset(token)
        run_stats(config_file=config_file, traj_stats_result=traj_stats_result, harness_type=config.harness_type)
        logger.info("任务统计已写入: %s", traj_stats_result)

    return results


# ============================================================================
# 命令行入口
# ============================================================================

if __name__ == "__main__":
    import argparse

    _configure_windows_utf8_stdio()

    parser = argparse.ArgumentParser(description="自动化任务执行系统")
    parser.add_argument(
        "--config",
        help="配置文件路径 (JSON/YAML)"
    )
    parser.add_argument(
        "--workspace",
        default="~/.openclaw/workspace",
        help="工作空间基础目录"
    )
    parser.add_argument(
        "--harness",
        default=None,
        help="harness类型(不指定则使用配置文件中的 harness_type,缺省为 openclaw)"
    )
    parser.add_argument(
        "--traj_stats_result",
        default="logs/traj_stats_result.json",
        help="轨迹质量统计路径"
    )

    args = parser.parse_args()

    asyncio.run(main(config_file=args.config, harness_type=args.harness, traj_stats_result=args.traj_stats_result))
