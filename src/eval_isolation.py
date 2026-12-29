"""Evaluator rubrics & runtime isolation helpers (TEAM-455 P0 + P1).

Stdlib-only module shared across config loading, workspace staging, harness
orchestration, evaluator logging, and agent client session management.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set

logger = logging.getLogger("harness_automation")

EVAL_ISOLATION_HARDENED = True

# High-confidence evaluation filenames that MUST NEVER be exposed in main agent
# workspaces or remain readable in user_dir during task execution.
_ALWAYS_SENSITIVE_FILENAME_PATTERNS = (
    re.compile(r"^user_quer(?:y|ies)(?:[._-].*)?\.json$", re.IGNORECASE),
    re.compile(r"^.*rubrics?(?:[._-].*)?\.json$", re.IGNORECASE),
    re.compile(r"^oracle(?:[._-].*)?\.json$", re.IGNORECASE),
    re.compile(r"^rendered_prompt\.json$", re.IGNORECASE),
    re.compile(r"^axes_sampled.*\.json$", re.IGNORECASE),
)

# Candidate filenames that may be either evaluation specs or legitimate user
# business data; verified by JSON schema inspection to prevent false positives.
_CONTENT_CHECK_FILENAME_PATTERNS = (
    re.compile(r"^eval[._-].*\.json$", re.IGNORECASE),
    re.compile(r"^.*[._-]eval\.json$", re.IGNORECASE),
    re.compile(r"^scoring(?:[._-].*)?\.json$", re.IGNORECASE),
    re.compile(r"^ground_truth(?:[._-].*)?\.json$", re.IGNORECASE),
    re.compile(r"^gt\.json$", re.IGNORECASE),
)

_EVAL_SCHEMA_STRONG_KEYS = frozenset({
    "custom_rubrics",
    "rubric_spec_v1",
    "judge_assertions",
    "rubrics_ref",
    "scoring_ref",
    "oracle_ref",
    "bucket_map",
    "gate_zero",
    "eval_step",
    "rubric_checks",
})

_SKIP_SCAN_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".sessions",
    "skills",
})

_MAX_CONTENT_INSPECT_BYTES = 10 * 1024 * 1024  # 10 MiB


def is_evaluator_agent(agent_name: Optional[str], session_name: Optional[str] = None) -> bool:
    """Return True if an agent/session belongs to an evaluator role."""
    aname = str(agent_name or "").strip().lower()
    sname = str(session_name or "").strip().lower()
    if aname == "evaluator" or aname.startswith("evaluator_") or aname.endswith("_evaluator"):
        return True
    if sname.startswith("eval_"):
        return True
    return False


def _json_has_eval_schema(obj: Any, *, depth: int = 0) -> bool:
    """Recursively inspect a parsed JSON object for unmistakable evaluator schema keys."""
    if depth > 6:
        return False
    if isinstance(obj, dict):
        keys = set(obj.keys())
        if keys & _EVAL_SCHEMA_STRONG_KEYS:
            return True
        if "rubrics" in keys and isinstance(obj.get("rubrics"), list):
            return True
        if "assertions" in keys and isinstance(obj.get("assertions"), list):
            for item in obj["assertions"][:5]:
                if isinstance(item, dict) and ({"criterion", "evidence", "mode"} & set(item.keys())):
                    return True
        if "evaluate" in keys:
            ev = obj.get("evaluate")
            if isinstance(ev, dict) and (
                {"rubrics", "rubrics_ref", "scoring_ref", "oracle_ref", "custom_rubrics", "scoring"}
                & set(ev.keys())
            ):
                return True
            if isinstance(ev, list):
                for item in ev[:5]:
                    if _json_has_eval_schema(item, depth=depth + 1):
                        return True
        for val in obj.values():
            if isinstance(val, (dict, list)) and _json_has_eval_schema(val, depth=depth + 1):
                return True
    elif isinstance(obj, list):
        for item in obj[:20]:
            if isinstance(item, (dict, list)) and _json_has_eval_schema(item, depth=depth + 1):
                return True
    return False


def is_sensitive_eval_file(path: Path) -> bool:
    """Return True if ``path`` matches a sensitive evaluation file that must be isolated."""
    name = path.name
    for pat in _ALWAYS_SENSITIVE_FILENAME_PATTERNS:
        if pat.match(name):
            return True
    for pat in _CONTENT_CHECK_FILENAME_PATTERNS:
        if pat.match(name):
            try:
                if not path.is_file():
                    return False
                if path.stat().st_size > _MAX_CONTENT_INSPECT_BYTES:
                    return False
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeDecodeError):
                return False
            return _json_has_eval_schema(raw)
    return False


def discover_sensitive_eval_files(
    user_dir: Optional[Path],
    content_root: Optional[Path] = None,
    *,
    max_depth: int = 2,
    already_vaulted: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """Scan ``user_dir`` (and ``content_root`` if distinct) for sensitive evaluation files.

    Returns ``{resolved_path_str: original_text}`` for files not already in ``already_vaulted``.
    Bounded to ``max_depth`` subdirectories to avoid scanning deep user project trees.
    """
    roots: List[Path] = []
    seen_roots: Set[str] = set()
    for candidate in (user_dir, content_root):
        if candidate is None:
            continue
        try:
            resolved = Path(candidate).expanduser().resolve()
        except OSError:
            continue
        if not resolved.is_dir():
            continue
        key = str(resolved)
        if key not in seen_roots:
            seen_roots.add(key)
            roots.append(resolved)

    existing = set(already_vaulted.keys()) if already_vaulted else set()
    discovered: Dict[str, str] = {}

    for root in roots:
        for cur_dir, dirnames, filenames in os.walk(root):
            cur_path = Path(cur_dir)
            try:
                rel_parts = cur_path.relative_to(root).parts
            except ValueError:
                rel_parts = ()
            depth = len(rel_parts)
            # Prune skipped directories and directories beyond max_depth
            if depth >= max_depth:
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames if d not in _SKIP_SCAN_DIRS]

            for fname in filenames:
                fpath = cur_path / fname
                try:
                    resolved_str = str(fpath.resolve())
                except OSError:
                    continue
                if resolved_str in existing or resolved_str in discovered:
                    continue
                if not is_sensitive_eval_file(fpath):
                    continue
                try:
                    raw_text = fpath.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    logger.warning("[文件隔离] 读取敏感评测文件失败(仍标记隔离): %s (%s)", fpath, exc)
                    raw_text = ""
                discovered[resolved_str] = raw_text
    return discovered


def isolate_file_vault(vault: Mapping[str, str]) -> int:
    """Remove all vaulted evaluation files from disk (idempotent)."""
    removed = 0
    for path_str in vault:
        try:
            p = Path(path_str)
            if p.exists() or p.is_symlink():
                p.unlink(missing_ok=True)
                removed += 1
                logger.debug("[文件隔离] 已移除敏感评测文件: %s", path_str)
        except OSError as exc:
            logger.warning("[文件隔离] 删除失败(忽略): %s (%s)", path_str, exc)
    return removed


def restore_file_vault(vault: Mapping[str, str]) -> int:
    """Restore vaulted evaluation files back to disk after run completion (best-effort)."""
    restored = 0
    for path_str, raw_text in vault.items():
        if raw_text == "":
            continue
        try:
            p = Path(path_str)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(raw_text, encoding="utf-8")
            restored += 1
            logger.debug("[文件隔离] 已还原: %s", path_str)
        except OSError as exc:
            logger.warning("[文件隔离] 还原失败(忽略): %s (%s)", path_str, exc)
    return restored


def redact_task_config_dict(doc: Any) -> Dict[str, Any]:
    """Return a minimal, non-sensitive view of a task config JSON safe to leave on disk.

    Preserves agent names & harness metadata (enough for post-run ``run_stats``) while
    stripping all rubrics, scoring, oracle, refs, axes, OBS URIs, and credentials.
    """
    if not isinstance(doc, Mapping):
        return {"_redacted": True}
    out: Dict[str, Any] = {"_redacted": True}
    if "harness_type" in doc:
        out["harness_type"] = doc["harness_type"]
    if "user_max_turn" in doc:
        out["user_max_turn"] = doc["user_max_turn"]
    if isinstance(doc.get("system"), Mapping):
        out["system"] = copy.deepcopy(dict(doc["system"]))
    agents = doc.get("agents")
    if isinstance(agents, list):
        out["agents"] = [
            {"name": ag.get("name")}
            for ag in agents
            if isinstance(ag, Mapping) and ag.get("name")
        ]
    return out


class RuntimeConfigRedactor:
    """Context manager that redacts task config JSONs on disk while main agent runs.

    Saves raw file bytes in memory on entry, replaces each existing config file with
    a redacted JSON stub (zero rubrics/scoring/oracle/refs/OBS URIs), and restores
    the original bytes on exit (when ``restore=True``).
    """

    def __init__(
        self,
        paths: Iterable[Optional[str | Path]],
        *,
        restore: bool = True,
        unlink_paths: Iterable[Optional[str | Path]] = (),
    ) -> None:
        self._paths: List[Path] = []
        seen: Set[str] = set()
        for raw in paths:
            if not raw:
                continue
            try:
                p = Path(raw).expanduser().resolve()
            except OSError:
                continue
            key = str(p)
            if key not in seen:
                seen.add(key)
                self._paths.append(p)
        self._unlink_paths: List[Path] = []
        for raw in unlink_paths:
            if not raw:
                continue
            try:
                p = Path(raw).expanduser().resolve()
            except OSError:
                continue
            if str(p) not in seen:
                seen.add(str(p))
                self._unlink_paths.append(p)
        self._restore = restore
        self._backups: Dict[Path, bytes] = {}
        self._unlinked_backups: Dict[Path, bytes] = {}

    def __enter__(self) -> "RuntimeConfigRedactor":
        for p in self._paths:
            if not p.is_file():
                continue
            try:
                raw_bytes = p.read_bytes()
                self._backups[p] = raw_bytes
                try:
                    parsed = json.loads(raw_bytes.decode("utf-8"))
                    redacted = redact_task_config_dict(parsed)
                except (ValueError, UnicodeDecodeError):
                    redacted = {"_redacted": True}
                tmp = p.with_suffix(p.suffix + ".redact.tmp")
                tmp.write_text(json.dumps(redacted, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp, p)
                logger.debug("[配置脱敏] 运行期已脱敏配置文件: %s", p)
            except OSError as exc:
                logger.warning("[配置脱敏] 脱敏失败(忽略): %s (%s)", p, exc)

        for p in self._unlink_paths:
            if not p.is_file():
                continue
            try:
                self._unlinked_backups[p] = p.read_bytes()
                p.unlink(missing_ok=True)
                logger.debug("[配置脱敏] 运行期已隐藏敏感文件: %s", p)
            except OSError as exc:
                logger.warning("[配置脱敏] 隐藏文件失败(忽略): %s (%s)", p, exc)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self._restore:
            self._backups.clear()
            self._unlinked_backups.clear()
            return
        for p, raw_bytes in self._backups.items():
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp = p.with_suffix(p.suffix + ".restore.tmp")
                tmp.write_bytes(raw_bytes)
                os.replace(tmp, p)
            except OSError as exc:
                logger.warning("[配置脱敏] 还原配置文件失败(忽略): %s (%s)", p, exc)
        for p, raw_bytes in self._unlinked_backups.items():
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(raw_bytes)
            except OSError as exc:
                logger.warning("[配置脱敏] 还原文件失败(忽略): %s (%s)", p, exc)
        self._backups.clear()
        self._unlinked_backups.clear()


def allocate_isolated_eval_dir(prefix: str = "eval_iso_") -> Path:
    """Create a private 0700 temp directory outside home dotdirs and agent workspaces."""
    base_root = str(os.environ.get("EVAL_ISOLATION_TMPDIR") or "").strip()
    if base_root:
        Path(base_root).mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix=f".{prefix}", dir=base_root))
    else:
        path = Path(tempfile.mkdtemp(prefix=f".{prefix}"))
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def purge_dir_contents(path: Optional[Path], *, keep_names: Sequence[str] = ()) -> int:
    """Delete files/subdirectories inside ``path`` except ``keep_names`` (best-effort)."""
    if path is None or not path.is_dir():
        return 0
    keep = set(keep_names)
    removed = 0
    try:
        entries = list(path.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if entry.name in keep:
            continue
        try:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            removed += 1
        except OSError:
            continue
    return removed


def cleanup_isolated_eval_dir(path: Optional[Path]) -> None:
    """Remove an isolated evaluator temp directory completely (best-effort)."""
    if path is None:
        return
    try:
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass
