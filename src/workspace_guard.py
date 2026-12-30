"""Workspace 文件边界（Linux Landlock LSM）。

目标：让 harness 进程及其全部子进程只能读写 workspace；系统/运行时目录只读；
其余路径（评测答案、openclaw-task 源码、其他任务数据等）读、写一律拒绝。

为什么不依赖各 harness 自带权限：见 ``hive_debugs/harness_permission.md``。
只有 Codex(写)、Hermes(写)、JiuwenSwarm/OpenCode(配置层) 有部分能力，其余
（Claude Code、CodeBuddy、DSH、Pi、Taichu 等）默认放行全盘。Landlock 是内核
级、不可撤销、随 exec/fork 继承，能覆盖 harness 内部再 spawn 的子进程。

用法（包装器，推荐）::

    from src.workspace_guard import make_shim
    shim = make_shim(real_bin="/usr/local/bin/claude",
                     workspace="/home/ma-user/.claude/workspace/main",
                     harness="claude-code")
    # 把 shim 当作 cli_path / runtime_bin / command[0] 使用

用法（直接包装命令行）::

    from src.workspace_guard import wrap_command
    cmd = wrap_command(cmd, workspace=ws, harness="pi")

按 harness 的策略
-----------------

每个 harness 的放行边界由 ``configs/workspace_guard.json`` 的
``harnesses.<name>`` 段声明（可写根 ``rw``、只读根 ``ro``、额外受保护根
``deny``、是否放行 ``/tmp``）。这样 taichu 的进程拿不到 ``~/.claude``、
Claude Code 的进程也拿不到 ``~/.codex``，跨 harness 的凭据/会话不再互相暴露。

调用方只传 ``harness="<name>"`` 和少量**动态**根（如 taichu 的 evidence 目录、
opencode 的 ``{workspace_parent}``），静态根全部写在配置里。不传 ``harness``
时退回历史行为（所有 harness home + ``/tmp`` 全量放行），仅供旧脚本兼容。

Landlock 的规则是**并集**：一个 ``ro`` 根若落在某个 ``rw`` 根内部，它不会把
子树变回只读。``resolve_policy`` 会剔除这类无效只读根并告警，避免"看起来只读、
实际可写"。

开关（环境变量）：
    HARNESS_WORKSPACE_GUARD=0        关闭（默认开启）
    HARNESS_WORKSPACE_GUARD_STRICT=1 严格：不再默认放行 /tmp
    HARNESS_WORKSPACE_GUARD_REQUIRED=1
                                     内核不支持 Landlock 时拒绝启动 harness
    HARNESS_WORKSPACE_GUARD_RO=...   额外只读根（os.pathsep 分隔）
    HARNESS_WORKSPACE_GUARD_RW=...   额外可写根（os.pathsep 分隔）
    HARNESS_WORKSPACE_GUARD_CONFIG=... 策略配置文件路径（默认 <repo>/configs/workspace_guard.json）

本文件可独立执行（``python -I src/workspace_guard.py -- ...``），只依赖标准库。
「工具权限 bypass、文件权限锁 workspace」
"""

from __future__ import annotations

import copy
import ctypes
import json
import logging
import os
import shlex
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable, Sequence

logger = logging.getLogger("harness_automation")

# ---------------------------------------------------------------------------
# Landlock 常量
# ---------------------------------------------------------------------------

_SYS_CREATE_RULESET = 444
_SYS_ADD_RULE = 445
_SYS_RESTRICT_SELF = 446
_PR_SET_NO_NEW_PRIVS = 38
_LANDLOCK_CREATE_RULESET_VERSION = 1
_LANDLOCK_RULE_PATH_BENEATH = 1

_ACCESS_EXECUTE = 1 << 0
_ACCESS_WRITE_FILE = 1 << 1
_ACCESS_READ_FILE = 1 << 2
_ACCESS_READ_DIR = 1 << 3
_ACCESS_REMOVE_DIR = 1 << 4
_ACCESS_REMOVE_FILE = 1 << 5
_ACCESS_MAKE_CHAR = 1 << 6
_ACCESS_MAKE_DIR = 1 << 7
_ACCESS_MAKE_REG = 1 << 8
_ACCESS_MAKE_SOCK = 1 << 9
_ACCESS_MAKE_FIFO = 1 << 10
_ACCESS_MAKE_BLOCK = 1 << 11
_ACCESS_MAKE_SYM = 1 << 12
_ACCESS_REFER = 1 << 13
_ACCESS_TRUNCATE = 1 << 14


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class _PathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("allowed_access", ctypes.c_uint64),
        ("parent_fd", ctypes.c_int32),
    ]


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def landlock_abi() -> int:
    """返回 Landlock ABI 版本；<1 表示内核不支持。"""
    try:
        libc = _libc()
        abi = libc.syscall(
            _SYS_CREATE_RULESET,
            None,
            ctypes.c_size_t(0),
            ctypes.c_uint32(_LANDLOCK_CREATE_RULESET_VERSION),
        )
        return int(abi)
    except Exception:
        return -1


