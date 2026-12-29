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
                     rw_roots=["/home/ma-user/.claude"],
                     ro_roots=["/home/ma-user/.claude/workspace"])
    # 把 shim 当作 cli_path / runtime_bin / command[0] 使用

用法（直接包装命令行）::

    from src.workspace_guard import wrap_command
    cmd = wrap_command(cmd, workspace=ws)

开关（环境变量）：
    HARNESS_WORKSPACE_GUARD=0        关闭（默认开启）
    HARNESS_WORKSPACE_GUARD_STRICT=1 严格：不再默认放行 /tmp
    HARNESS_WORKSPACE_GUARD_REQUIRED=1
                                     内核不支持 Landlock 时拒绝启动 harness
    HARNESS_WORKSPACE_GUARD_RO=...   额外只读根（os.pathsep 分隔）
    HARNESS_WORKSPACE_GUARD_RW=...   额外可写根（os.pathsep 分隔）

本文件可独立执行（``python -I src/workspace_guard.py -- ...``），只依赖标准库。
「工具权限 bypass、文件权限锁 workspace」
"""

from __future__ import annotations

import ctypes
import logging
import os
import shlex
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Iterable, Sequence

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

# harness 状态/配置目录：读写（会话、日志、缓存）；默认不包含父目录 ~，
# 避免把 ~/.ssh、~/.aws 等一并放开。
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
    home_path = Path(home or os.environ.get("HOME") or "~").expanduser()
    roots = [str((home_path / rel)) for rel in _HARNESS_HOME_DIRS]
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

# 本文件位于 <repo>/src/workspace_guard.py
_REPO_ROOT = Path(__file__).resolve().parents[1]


def protected_roots() -> list[Path]:
    """返回绝不允许出现在放行列表里的路径（含其子树）。"""
    roots = [_REPO_ROOT]
    # 任务数据（rubrics/task_config/logs/standard_output）通常与 repo 同级，
    # 例如 <task_root>/openclaw-task 与 <task_root>/config。以 repo 的父目录
    # 兜底，避免 HOME 被 harness 改写时保护列表失效。
    roots.append(_REPO_ROOT.parent)
    roots.append(Path.home() / "workspace")
    for env in ("OPENCLAW_REPO_DIR", "TASK_CONFIG_DIR", "RUBRICS_DIR", "OPENCLAW_STANDARD_OUTPUT"):
        raw = os.environ.get(env)
        if raw:
            roots.append(Path(raw).expanduser())
    out: list[Path] = []
    for item in roots:
        try:
            out.append(item.resolve())
        except OSError:
            out.append(item)
    return list(dict.fromkeys(out))


def _overlaps(root: str | os.PathLike, protected: Path) -> bool:
    """root 与 protected 有祖先/后代关系（含相等）即视为重叠。"""
    try:
        rp = Path(root).resolve()
    except OSError:
        return False
    return rp == protected or rp in protected.parents or protected in rp.parents


def _filter_exposed(roots: Sequence[str], kind: str) -> list[str]:
    protected = protected_roots()
    kept: list[str] = []
    for path in roots:
        hit = next((p for p in protected if _overlaps(path, p)), None)
        if hit is not None:
            logger.error(
                "workspace_guard: 拒绝放行%s根 %s（会暴露受保护路径 %s）",
                kind,
                path,
                hit,
            )
            continue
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
) -> int:
    """对当前进程施加 Landlock 边界；返回 ABI 版本（0 表示未启用）。"""
    if not enabled():
        return 0
    abi = landlock_abi()
    if abi < 1:
        msg = "内核不支持 Landlock，workspace 边界未生效"
        if _required():
            raise RuntimeError(msg)
        logger.warning(msg)
        return 0

    ws = str(Path(workspace).expanduser().resolve())
    for item in protected_roots():
        if _overlaps(ws, item):
            msg = f"workspace {ws} 与受保护路径 {item} 重叠，无法建立有效边界"
            logger.error("workspace_guard: %s", msg)
            if _required():
                raise RuntimeError(msg)

    ro = _filter_exposed(
        list(dict.fromkeys(default_ro_roots() + _env_roots("HARNESS_WORKSPACE_GUARD_RO") + _expand(ro_roots))),
        "只读",
    )
    rw_extra = [
        p
        for p in dict.fromkeys(default_rw_roots() + _env_roots("HARNESS_WORKSPACE_GUARD_RW") + _expand(rw_roots))
        if p != ws
    ]
    rw = [ws] + _filter_exposed(rw_extra, "可写")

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
        "workspace 边界已启用(landlock v%s): rw=%s ro=%s",
        abi,
        rw,
        ro,
    )
    return abi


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
) -> None:
    args = [
        sys.executable,
        "-I",
        str(Path(__file__).resolve()),
        "--root",
        workspace,
    ]
    for item in dict.fromkeys(_expand(ro_roots)):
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
) -> str:
    """生成一个 shim 脚本并返回其路径；shim 会先施加 Landlock 再 exec 真身。"""
    real = str(Path(real_bin).expanduser().resolve())
    if not enabled():
        return real
    ws = str(Path(workspace).expanduser().resolve())
    ident = name or Path(real).name
    digest = abs(hash((real, ws, tuple(ro_roots), tuple(rw_roots), _strict_policy())))
    shim_path = Path(_shim_dir()) / f"{ident}-{digest:x}"
    _write_shim(shim_path, real, ws, ro_roots, rw_roots)
    return str(shim_path)


def make_path_shim(
    exe_name: str,
    real_bin: str | os.PathLike,
    workspace: str | os.PathLike,
    *,
    ro_roots: Sequence[str] = (),
    rw_roots: Sequence[str] = (),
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
    _write_shim(shim_dir / exe_name, real, ws, ro_roots, rw_roots)
    return str(shim_dir)


def wrap_command(
    command: Sequence[str],
    workspace: str | os.PathLike,
    *,
    ro_roots: Sequence[str] = (),
    rw_roots: Sequence[str] = (),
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
    ]
    for path in dict.fromkeys(_expand(ro_roots)):
        args += ["--ro", path]
    for path in dict.fromkeys(_expand(rw_roots)):
        args += ["--rw", path]
    args += ["--", *argv]
    return args


# ---------------------------------------------------------------------------
# 独立执行入口
# ---------------------------------------------------------------------------


def _main(argv: Sequence[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="workspace_guard")
    parser.add_argument("--root", required=True, help="可读写 workspace 根")
    parser.add_argument("--ro", action="append", default=[], help="额外只读根")
    parser.add_argument("--rw", action="append", default=[], help="额外可写根")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    ns = parser.parse_args(argv)

    cmd = list(ns.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        parser.error("缺少要执行的命令")

    apply(ns.root, ro_roots=ns.ro, rw_roots=ns.rw)
    os.execvpe(cmd[0], cmd, os.environ)
    return 127


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