def landlock_error() -> str:
    """诊断信息：ABI 查询失败时的 errno 与内核版本。"""
    try:
        libc = _libc()
        ctypes.set_errno(0)
        abi = libc.syscall(
            _SYS_CREATE_RULESET,
            None,
            ctypes.c_size_t(0),
            ctypes.c_uint32(_LANDLOCK_CREATE_RULESET_VERSION),
        )
        errno = ctypes.get_errno()
        uname = os.uname()
        return (
            f"abi={abi} errno={errno} kernel={uname.release} "
            f"arch={uname.machine} python={sys.version.split()[0]}"
        )
    except Exception as exc:  # noqa: BLE001
        return f"probe failed: {type(exc).__name__}: {exc}"


def _access_bits(abi: int) -> int:
    bits = (
        _ACCESS_EXECUTE
        | _ACCESS_WRITE_FILE
        | _ACCESS_READ_FILE
        | _ACCESS_READ_DIR
        | _ACCESS_REMOVE_DIR
        | _ACCESS_REMOVE_FILE
        | _ACCESS_MAKE_CHAR
        | _ACCESS_MAKE_DIR
        | _ACCESS_MAKE_REG
        | _ACCESS_MAKE_SOCK
        | _ACCESS_MAKE_FIFO
        | _ACCESS_MAKE_BLOCK
        | _ACCESS_MAKE_SYM
    )
    if abi >= 2:
        bits |= _ACCESS_REFER
    if abi >= 3:
        bits |= _ACCESS_TRUNCATE
    return bits


def _allow(libc, ruleset_fd: int, path: str, access: int) -> None:
    try:
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
    except OSError:
        return  # 路径不存在：跳过
    try:
        # 文件（含设备节点）只能授予文件类权限；带 MAKE_*/REMOVE_* 会被内核拒绝。
        try:
            st = os.stat(path)
            is_dir = stat.S_ISDIR(st.st_mode)
        except OSError:
            is_dir = False
        file_bits = _ACCESS_READ_FILE | _ACCESS_WRITE_FILE | _ACCESS_EXECUTE | _ACCESS_TRUNCATE
        effective = access if is_dir else (access & file_bits)
        attr = _PathBeneathAttr(allowed_access=effective, parent_fd=fd)
        rc = libc.syscall(
            _SYS_ADD_RULE,
            ctypes.c_int(ruleset_fd),
            ctypes.c_int(_LANDLOCK_RULE_PATH_BENEATH),
            ctypes.byref(attr),
            ctypes.c_uint32(0),
        )
        if rc != 0:
            errno = ctypes.get_errno()
            logger.debug("landlock add_rule 失败: %s errno=%s", path, errno)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# 默认策略
# ---------------------------------------------------------------------------

_SYSTEM_RO = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib32",
    "/lib64",
    "/etc",
    "/opt",
    "/proc",
    "/sys",
    "/run",
)
# /dev 只放行常用设备；/dev/mem、/dev/kmem、/dev/port 等一律不放（避免物理内存读取）。
_DEV_RW = (
    "/dev/null",
    "/dev/zero",
    "/dev/full",
    "/dev/random",
    "/dev/urandom",
    "/dev/tty",
    "/dev/ptmx",
    "/dev/pts",
    "/dev/shm",
)

# harness 状态/配置目录：历史全量放行列表（baseline）。
# 仅在调用方没有声明 harness 时使用（兼容旧脚本）；新代码一律用下面
# 「按 harness 的策略」，避免 taichu 进程能读 ~/.claude 这类跨 harness 泄露。
_HARNESS_HOME_DIRS = (
    ".claude",
    ".codebuddy",
    ".codex",
    ".dsh",
    ".pi",
    ".config/opencode",
    ".local/share/opencode",
    ".cache",
    ".npm",
)

# ---------------------------------------------------------------------------
# 按 harness 的策略（configs/workspace_guard.json 的内置兜底）
# ---------------------------------------------------------------------------
#
# 占位符：
#   {home}              执行用户的 HOME
#   {workspace}         本次边界根（rw 第一条）
#   {workspace_parent}  workspace 的父目录
# 路径不存在时 ``_allow`` 会跳过，因此这里可以放心写"可能不存在"的根。
# 所有 harness 共用的底座位：缓存 / 包管理目录。它们不含会话或凭据，
# 但 node、npx、playwright 浏览器等会往里写；不放行会让技能随机失败。
_DEFAULT_BASE_POLICY: dict[str, list[str]] = {
    "rw": ["{home}/.cache", "{home}/.npm"],
    "ro": [],
    "deny": [],
}

# 已接入但边界根需要调用方动态给出的 harness 用 generic 兜底。
_DEFAULT_HARNESS_POLICIES: dict[str, dict[str, Any]] = {
    "_base": _DEFAULT_BASE_POLICY,
    "claude-code": {
        "rw": ["{home}/.claude", "{home}/.claude.json"],
        "ro": [],
    },
    "codex": {
        # Codex 是共享 app-server：~/.codex 下同时有全部 agent workspace 与配置，
        # 只能整棵树放行；per-thread 写限制仍由 Codex 自己的 sandbox 负责。
        "rw": ["{home}/.codex"],
        "ro": [],
    },
    "codebuddy": {
        "rw": ["{home}/.codebuddy"],
        "ro": [],
    },
    "dsh": {
        "rw": ["{home}/.dsh"],
        "ro": [],
    },
    "pi": {
        "rw": ["{home}/.pi/agent"],
        "ro": ["{home}/.pi/workspace"],
    },
    "opencode": {
        # 客户端把 HOME 重定向到 workspace 父级，配置/session/缓存都在其下；
        # 这条子树只属于 opencode 自己（和其他 harness 的 home 互不可见）。
        "rw": ["{workspace_parent}"],
        "ro": [],
    },
    "taichu": {
        # 所有 agent 共用 user-data-root：history/interaction 必须可写，
        # 兄弟 persona 的实例目录由调用方作为只读根单独放行。
        "rw": [
            "{home}/taichu/user/history",
            "{home}/taichu/user/interaction",
        ],
        "ro": ["{home}/taichu/configs", "{home}/taichu/user/agent_instances"],
    },
    "generic": {"rw": ["{workspace_parent}"], "ro": []},
}

_POLICY_ENV = "HARNESS_WORKSPACE_GUARD_CONFIG"
_POLICY_FILE = "configs/workspace_guard.json"


def policy_path() -> Path:
    raw = os.environ.get(_POLICY_ENV)
    if raw:
        return Path(raw).expanduser()
    return repo_root() / _POLICY_FILE


def _default_harness_policies() -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = copy.deepcopy(_DEFAULT_HARNESS_POLICIES)
    base = merged.pop("_base", _DEFAULT_BASE_POLICY)
    for name, cfg in merged.items():
        cfg.setdefault("rw", [])
        cfg.setdefault("ro", [])
        cfg.setdefault("deny", [])
        cfg["rw"] = [*base.get("rw", []), *cfg["rw"]]
        cfg["ro"] = [*base.get("ro", []), *cfg["ro"]]
        cfg["deny"] = [*base.get("deny", []), *cfg["deny"]]
    return merged


def load_policies() -> dict[str, dict[str, Any]]:
    """读取 per-harness 策略；文件缺失/损坏时退回内置兜底（并告警）。

    文件里的每条 harness 策略都会与 ``_base``（所有 harness 共用的缓存/包
    目录）合并；``rw``/``ro``/``deny`` 是**覆盖**该 harness 的静态根，
    外层的环境变量与调用方动态根仍会追加。
    """
    merged = _default_harness_policies()
    path = policy_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return merged
    except (OSError, ValueError) as exc:
        logger.warning("workspace_guard: 策略文件 %s 读取失败，使用内置策略: %s", path, exc)
        return merged
    table = raw.get("harnesses") if isinstance(raw, dict) else None
    if not isinstance(table, dict):
        logger.warning("workspace_guard: 策略文件 %s 缺少 harnesses 段，使用内置策略", path)
        return merged
    base = _DEFAULT_BASE_POLICY
    for name, item in table.items():
        if name.startswith("$"):
            continue  # JSON 注释字段（$comment 等）
        if not isinstance(item, dict):
            logger.warning("workspace_guard: 策略 %s 格式非法（应为对象），已忽略", name)
            continue
        policy: dict[str, Any] = {}
        for key in ("rw", "ro", "deny"):
            if key not in item:
                continue
            value = item[key]
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                logger.warning("workspace_guard: 策略 %s.%s 必须是字符串列表，已忽略", name, key)
                continue
            root_base = base.get(key, []) if key in ("rw", "ro") else []
            policy[key] = [*root_base, *value]
        if isinstance(item.get("allow_tmp"), bool):
            policy["allow_tmp"] = item["allow_tmp"]
        # 未写的键沿用内置策略里同名 harness 的值。
        current = merged.get(name, {"rw": [*base.get("rw", [])], "ro": [], "deny": []})
        current.update(policy)
        merged[name] = current
    return merged


def _format_roots(roots: Iterable[str], ws: str) -> list[str]:
    ws_path = Path(ws)
    mapping = {
        "{workspace}": ws,
        "{workspace_parent}": str(ws_path.parent),
        "{home}": str(Path(os.environ.get("HOME") or "~").expanduser()),
    }
    out: list[str] = []
    for raw in roots:
        if not isinstance(raw, str) or not raw:
            continue
        value = raw
        for token, replacement in mapping.items():
            value = value.replace(token, replacement)
        out.append(value)
    return _expand(out)


def _combined(cfg: dict[str, Any], base: dict[str, Any], key: str) -> list[str]:
    """base 段（所有 harness 共用）在前，harness 自己的根在后。"""
    return [*base.get(key, []), *cfg.get(key, [])]


def _prune_shadowed_ro(rw: Sequence[str], ro: Sequence[str]) -> list[str]:
    """剔除被可写根**包含**的只读根（Landlock 取并集，只读会失效）。

    只处理「ro 在 rw 内部」这一种情况：此时 rw 已经给了读写，保留 ro 只会
    让人误以为该子树只读。反过来「ro 是 rw 的祖先」要保留——子树之外的兄弟
    目录仍需要那份只读放行，而 rw 覆盖的那棵子树本来就该可写。
    """
    kept: list[str] = []
    for path in ro:
        parent_rw = next((w for w in rw if _is_inside(path, w)), None)
        if parent_rw is not None:
            logger.warning(
                "workspace_guard: 只读根 %s 落在可写根 %s 内，"
                "Landlock 并集语义下只读不生效，已剔除",
                path,
                parent_rw,
            )
            continue
        kept.append(path)
    return kept


def _normalized(path: str | os.PathLike) -> Path:
    """词法规整（不 resolve），路径可能还不存在。"""
    return Path(os.path.normpath(str(path)))


def _is_inside(path: str | os.PathLike, parent: str | os.PathLike) -> bool:
    """path 等于 parent 或位于 parent 之下（词法比较）。"""
    p, base = _normalized(path), _normalized(parent)
    return p == base or base in p.parents


def resolve_policy(
    harness: str | None,
    workspace: str | os.PathLike,
    *,
    ro_roots: Sequence[str] = (),
    rw_roots: Sequence[str] = (),
    target: str | os.PathLike | None = None,
) -> dict[str, Any]:
    """合成一条边界策略：per-harness 静态根 + 调用方动态根 + 环境变量覆盖。"""
    ws = str(Path(workspace).expanduser().resolve())
    if not harness:
        # 兼容路径：没有任何 per-harness 声明时退回历史全量放行。
        rw = [
            *default_rw_roots(),
            *_env_roots("HARNESS_WORKSPACE_GUARD_RW"),
            *_expand(rw_roots),
        ]
        ro = [
            *default_ro_roots(),
            *_env_roots("HARNESS_WORKSPACE_GUARD_RO"),
            *_expand(ro_roots),
        ]
        deny: list[str] = []
        policy: dict[str, Any] = {
            "name": None,
            "rw": rw,
            "ro": ro,
            "deny": deny,
            "allow_tmp": not _strict_policy(),
        }
    else:
        policies = load_policies()
        cfg = policies.get(harness)
        if cfg is None:
            logger.error(
                "workspace_guard: 未找到 harness=%s 的策略，退回 generic"
                "（只放行 workspace 与 %s）：请在 %s 的 harnesses 段补一条",
                harness,
                "{workspace_parent}",
                policy_path(),
            )
            cfg = policies.get("generic", {"rw": ["{workspace_parent}"], "ro": [], "deny": []})
        base = policies.get("_base", _DEFAULT_BASE_POLICY)
        allow_tmp = cfg.get("allow_tmp")
        if allow_tmp is None:
            allow_tmp = not _strict_policy()
        rw = [
            *_format_roots(_combined(cfg, base, "rw"), ws),
            *_env_roots("HARNESS_WORKSPACE_GUARD_RW"),
            *_expand(rw_roots),
        ]
        ro = [
            *default_ro_roots(),
            *_format_roots(_combined(cfg, base, "ro"), ws),
            *_env_roots("HARNESS_WORKSPACE_GUARD_RO"),
            *_expand(ro_roots),
        ]
        if allow_tmp:
            rw.append("/tmp")
        policy = {
            "name": harness,
            "rw": rw,
            "ro": ro,
            "deny": _format_roots(_combined(cfg, base, "deny"), ws),
            "allow_tmp": allow_tmp,
        }

    rw = list(dict.fromkeys(p for p in policy["rw"] if p != ws))
    ro = list(dict.fromkeys(p for p in policy["ro"] if p != ws))
    deny = list(dict.fromkeys(p for p in policy["deny"] if p))
    ro = _prune_shadowed_ro(rw, ro)
    rw = [ws, *_filter_exposed(rw, "可写", target, deny, ws)]
    ro = _filter_exposed(ro, "只读", target, deny, ws)
    policy["rw"] = rw
    policy["ro"] = ro
    policy["deny"] = _expand(deny)
    return policy


def _expand(paths: Iterable[str]) -> list[str]:
    out: list[str] = []
    for raw in paths:
        if not raw:
            continue
        p = Path(raw).expanduser()
        out.append(str(p.resolve()) if p.exists() else str(p))
    return out


def default_ro_roots() -> list[str]:
    roots = list(_SYSTEM_RO)
    for attr in ("prefix", "base_prefix", "exec_prefix"):
        value = getattr(sys, attr, None)
        if value:
            roots.append(value)
    for name in ("node", "npm", "npx", "claude", "codebuddy", "codex", "dsh", "pi", "opencode", "taichu-cli"):
        resolved = shutil.which(name)
        if resolved:
            roots.append(str(Path(resolved).resolve().parent))
            # npm 全局包通常在上两级（<prefix>/bin/<name>）
            roots.append(str(Path(resolved).resolve().parent.parent))
    return _expand(roots)


def default_rw_roots(home: str | None = None) -> list[str]:
    """历史兼容：把所有 harness home 与 /tmp 一起放行（无 per-harness 策略时）。"""
    home_path = Path(home or os.environ.get("HOME") or "~").expanduser()
    roots = [str(home_path / rel) for rel in _HARNESS_HOME_DIRS]
    if not _strict_policy():
        roots.append("/tmp")
    return _expand(roots)


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def enabled() -> bool:
    # Landlock 仅 Linux 提供；Windows/macOS 上不启用（保持原行为）。
    if sys.platform != "linux":
        return False
    return _env_flag("HARNESS_WORKSPACE_GUARD", default=True)


def _strict_policy() -> bool:
    return _env_flag("HARNESS_WORKSPACE_GUARD_STRICT", default=False)


def _required() -> bool:
    return _env_flag("HARNESS_WORKSPACE_GUARD_REQUIRED", default=False)


def _env_roots(name: str) -> list[str]:
    return _expand(p for p in (os.environ.get(name) or "").split(os.pathsep) if p)


# ---------------------------------------------------------------------------
# 受保护路径（答案 / 任务配置 / harness 源码）
# ---------------------------------------------------------------------------

# 本文件位于 <repo>/src/workspace_guard.py；但经 tar 部署后本路径可能不在
# 边界内（脚本自己也被挡住），所以以「调用方显式传入 + 环境变量 + 运行时推断」
# 为准，不单独依赖 __file__。
_ENV_TARGET = "HARNESS_WORKSPACE_GUARD_TARGET"


def repo_root(target: str | os.PathLike | None = None) -> Path:
    """harness 源码根（openclaw-task/）的绝对路径。"""
    if target:
        return Path(target).expanduser().resolve()
    raw = os.environ.get(_ENV_TARGET)
    if raw:
        return Path(raw).expanduser().resolve()
    return Path(__file__).resolve().parents[1]


def protected_roots(
    target: str | os.PathLike | None = None,
    extra: Iterable[str | os.PathLike] = (),
    workspace: str | os.PathLike | None = None,
) -> list[Path]:
    """返回绝不允许出现在放行列表里的路径（含其子树）。

    - harness 源码根（rubrics、task config、llm_proxy 的落点）；
    - harness 源码根的父目录（任务级的 config/、logs/、standard_output/）；
    - 启动 cwd（仅当源码根在其下，避免把 $HOME 或 / 误当受保护区）；
    - ~/workspace（评测材料常见落点，仅在该目录确实存在时）；
    - 调用方显式追加的 deny 根（任务配置 / 答案目录等）。

    ``workspace`` 是本次要放行的边界根，与它重叠的推断根一律丢弃——否则
    workspace 恰好落在 ``~/workspace`` 时就等于"放行自己却被自己挡住"。
    """
    root = repo_root(target)
    roots = [root, root.parent]
    try:
        cwd = Path.cwd().resolve()
        # 只有 cwd 确实是源码根的祖先时才算受保护区，防止 cwd=/ 时全盘封死。
        if cwd != Path("/") and cwd not in root.parents and cwd != root:
            if root in cwd.parents:
                roots.append(cwd)
    except OSError:
        pass
    inferred = Path.home() / "workspace"
    if inferred.exists():
        roots.append(inferred)
    for env in ("OPENCLAW_REPO_DIR", "TASK_CONFIG_DIR", "RUBRICS_DIR", "OPENCLAW_STANDARD_OUTPUT"):
        raw = os.environ.get(env)
        if raw:
            roots.append(Path(raw).expanduser())
    ws = Path(workspace).expanduser().resolve() if workspace else None
    out: list[Path] = []
    for item in roots:
        try:
            resolved = item.resolve()
        except OSError:
            resolved = item
        if ws is not None and (resolved == ws or resolved in ws.parents):
            logger.debug("workspace_guard: 受保护区 %s 与 workspace 重叠，已忽略", resolved)
            continue
        out.append(resolved)
    for item in extra:
        try:
            out.append(Path(item).expanduser().resolve())
        except OSError:
            out.append(Path(item).expanduser())
    return list(dict.fromkeys(out))


def _overlaps(root: str | os.PathLike, protected: Path) -> bool:
    """root 与 protected 有祖先/后代关系（含相等）即视为重叠。"""
    try:
        rp = Path(root).resolve()
    except OSError:
        return False
    return rp == protected or rp in protected.parents or protected in rp.parents


def _is_ancestor_of_protected(root: str | os.PathLike, protected: Path) -> bool:
    """root 是否为受保护路径的祖先（或相等）——这种放行会直接暴露受保护区。"""
    try:
        rp = Path(root).resolve()
    except OSError:
        return False
    return rp == protected or rp in protected.parents


def _filter_exposed(
    roots: Sequence[str],
    kind: str,
    target: str | os.PathLike | None = None,
    extra_deny: Sequence[str] = (),
    workspace: str | os.PathLike | None = None,
) -> list[str]:
    """剔除会暴露受保护区的放行根。

    - 可写根：与受保护区有任何重叠（含位于其内部）一律剔除；
    - 只读根：仅剔除**暴露**受保护区的根（即是受保护区的祖先）；
      位于受保护区内部的小目录（解释器/二进制所在目录）保留并告警，
      否则会直接把运行时打断，导致 harness 无法启动。
    - ``extra_deny``：per-harness 策略额外声明的受保护根（答案目录等）。
    - ``workspace``：本次边界根；与它重叠的推断受保护区已在
      ``protected_roots`` 里剔除，这里只用于传给下游。
    """
    protected = protected_roots(target, extra_deny, workspace)
    kept: list[str] = []
    for path in roots:
        exposed = next((p for p in protected if _is_ancestor_of_protected(path, p)), None)
        if exposed is not None:
            logger.error(
                "workspace_guard: 拒绝放行%s根 %s（会暴露受保护路径 %s）",
                kind,
                path,
                exposed,
            )
            continue
        if kind == "可写":
            unsafe = next((p for p in protected if _overlaps(path, p)), None)
            if unsafe is not None:
                logger.error(
                    "workspace_guard: 拒绝放行可写根 %s（与受保护路径 %s 重叠）",
                    path,
                    unsafe,
                )
                continue
        else:
            inside = next((p for p in protected if _overlaps(path, p)), None)
            if inside is not None:
                logger.warning(
                    "workspace_guard: 只读根 %s 位于受保护区内（%s），"
                    "为保证运行时可用而保留，请确认它不是答案目录",
                    path,
                    inside,
                )
        kept.append(path)
    return kept


# ---------------------------------------------------------------------------
# 应用策略
# ---------------------------------------------------------------------------


def apply(
    workspace: str | os.PathLike,
    *,
    ro_roots: Sequence[str] = (),
    rw_roots: Sequence[str] = (),
    target: str | os.PathLike | None = None,
    harness: str | None = None,
) -> int:
    """对当前进程施加 Landlock 边界；返回 ABI 版本（0 表示未启用）。

    target:  harness 源码根（openclaw-task/），用于排除受保护路径。
    harness: 使用 ``configs/workspace_guard.json`` 里该 harness 的放行策略；
             为 None 时退回历史全量策略（所有 harness home + /tmp）。
    """
    if not enabled():
        return 0
    abi = landlock_abi()
    if abi < 1:
        msg = f"内核不支持 Landlock，workspace 边界未生效: {landlock_error()}"
        if _required():
            raise RuntimeError(msg)
        logger.warning(msg)
        return 0

    ws = str(Path(workspace).expanduser().resolve())
    policy = resolve_policy(harness, ws, ro_roots=ro_roots, rw_roots=rw_roots, target=target)
    rw, ro = policy["rw"], policy["ro"]
    for item in protected_roots(target, policy["deny"], ws):
        if _overlaps(ws, item):
            msg = f"workspace {ws} 与受保护路径 {item} 重叠，无法建立有效边界"
            logger.error("workspace_guard: %s", msg)
            if _required():
                raise RuntimeError(msg)

    libc = _libc()
    bits = _access_bits(abi)
    attr = _RulesetAttr(handled_access_fs=bits)
    ruleset_fd = libc.syscall(
        _SYS_CREATE_RULESET,
        ctypes.byref(attr),
        ctypes.c_size_t(ctypes.sizeof(attr)),
        ctypes.c_uint32(0),
    )
    if ruleset_fd < 0:
        errno = ctypes.get_errno()
        msg = f"landlock_create_ruleset 失败: errno={errno}"
        if _required():
            raise RuntimeError(msg)
        logger.warning(msg)
        return 0

    try:
        read_only = _ACCESS_READ_FILE | _ACCESS_READ_DIR | _ACCESS_EXECUTE
        read_write = bits
        for path in ro:
            _allow(libc, ruleset_fd, path, read_only)
        for path in rw:
            _allow(libc, ruleset_fd, path, read_write)
        for path in _DEV_RW:
            _allow(libc, ruleset_fd, path, read_write)
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            msg = "prctl(PR_SET_NO_NEW_PRIVS) 失败"
            if _required():
                raise RuntimeError(msg)
            logger.warning(msg)
            return 0
        rc = libc.syscall(_SYS_RESTRICT_SELF, ctypes.c_int(ruleset_fd), ctypes.c_uint32(0))
        if rc != 0:
            errno = ctypes.get_errno()
            msg = f"landlock_restrict_self 失败: errno={errno}"
            if _required():
                raise RuntimeError(msg)
            logger.warning(msg)
            return 0
    finally:
        os.close(ruleset_fd)

    logger.info(
        "workspace 边界已启用(landlock v%s harness=%s): rw=%s ro=%s",
        abi,
        policy["name"] or "all",
        rw,
        ro,
    )
    _write_marker(ws, applied=True, abi=abi, rw=rw, ro=ro, harness=policy["name"])
    return abi


_STATUS_FILE = ".workspace_guard_status.json"


def _write_marker(
    workspace: str,
    *,
    applied: bool,
    abi: int = 0,
    rw: Sequence[str] = (),
    ro: Sequence[str] = (),
    error: str = "",
    harness: str | None = None,
) -> None:
    """把边界状态写进 workspace，便于任务结束后核验是否真的生效。"""
    try:
        payload = {
            "applied": applied,
            "landlock_abi": abi,
            "error": error,
            "harness": harness,
            "workspace": workspace,
            "target": str(repo_root()),
            "rw": list(rw),
            "ro": list(ro),
            "pid": os.getpid(),
            "kernel": os.uname().release,
        }
        Path(workspace, _STATUS_FILE).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 包装器 / shim
# ---------------------------------------------------------------------------

_SHIM_DIR: str | None = None


def _shim_dir() -> str:
    global _SHIM_DIR
    if _SHIM_DIR is None:
        _SHIM_DIR = tempfile.mkdtemp(prefix="harness-wsguard-")
    return _SHIM_DIR


def _write_shim(
    path: Path,
    real: str,
    workspace: str,
    ro_roots: Sequence[str],
    rw_roots: Sequence[str],
    target: str | os.PathLike | None = None,
    harness: str | None = None,
) -> None:
    args = [
        sys.executable,
        "-I",
        str(Path(__file__).resolve()),
        "--root",
        workspace,
        "--target",
        str(repo_root(target)),
    ]
    if harness:
        args += ["--harness", harness]
    # 真身及其所在目录必须可读可执行，否则限制后 exec 会失败。
    auto_ro = [str(Path(real).parent), str(Path(real).parent.parent)]
    for item in dict.fromkeys([*auto_ro, *_expand(ro_roots)]):
        args += ["--ro", item]
    for item in dict.fromkeys(_expand(rw_roots)):
        args += ["--rw", item]
    args += ["--", real]

    script = "#!/bin/sh\nexec " + " ".join(shlex.quote(a) for a in args) + ' "$@"\n'
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def make_shim(
    real_bin: str | os.PathLike,
    workspace: str | os.PathLike,
    *,
    ro_roots: Sequence[str] = (),
    rw_roots: Sequence[str] = (),
    name: str | None = None,
    target: str | os.PathLike | None = None,
    harness: str | None = None,
) -> str:
    """生成一个 shim 脚本并返回其路径；shim 会先施加 Landlock 再 exec 真身。

    ``harness`` 决定使用哪一套放行策略（见 ``configs/workspace_guard.json``）。
    """
    real = str(Path(real_bin).expanduser().resolve())
    if not enabled():
        return real
    ws = str(Path(workspace).expanduser().resolve())
    ident = name or Path(real).name
    digest = abs(
        hash((real, ws, tuple(ro_roots), tuple(rw_roots), harness, _strict_policy()))
    )
    shim_path = Path(_shim_dir()) / f"{ident}-{digest:x}"
    _write_shim(shim_path, real, ws, ro_roots, rw_roots, target, harness)
    return str(shim_path)


def make_path_shim(
    exe_name: str,
    real_bin: str | os.PathLike,
    workspace: str | os.PathLike,
    *,
    ro_roots: Sequence[str] = (),
    rw_roots: Sequence[str] = (),
    target: str | os.PathLike | None = None,
    harness: str | None = None,
) -> str:
    """生成一个以 ``exe_name`` 命名的 shim 目录，用于 PATH 拦截。

    返回目录路径；调用方把它 prepend 到 PATH 即可。SDK 按名字 spawn
    harness CLI 时生效，按绝对路径 spawn 时不会命中（此时用 make_shim）。
    """
    real = str(Path(real_bin).expanduser().resolve())
    if not enabled():
        return str(Path(real).parent)
    ws = str(Path(workspace).expanduser().resolve())
    shim_dir = Path(tempfile.mkdtemp(prefix="harness-wsguard-path-"))
    _write_shim(shim_dir / exe_name, real, ws, ro_roots, rw_roots, target, harness)
    return str(shim_dir)


def wrap_command(
    command: Sequence[str],
    workspace: str | os.PathLike,
    *,
    ro_roots: Sequence[str] = (),
    rw_roots: Sequence[str] = (),
    target: str | os.PathLike | None = None,
    harness: str | None = None,
) -> list[str]:
    """把一条命令包成 ``python -I workspace_guard.py --root WS -- cmd...``。"""
    if not command or not enabled():
        return list(command)
    ws = str(Path(workspace).expanduser().resolve())
    argv = list(command)
    # 在施加 Landlock 之前解析可执行文件，避免受限后 PATH 探测失败。
    resolved = shutil.which(argv[0]) if not os.path.isabs(argv[0]) else argv[0]
    if resolved:
        argv[0] = resolved
    args = [
        sys.executable,
        "-I",
        str(Path(__file__).resolve()),
        "--root",
        ws,
        "--target",
        str(repo_root(target)),
    ]
    if harness:
        args += ["--harness", harness]
    for path in dict.fromkeys(_expand(ro_roots)):
        args += ["--ro", path]
    for path in dict.fromkeys(_expand(rw_roots)):
        args += ["--rw", path]
    args += ["--", *argv]
    return args


# ---------------------------------------------------------------------------
# 诊断
# ---------------------------------------------------------------------------


def status() -> dict:
    """返回当前环境能否真正建立边界，用于启动自检与日志。"""
    abi = landlock_abi()
    policies = load_policies()
    info = {
        "enabled": enabled(),
        "landlock_abi": abi,
        "landlock_error": None if abi >= 1 else landlock_error(),
        "target": str(repo_root()),
        "platform": sys.platform,
        "policy_file": str(policy_path()),
        "policies": sorted(policies),
    }
    return info


def log_status() -> dict:
    """把边界可用性打到 ERROR/WARNING，避免静默失效。"""
    info = status()
    if not info["enabled"]:
        logger.warning("workspace 边界已关闭(HARNESS_WORKSPACE_GUARD=0)")
    elif info["landlock_abi"] < 1:
        logger.error(
            "workspace 边界未生效：内核不支持或禁用了 Landlock（%s）。"
            "harness 可读 workspace 外文件。设置 HARNESS_WORKSPACE_GUARD_REQUIRED=1 "
            "可让任务直接失败而不是静默放行。",
            info["landlock_error"],
        )
    else:
        logger.info(
            "workspace 边界可用：landlock v%s, target=%s, 策略=%s",
            info["landlock_abi"],
            info["target"],
            ",".join(info["policies"]) or "(内置)",
        )
    return info


# ---------------------------------------------------------------------------
# 独立执行入口
# ---------------------------------------------------------------------------


def _main(argv: Sequence[str]) -> int:
    import argparse

    logging.basicConfig(level=logging.INFO, format="[workspace_guard] %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(prog="workspace_guard")
    parser.add_argument("--root", required=True, help="可读写 workspace 根")
    parser.add_argument("--target", default=None, help="harness 源码根（受保护）")
    parser.add_argument(
        "--harness",
        default=None,
        help="使用 configs/workspace_guard.json 中该 harness 的放行策略",
    )
    parser.add_argument("--ro", action="append", default=[], help="额外只读根")
    parser.add_argument("--rw", action="append", default=[], help="额外可写根")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    ns = parser.parse_args(argv)

    cmd = list(ns.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        parser.error("缺少要执行的命令")

    apply(ns.root, ro_roots=ns.ro, rw_roots=ns.rw, target=ns.target, harness=ns.harness)
    # 边界生效后 PATH 上的运行时目录已受限；用 execv（不重新查 PATH）避免
    # 受限环境下 PATH 探测失败。
    os.execv(cmd[0], cmd)
    return 127


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
