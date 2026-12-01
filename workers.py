"""Collect active and recently completed external CLI workers (agy, codex, cursor).

Reads two sources without ever invoking subprocesses or exposing prompts,
raw command lines, or environment variables:
  1. Hermes's background process registry across all profiles
     (``processes.json`` for running jobs and ``logs/process-results/proc_*.json``
     for recently completed jobs).
  2. Running Linux OS processes via pure ``/proc`` reads (gracefully returning
     ``[]`` on systems without ``/proc``), deduplicated against registry PIDs
     and their parent chains.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

try:  # plugin loader: package context
    from ._siblings import load as _load_sibling
except ImportError:  # loaded standalone by path (dashboard, plugin_api, tests)
    import importlib.util as _util

    _siblings_module = sys.modules.get("flightdeck__siblings")
    if _siblings_module is None:
        _spec = _util.spec_from_file_location(
            "flightdeck__siblings", Path(__file__).resolve().parent / "_siblings.py"
        )
        if _spec is None or _spec.loader is None:
            raise ImportError("cannot load flightdeck _siblings.py")
        _siblings_module = _util.module_from_spec(_spec)
        sys.modules["flightdeck__siblings"] = _siblings_module
        _spec.loader.exec_module(_siblings_module)
    _load_sibling = _siblings_module.load

ROOT_PROFILE_LABEL = "default"
MAX_REDIRECT_BYTES = 10 * 1024 * 1024  # 10 MiB

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_NAMES = {"sh", "bash", "zsh", "dash", "ksh"}
_NODE_NAMES = {"node", "nodejs"}

_AGY_EXCLUDED_FLAGS = {"--help", "-h", "--version"}
_AGY_EXCLUDED_SUBCOMMANDS = {
    "help", "models", "update", "install", "changelog", "conversations",
    "agent", "agents", "mcp", "plugin", "plugins", "remote-control", "mic-serve",
}

_CODEX_EXCLUDED_FLAGS = {"--help", "-h", "--version"}
_CODEX_EXCLUDED_SUBCOMMANDS = {"login", "logout", "help"}

_CURSOR_EXCLUDED_FLAGS = {"--help", "-h", "--version"}
_CURSOR_EXCLUDED_SUBCOMMANDS = {"help", "login", "logout", "update"}
_CURSOR_GUI_MARKERS = ("crashpad", "helper", "renderer")


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _timestamp_or_none(value: Any) -> float | None:
    num = _float_or_none(value)
    if num is not None:
        return num
    if isinstance(value, str) and value.strip():
        from datetime import datetime

        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _hermes_root() -> Path:
    try:
        config = _load_sibling("config", __package__)
        if config is not None and hasattr(config, "_hermes_root"):
            return Path(config._hermes_root())
    except Exception:
        pass
    env = os.environ.get("HERMES_HOME", "").strip()
    return Path(env).expanduser() if env else Path.home() / ".hermes"


def _profile_dirs(hermes_root: Path) -> list[tuple[str, Path]]:
    dirs: list[tuple[str, Path]] = [(ROOT_PROFILE_LABEL, hermes_root)]
    profiles_dir = hermes_root / "profiles"
    try:
        for entry in sorted(profiles_dir.iterdir(), key=lambda p: p.name):
            if entry.is_dir():
                dirs.append((entry.name, entry))
    except OSError:
        pass
    return dirs


def _safe_split(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def _strip_shell_redirects(tokens: list[str]) -> tuple[list[str], str | None]:
    """Strip shell redirection operators from *tokens* and return (clean_tokens, output_redirect)."""
    clean: list[str] = []
    output_redirect: str | None = None
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok in {">", "1>", ">>", "1>>", "&>", "&>>"}:
            if i + 1 < n:
                target = tokens[i + 1]
                if tok in {">", "1>", "&>"} and target and target != "/dev/null":
                    output_redirect = target
                i += 2
                continue
            i += 1
            continue
        if tok in {"2>", "2>>", "<"}:
            i += 2
            continue
        if tok in {"2>&1", "1>&2", ">&2"}:
            i += 1
            continue
        if tok.startswith("2>") or tok.startswith("<"):
            i += 1
            continue
        if tok.startswith(("1>", ">", "&>")):
            prefix_len = 2 if tok.startswith(("1>", "&>")) else 1
            rest = tok[prefix_len:]
            if rest.startswith(">"):
                # Append redirect (>> / 1>> / &>>) — skip without overwriting
                i += 1
                continue
            if rest and not rest.startswith("&") and rest != "/dev/null":
                output_redirect = rest
            i += 1
            continue
        clean.append(tok)
        i += 1
    return clean, output_redirect


def _split_shell_segments(tokens: list[str]) -> list[list[str]]:
    """Split a shell token list on command separators (&&, ||, ;, |)."""
    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok in {"&&", "||", ";", "|"}:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    return segments


def _unwrap_env_prefix(tokens: list[str]) -> list[str]:
    """Strip leading KEY=val assignments and ``env`` wrappers."""
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if _ENV_ASSIGN_RE.match(tok):
            i += 1
            continue
        base = os.path.basename(tok)
        if base == "env":
            i += 1
            while i < n:
                sub = tokens[i]
                if _ENV_ASSIGN_RE.match(sub):
                    i += 1
                elif sub in {"-u", "--unset", "-C", "--chdir"}:
                    i += 2
                elif sub.startswith("-"):
                    i += 1
                else:
                    break
            continue
        break
    return tokens[i:]


def _detect_tool(argv: list[str]) -> tuple[str, list[str]] | None:
    """Identify supported CLI tool and return ``(tool, remaining_args)`` or ``None``."""
    if not argv:
        return None
    exe = argv[0]
    exe_lower = exe.lower()
    base = os.path.basename(exe).lower()
    rest = argv[1:]

    # Reject Electron / GUI helper binaries immediately
    if any(marker in exe_lower for marker in _CURSOR_GUI_MARKERS):
        return None
    if any(arg.startswith("--type=") for arg in rest):
        return None

    # node .../codex
    if base in _NODE_NAMES and rest:
        script_idx = 0
        while script_idx < len(rest) and rest[script_idx].startswith("-"):
            # Skip node flags (e.g. --no-warnings, -r mod)
            if rest[script_idx] in {"-r", "--require", "-e", "--eval", "--loader", "--import"}:
                script_idx += 2
            else:
                script_idx += 1
        if script_idx < len(rest):
            script = rest[script_idx]
            script_base = os.path.basename(script).lower()
            script_norm = script.replace("\\", "/").lower()
            if (
                script_base in {"codex", "codex.js", "codex.mjs", "codex.cjs"}
                or "/codex/bin/" in script_norm
            ):
                return ("codex", rest[script_idx + 1 :])
        return None

    if base == "agy":
        return ("agy", rest)

    if base == "codex":
        return ("codex", rest)

    if base == "cursor-agent":
        return ("cursor", rest)

    if base == "agent" and "cursor" in exe_lower:
        return ("cursor", rest)

    if base == "cursor":
        # Only `cursor agent ...` is a worker; bare `cursor` is the GUI editor.
        if rest and rest[0] == "agent":
            return ("cursor", rest[1:])
        return None

    return None


def _parse_tool_args(tool: str, args: list[str]) -> dict[str, Any] | None:
    """Extract safe metadata from tool argv; return None for excluded commands."""
    excluded_flags = (
        _AGY_EXCLUDED_FLAGS
        if tool == "agy"
        else _CODEX_EXCLUDED_FLAGS
        if tool == "codex"
        else _CURSOR_EXCLUDED_FLAGS
    )
    excluded_subcommands = (
        _AGY_EXCLUDED_SUBCOMMANDS
        if tool == "agy"
        else _CODEX_EXCLUDED_SUBCOMMANDS
        if tool == "codex"
        else _CURSOR_EXCLUDED_SUBCOMMANDS
    )

    model: str | None = None
    mode: str | None = None
    workdir_flag: str | None = None
    first_positional: str | None = None

    # Flags that take a following value token (which must NOT be treated as a subcommand)
    value_flags = {
        "-m", "--model", "--mode", "--sandbox", "-C", "--cd", "--workdir",
        "--output-format", "--format", "--config", "-c", "--profile",
        "--approval-mode", "--ask-for-approval", "-a", "--max-turns",
        "--timeout", "--session", "--resume", "--add-dir", "--color",
        "--output-last-message", "-o", "--image", "-i",
    }
    prompt_flags = {"-p", "--prompt"}

    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            break
        if tok in excluded_flags:
            return None

        # Prompt flags: discard their value immediately so prompt text is never inspected.
        if tok in prompt_flags:
            if i + 1 < n and not args[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
            continue
        if tok.startswith("--prompt=") or tok.startswith("-p="):
            i += 1
            continue
        if tok == "--print":
            i += 1
            continue

        # Model
        if tok in {"--model", "-m"}:
            if i + 1 < n:
                model = args[i + 1] or None
                i += 2
                continue
        elif tok.startswith("--model="):
            model = tok.split("=", 1)[1] or None
            i += 1
            continue
        elif tok.startswith("-m=") and len(tok) > 3:
            model = tok.split("=", 1)[1] or None
            i += 1
            continue

        # Mode / sandbox
        if tok == "--mode":
            if i + 1 < n:
                mode = args[i + 1] or None
                i += 2
                continue
        elif tok.startswith("--mode="):
            mode = tok.split("=", 1)[1] or None
            i += 1
            continue
        elif tool == "codex" and tok == "--sandbox":
            if i + 1 < n:
                mode = args[i + 1] or None
                i += 2
                continue
        elif tool == "codex" and tok.startswith("--sandbox="):
            mode = tok.split("=", 1)[1] or None
            i += 1
            continue
        elif tool == "codex" and tok == "--full-auto":
            if mode is None:
                mode = "full-auto"
            i += 1
            continue

        # Workdir
        if tok in {"-C", "--cd", "--workdir"}:
            if i + 1 < n:
                workdir_flag = args[i + 1] or None
                i += 2
                continue
        elif tok.startswith(("--cd=", "--workdir=", "-C=")):
            workdir_flag = tok.split("=", 1)[1] or None
            i += 1
            continue

        # Other known value-taking flags: skip their value cleanly
        if tok in value_flags:
            i += 2 if i + 1 < n else 1
            continue
        if tok.startswith("-"):
            i += 1
            continue

        if first_positional is None:
            first_positional = tok
        i += 1

    if first_positional is not None and first_positional.lower() in excluded_subcommands:
        return None

    return {
        "tool": tool,
        "model": model,
        "mode": mode,
        "workdir_flag": workdir_flag,
        "output_redirect": None,
    }


def parse_cli_command(command_or_argv: str | list[str] | tuple[str, ...] | None) -> dict[str, Any] | None:
    """Parse a shell command string or argv list into safe worker metadata.

    Returns ``None`` if the command is not a supported external CLI worker
    (``agy``, ``codex``, ``cursor``) or is an excluded utility/GUI invocation.
    Never returns prompt text, raw command lines, or environment variables.
    """
    if not command_or_argv:
        return None

    if isinstance(command_or_argv, str):
        raw_tokens = _safe_split(command_or_argv)
        if not raw_tokens:
            return None
        cd_dir: str | None = None
        for segment in _split_shell_segments(raw_tokens):
            clean, output_redirect = _strip_shell_redirects(segment)
            clean = _unwrap_env_prefix(clean)
            if not clean:
                continue
            if clean[0] == "cd" and len(clean) >= 2:
                cd_dir = clean[1]
                continue
            # Unwrap `sh -c "..."` / `bash -lc "..."`
            if os.path.basename(clean[0]).lower() in _SHELL_NAMES:
                for idx, tok in enumerate(clean[1:], start=1):
                    if tok in {"-c", "-lc", "-ic"} and idx + 1 < len(clean):
                        nested = parse_cli_command(clean[idx + 1])
                        if nested is not None:
                            if nested["output_redirect"] is None and output_redirect:
                                nested["output_redirect"] = output_redirect
                            if nested["workdir_flag"] is None and cd_dir:
                                nested["workdir_flag"] = cd_dir
                            return nested
                continue
            detected = _detect_tool(clean)
            if detected is None:
                continue
            tool, args = detected
            parsed = _parse_tool_args(tool, args)
            if parsed is not None:
                parsed["output_redirect"] = output_redirect
                if parsed["workdir_flag"] is None and cd_dir:
                    parsed["workdir_flag"] = cd_dir
                return parsed
        return None

    # list[str] / tuple[str, ...] argv (e.g. from /proc/<pid>/cmdline)
    argv = [str(item) for item in command_or_argv if item is not None and str(item) != ""]
    if not argv:
        return None
    argv = _unwrap_env_prefix(argv)
    if not argv:
        return None
    detected = _detect_tool(argv)
    if detected is None:
        return None
    tool, args = detected
    return _parse_tool_args(tool, args)


def _extract_json_objects(text: str) -> list[dict[str, Any]]:
    """Extract JSON dict objects from possibly noisy stdout/stderr or NDJSON text."""
    if not text:
        return []
    stripped = text.strip()
    if not stripped:
        return []
    try:
        whole = json.loads(stripped)
        if isinstance(whole, dict):
            return [whole]
    except (ValueError, TypeError):
        pass

    objects: list[dict[str, Any]] = []
    decoder = json.JSONDecoder()
    pos = 0
    length = len(text)
    max_scans = 5000
    scans = 0
    while pos < length and scans < max_scans:
        idx = text.find("{", pos)
        if idx < 0:
            break
        scans += 1
        try:
            obj, end = decoder.raw_decode(text, idx)
        except ValueError:
            pos = idx + 1
            continue
        if isinstance(obj, dict):
            objects.append(obj)
        pos = max(end, idx + 1)
    return objects


def _normalize_usage(raw: dict[str, Any]) -> dict[str, int | None] | None:
    if not isinstance(raw, dict):
        return None
    input_tokens = _int_or_none(
        raw.get("input_tokens") if "input_tokens" in raw else raw.get("prompt_tokens")
    )
    output_tokens = _int_or_none(
        raw.get("output_tokens") if "output_tokens" in raw else raw.get("completion_tokens")
    )
    thinking_tokens = _int_or_none(
        raw.get("thinking_tokens")
        if "thinking_tokens" in raw
        else raw.get("reasoning_tokens")
        if "reasoning_tokens" in raw
        else raw.get("reasoning_output_tokens")
    )
    cache_read_tokens = _int_or_none(
        raw.get("cache_read_tokens")
        if "cache_read_tokens" in raw
        else raw.get("cached_input_tokens")
        if "cached_input_tokens" in raw
        else raw.get("cached_tokens")
    )
    total_tokens = _int_or_none(raw.get("total_tokens"))
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    usage = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "thinking_tokens": thinking_tokens,
        "cache_read_tokens": cache_read_tokens,
        "total_tokens": total_tokens,
    }
    if all(v is None for v in usage.values()):
        return None
    return usage


def parse_usage_from_output(text: str) -> dict[str, Any]:
    """Extract normalized final token usage and metadata from CLI JSON/NDJSON output.

    Supports:
      - ``agy --output-format json``
      - ``codex --json`` (sums across ``turn.completed`` NDJSON events)
      - ``cursor-agent --output-format json`` / ``stream-json`` (``duration_ms``)
    """
    empty: dict[str, Any] = {
        "usage": None,
        "duration_seconds": None,
        "num_turns": None,
        "status": None,
    }
    objects = _extract_json_objects(text)
    if not objects:
        return empty

    # Codex NDJSON: sum usage across turn.completed events
    codex_turns = [
        obj for obj in objects
        if obj.get("type") == "turn.completed" and isinstance(obj.get("usage"), dict)
    ]
    if codex_turns:
        in_sum = 0
        out_sum = 0
        cache_sum = 0
        think_sum = 0
        has_in = False
        has_out = False
        has_cache = False
        has_think = False
        for ev in codex_turns:
            u = _normalize_usage(ev["usage"])
            if u is None:
                continue
            if u["input_tokens"] is not None:
                in_sum += u["input_tokens"]
                has_in = True
            if u["output_tokens"] is not None:
                out_sum += u["output_tokens"]
                has_out = True
            if u["cache_read_tokens"] is not None:
                cache_sum += u["cache_read_tokens"]
                has_cache = True
            if u["thinking_tokens"] is not None:
                think_sum += u["thinking_tokens"]
                has_think = True
        usage = {
            "input_tokens": in_sum if has_in else None,
            "output_tokens": out_sum if has_out else None,
            "thinking_tokens": think_sum if has_think else None,
            "cache_read_tokens": cache_sum if has_cache else None,
            "total_tokens": (in_sum + out_sum) if (has_in and has_out) else None,
        }
        if all(v is None for v in usage.values()):
            usage = None
        result_status = None
        for obj in reversed(objects):
            if obj.get("type") in {"turn.failed", "error"} or obj.get("is_error") is True:
                result_status = "error"
                break
        return {
            "usage": usage,
            "duration_seconds": None,
            "num_turns": len(codex_turns),
            "status": result_status,
        }

    # Single-object or stream-json result (agy, cursor-agent)
    usage: dict[str, int | None] | None = None
    duration_seconds: float | None = None
    num_turns: int | None = None
    result_status: str | None = None

    for obj in objects:
        if isinstance(obj.get("usage"), dict):
            normalized = _normalize_usage(obj["usage"])
            if normalized is not None:
                usage = normalized
        dur_s = _float_or_none(obj.get("duration_seconds"))
        if dur_s is not None and dur_s >= 0:
            duration_seconds = dur_s
        else:
            dur_ms = _float_or_none(obj.get("duration_ms"))
            if dur_ms is not None and dur_ms >= 0:
                duration_seconds = dur_ms / 1000.0
        turns = _int_or_none(obj.get("num_turns"))
        if turns is not None:
            num_turns = turns
        if obj.get("is_error") is True:
            result_status = "error"
        elif isinstance(obj.get("status"), str) and obj["status"].strip():
            result_status = obj["status"].strip()

    return {
        "usage": usage,
        "duration_seconds": duration_seconds,
        "num_turns": num_turns,
        "status": result_status,
    }


def _resolve_workdir(workdir_flag: str | None, cwd: str | None) -> tuple[str | None, str | None]:
    workdir: str | None = None
    if workdir_flag:
        flag_path = Path(workdir_flag).expanduser()
        if flag_path.is_absolute():
            workdir = str(flag_path)
        elif cwd:
            workdir = str((Path(cwd) / flag_path).resolve(strict=False))
        else:
            workdir = str(flag_path)
    elif cwd:
        workdir = str(cwd)
    if not workdir:
        return None, None
    name = Path(workdir).name or workdir
    return workdir, name


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False


def _resolve_redirect_path(redirect: str | None, base_dir: str | None) -> Path | None:
    if not redirect:
        return None
    try:
        path = Path(redirect).expanduser()
        if not path.is_absolute() and base_dir:
            path = Path(base_dir) / path
        return path.resolve(strict=False)
    except OSError:
        return None


def _read_redirect_file(
    redirect: str | Path,
    base_dir: str | None,
    started_at: float | None,
    receipt_mtime: float | None = None,
) -> str:
    if not redirect:
        return ""
    try:
        path = redirect if isinstance(redirect, Path) else Path(redirect).expanduser()
        if not path.is_absolute() and base_dir:
            path = Path(base_dir) / path
        if not path.is_file():
            return ""
        stat = path.stat()
        if stat.st_size <= 0 or stat.st_size > MAX_REDIRECT_BYTES:
            return ""
        if started_at is not None and stat.st_mtime < started_at - 1.0:
            return ""
        if receipt_mtime is not None and stat.st_mtime > receipt_mtime + 5.0:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _read_proc_btime(proc_root: Path) -> int | None:
    try:
        text = (proc_root / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("btime "):
            parts = line.split()
            if len(parts) >= 2:
                return _int_or_none(parts[1])
    return None


def _read_proc_stat(proc_root: Path, pid: int) -> tuple[int | None, int | None]:
    """Return ``(ppid, start_ticks)`` from ``<proc_root>/<pid>/stat``."""
    try:
        text = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    rparen = text.rfind(")")
    if rparen < 0:
        return None, None
    fields = text[rparen + 1 :].split()
    # After `(comm)`, fields[0] is field 3 (state), fields[1] is field 4 (ppid),
    # and fields[19] is field 22 (starttime in clock ticks).
    ppid = _int_or_none(fields[1]) if len(fields) > 1 else None
    start_ticks = _int_or_none(fields[19]) if len(fields) > 19 else None
    return ppid, start_ticks


def _read_proc_cmdline(proc_root: Path, pid: int) -> list[str]:
    try:
        raw = (proc_root / str(pid) / "cmdline").read_bytes()
    except OSError:
        return []
    if not raw:
        return []
    return [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]


def _read_proc_cwd(proc_root: Path, pid: int) -> str | None:
    try:
        return os.readlink(proc_root / str(pid) / "cwd")
    except OSError:
        return None


def _ancestor_registry_pid(
    pid: int,
    live_pids: set[int],
    proc_root: Path,
    ppid_cache: dict[int, int | None],
) -> int | None:
    """Return the matching live registry PID if *pid* or any ancestor is in *live_pids*."""
    current: int | None = pid
    seen: set[int] = set()
    for _ in range(32):
        if current is None or current <= 1 or current in seen:
            return None
        if current in live_pids:
            return current
        seen.add(current)
        if current not in ppid_cache:
            ppid, _ = _read_proc_stat(proc_root, current)
            ppid_cache[current] = ppid
        current = ppid_cache[current]
    return None


def _collect_registry_workers(
    hermes_root: Path,
    now: float,
    window_seconds: int,
) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]]]:
    """Read running and recently completed CLI workers from Hermes registries."""
    workers: list[dict[str, Any]] = []
    live_by_pid: dict[int, dict[str, Any]] = {}
    live_ids: set[str] = set()
    completed_candidates: list[dict[str, Any]] = []

    for profile_label, profile_dir in _profile_dirs(hermes_root):
        # 1) Running processes
        proc_file = profile_dir / "processes.json"
        if proc_file.is_file():
            try:
                entries = json.loads(proc_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                entries = []
            if isinstance(entries, list):
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    pid = _int_or_none(entry.get("pid"))
                    pid_scope = entry.get("pid_scope")
                    if pid_scope == "host" and pid is not None and pid > 0:
                        if not _pid_alive(pid):
                            continue
                    parsed = parse_cli_command(entry.get("command"))
                    if parsed is None:
                        continue
                    session_id = str(entry.get("session_id") or (f"pid:{pid}" if pid else ""))
                    if not session_id:
                        continue
                    live_ids.add(session_id)
                    started_at = _timestamp_or_none(entry.get("started_at"))
                    elapsed = max(0.0, now - started_at) if started_at is not None else None
                    workdir, workdir_name = _resolve_workdir(
                        parsed.get("workdir_flag"),
                        str(entry.get("cwd") or "") or None,
                    )
                    worker = {
                        "id": session_id,
                        "tool": parsed["tool"],
                        "model": parsed.get("model"),
                        "mode": parsed.get("mode"),
                        "workdir": workdir,
                        "workdir_name": workdir_name,
                        "status": "running",
                        "pid": pid,
                        "source": "registry",
                        "profile": profile_label,
                        "parent_session_id": entry.get("parent_session_id") or None,
                        "started_at": started_at,
                        "ended_at": None,
                        "elapsed_seconds": round(elapsed, 1) if elapsed is not None else None,
                        "exit_code": None,
                        "num_turns": None,
                        "usage": None,
                    }
                    workers.append(worker)
                    if pid is not None and pid > 0:
                        live_by_pid[pid] = worker

        # 2) Recently completed processes (collected first so shared redirects
        #    can be attributed solely to the latest receipt)
        results_dir = profile_dir / "logs" / "process-results"
        if results_dir.is_dir():
            try:
                result_files = sorted(results_dir.glob("proc_*.json"))
            except OSError:
                result_files = []
            for path in result_files:
                try:
                    receipt_mtime = float(path.stat().st_mtime)
                except OSError:
                    continue
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(record, dict):
                    continue
                rec_id = str(record.get("id") or path.stem)
                parsed = parse_cli_command(record.get("command"))
                if parsed is None:
                    continue
                started_at = _timestamp_or_none(record.get("started_at"))
                cwd = str(record.get("cwd") or "") or None
                workdir, workdir_name = _resolve_workdir(parsed.get("workdir_flag"), cwd)
                redirect_path = _resolve_redirect_path(
                    parsed.get("output_redirect"),
                    cwd or workdir,
                )
                completed_candidates.append({
                    "profile": profile_label,
                    "rec_id": rec_id,
                    "record": record,
                    "parsed": parsed,
                    "started_at": started_at,
                    "receipt_mtime": receipt_mtime,
                    "workdir": workdir,
                    "workdir_name": workdir_name,
                    "redirect_path": redirect_path,
                })

    # If multiple completed receipts point to the same resolved redirect file,
    # only the latest receipt (highest started_at, tie-break by receipt_mtime)
    # may read that redirect file for usage.
    latest_redirect_owner: dict[Path, tuple[tuple[bool, float, float], int]] = {}
    for idx, cand in enumerate(completed_candidates):
        if cand["rec_id"] in live_ids:
            continue
        redirect_path = cand["redirect_path"]
        if redirect_path is None:
            continue
        started_at = cand["started_at"]
        rank_key = (
            started_at is not None,
            started_at if started_at is not None else float("-inf"),
            cand["receipt_mtime"],
        )
        prev = latest_redirect_owner.get(redirect_path)
        if prev is None or rank_key > prev[0]:
            latest_redirect_owner[redirect_path] = (rank_key, idx)

    cutoff = now - float(window_seconds)
    for idx, cand in enumerate(completed_candidates):
        rec_id = cand["rec_id"]
        if rec_id in live_ids:
            continue
        record = cand["record"]
        parsed = cand["parsed"]
        started_at = cand["started_at"]
        receipt_mtime = cand["receipt_mtime"]
        redirect_path = cand["redirect_path"]

        output_text = str(record.get("output") or "")
        parsed_output = parse_usage_from_output(output_text) if output_text else {
            "usage": None, "duration_seconds": None, "num_turns": None, "status": None,
        }
        if (
            parsed_output["usage"] is None
            and redirect_path is not None
            and latest_redirect_owner.get(redirect_path, (None, -1))[1] == idx
        ):
            redir_text = _read_redirect_file(
                redirect_path,
                None,
                started_at,
                receipt_mtime=receipt_mtime,
            )
            if redir_text:
                redir_parsed = parse_usage_from_output(redir_text)
                if redir_parsed["usage"] is not None:
                    parsed_output["usage"] = redir_parsed["usage"]
                if parsed_output["duration_seconds"] is None and redir_parsed["duration_seconds"] is not None:
                    parsed_output["duration_seconds"] = redir_parsed["duration_seconds"]
                if parsed_output["num_turns"] is None and redir_parsed["num_turns"] is not None:
                    parsed_output["num_turns"] = redir_parsed["num_turns"]
                if parsed_output["status"] is None and redir_parsed["status"] is not None:
                    parsed_output["status"] = redir_parsed["status"]

        duration_seconds = parsed_output["duration_seconds"]
        if duration_seconds is not None and started_at is not None:
            ended_at = started_at + duration_seconds
        else:
            ended_at = receipt_mtime
            if started_at is not None and ended_at < started_at:
                ended_at = started_at

        if ended_at < cutoff:
            continue

        if duration_seconds is not None:
            elapsed = max(0.0, duration_seconds)
        elif started_at is not None:
            elapsed = max(0.0, ended_at - started_at)
        else:
            elapsed = None

        exit_code = _int_or_none(record.get("exit_code"))
        res_status = str(parsed_output.get("status") or "").strip().lower()
        completion_reason = str(record.get("completion_reason") or "").strip().lower()
        is_error = (
            (exit_code is not None and exit_code != 0)
            or res_status in {"error", "failed", "failure"}
            or completion_reason in {"error", "failed", "killed", "timeout"}
        )

        workers.append({
            "id": rec_id,
            "tool": parsed["tool"],
            "model": parsed.get("model"),
            "mode": parsed.get("mode"),
            "workdir": cand["workdir"],
            "workdir_name": cand["workdir_name"],
            "status": "error" if is_error else "completed",
            "pid": _int_or_none(record.get("pid")),
            "source": "registry",
            "profile": cand["profile"],
            "parent_session_id": record.get("parent_session_id") or None,
            "started_at": started_at,
            "ended_at": ended_at,
            "elapsed_seconds": round(elapsed, 1) if elapsed is not None else None,
            "exit_code": exit_code,
            "num_turns": parsed_output.get("num_turns"),
            "usage": parsed_output.get("usage"),
        })

    return workers, live_by_pid


def _collect_proc_workers(
    proc_root: Path,
    now: float,
    live_by_pid: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Scan ``<proc_root>/<pid>`` for running external CLI workers."""
    if not proc_root.is_dir():
        return []
    btime = _read_proc_btime(proc_root)
    try:
        clk_tck = int(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, OSError, ValueError):
        clk_tck = 100

    live_pids = set(live_by_pid)
    ppid_cache: dict[int, int | None] = {}
    workers: list[dict[str, Any]] = []

    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return []

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        cmdline = _read_proc_cmdline(proc_root, pid)
        if not cmdline:
            continue
        parsed = parse_cli_command(cmdline)
        if parsed is None:
            continue

        ppid, start_ticks = _read_proc_stat(proc_root, pid)
        ppid_cache[pid] = ppid

        matched_reg_pid = _ancestor_registry_pid(pid, live_pids, proc_root, ppid_cache)
        if matched_reg_pid is not None:
            # Deduplicate against registry entry; enrich missing fields from child process.
            reg = live_by_pid.get(matched_reg_pid)
            if reg is not None:
                if not reg.get("model") and parsed.get("model"):
                    reg["model"] = parsed["model"]
                if not reg.get("mode") and parsed.get("mode"):
                    reg["mode"] = parsed["mode"]
                if not reg.get("workdir"):
                    cwd = _read_proc_cwd(proc_root, pid)
                    workdir, workdir_name = _resolve_workdir(parsed.get("workdir_flag"), cwd)
                    if workdir:
                        reg["workdir"] = workdir
                        reg["workdir_name"] = workdir_name
            continue

        started_at: float | None = None
        if btime is not None and start_ticks is not None and clk_tck > 0:
            started_at = float(btime) + float(start_ticks) / float(clk_tck)
        elapsed = max(0.0, now - started_at) if started_at is not None else None
        cwd = _read_proc_cwd(proc_root, pid)
        workdir, workdir_name = _resolve_workdir(parsed.get("workdir_flag"), cwd)

        workers.append({
            "id": f"pid:{pid}",
            "tool": parsed["tool"],
            "model": parsed.get("model"),
            "mode": parsed.get("mode"),
            "workdir": workdir,
            "workdir_name": workdir_name,
            "status": "running",
            "pid": pid,
            "source": "process",
            "profile": None,
            "parent_session_id": None,
            "started_at": started_at,
            "ended_at": None,
            "elapsed_seconds": round(elapsed, 1) if elapsed is not None else None,
            "exit_code": None,
            "num_turns": None,
            "usage": None,
        })

    return workers


def collect_cli_workers(
    window_seconds: int = 300,
    *,
    now: float | None = None,
    hermes_root: Path | None = None,
    proc_root: Path | None = None,
    include_os_processes: bool = True,
) -> list[dict[str, Any]]:
    """Collect active and recently completed external CLI workers.

    Returns running workers first (sorted by ``started_at`` ascending), then
    completed/error workers (sorted by ``ended_at`` descending).
    """
    moment = float(time.time() if now is None else now)
    root = Path(hermes_root) if hermes_root is not None else _hermes_root()

    registry_workers, live_by_pid = _collect_registry_workers(root, moment, int(window_seconds))
    proc_workers: list[dict[str, Any]] = []
    if include_os_processes:
        p_root = Path(proc_root) if proc_root is not None else Path("/proc")
        proc_workers = _collect_proc_workers(p_root, moment, live_by_pid)

    combined = registry_workers + proc_workers
    running = [w for w in combined if w.get("status") == "running"]
    finished = [w for w in combined if w.get("status") != "running"]

    running.sort(key=lambda w: (w.get("started_at") is None, w.get("started_at") or 0.0, w.get("id") or ""))
    finished.sort(key=lambda w: (w.get("ended_at") is None, -(w.get("ended_at") or 0.0), w.get("id") or ""))
    return running + finished


# ---------------------------------------------------------------------------
# External CLI plan-usage probes (agy /usage)
# ---------------------------------------------------------------------------

_AGY_USAGE_LOCK = threading.Lock()
_AGY_USAGE_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}


def clear_usage_cache() -> None:
    """Clear cached external CLI plan-usage probe results (for tests)."""
    with _AGY_USAGE_LOCK:
        _AGY_USAGE_CACHE.clear()


def _shorten_agy_group_name(name: str) -> str:
    cleaned = str(name or "").strip()
    lower = cleaned.lower()
    if lower == "gemini models":
        return "Gemini"
    if lower == "claude and gpt models":
        return "Claude & GPT"
    if lower.endswith(" models"):
        return cleaned[:-7].strip()
    return cleaned


def _agy_bucket_sort_key(item: tuple[int, dict[str, Any]]) -> tuple[int, int]:
    idx, bucket = item
    window = str(bucket.get("window") or "").strip().lower()
    if window == "5h":
        return (0, idx)
    if window == "weekly":
        return (1, idx)
    return (2, idx)


def parse_agy_usage_output(text: str, *, fetched_at: float | None = None) -> dict[str, Any] | None:
    """Parse ``agy --output-format json -p=/usage`` output into a PlanUsage dict."""
    if not text:
        return None
    objects = _extract_json_objects(text)
    if not objects:
        return None

    target_groups: list[Any] | None = None
    for obj in objects:
        status = obj.get("status")
        if isinstance(status, str) and status.strip().upper() not in {"SUCCESS", "OK"}:
            continue
        command = obj.get("command")
        if not isinstance(command, dict) or command.get("name") != "usage":
            continue
        data = command.get("data")
        if not isinstance(data, dict):
            continue
        groups = data.get("groups")
        if isinstance(groups, list):
            target_groups = groups
            break

    if not target_groups:
        return None

    windows: list[dict[str, Any]] = []
    for group in target_groups:
        if not isinstance(group, dict):
            continue
        group_label = _shorten_agy_group_name(str(group.get("name") or ""))
        raw_buckets = group.get("buckets")
        if not isinstance(raw_buckets, list):
            continue
        dict_buckets = [b for b in raw_buckets if isinstance(b, dict)]
        ordered = [b for _, b in sorted(enumerate(dict_buckets), key=_agy_bucket_sort_key)]
        for bucket in ordered:
            win_name = str(bucket.get("window") or bucket.get("id") or "").strip()
            label = f"{group_label} · {win_name}" if group_label and win_name else (group_label or win_name)
            if not label:
                continue
            rem = _float_or_none(bucket.get("remaining_fraction"))
            used_percent = (
                round(max(0.0, min(1.0, 1.0 - float(rem))) * 100.0, 1)
                if rem is not None
                else None
            )
            raw_reset = bucket.get("reset_time")
            reset_at: str | None = None
            if isinstance(raw_reset, str) and raw_reset.strip():
                reset_str = raw_reset.strip()
                ts = _timestamp_or_none(reset_str)
                if ts is not None and ts > 0:
                    reset_at = reset_str
            windows.append({
                "label": label,
                "used_percent": used_percent,
                "reset_at": reset_at,
            })

    if not windows:
        return None

    return {
        "plan": "Antigravity",
        "source": "agy /usage",
        "fetched_at": fetched_at,
        "windows": windows,
    }


def _resolve_agy_bin(agy_bin: str | None = None) -> str | None:
    if agy_bin is not None:
        cleaned = str(agy_bin).strip()
        return cleaned or None
    found = shutil.which("agy")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "agy"
    try:
        if fallback.is_file() and os.access(fallback, os.X_OK):
            return str(fallback)
    except OSError:
        pass
    return None


def probe_agy_usage(
    *,
    ttl_seconds: float = 60.0,
    timeout: float = 10.0,
    now: float | None = None,
    agy_bin: str | None = None,
) -> dict[str, Any] | None:
    """Probe ``agy /usage`` with a thread-safe TTL cache; never raises."""
    resolved = _resolve_agy_bin(agy_bin)
    if not resolved:
        return None

    moment = float(time.time() if now is None else now)
    with _AGY_USAGE_LOCK:
        cached = _AGY_USAGE_CACHE.get(resolved)
        if cached is not None:
            cached_at, cached_val = cached
            if 0.0 <= (moment - cached_at) < float(ttl_seconds):
                return cached_val

    parsed: dict[str, Any] | None = None
    try:
        env = {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
        proc = subprocess.run(
            [resolved, "--print-timeout", "10s", "--output-format", "json", "-p=/usage"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
        if proc.returncode == 0:
            parsed = parse_agy_usage_output(proc.stdout or "", fetched_at=moment)
    except Exception:
        parsed = None

    with _AGY_USAGE_LOCK:
        if parsed is not None:
            _AGY_USAGE_CACHE[resolved] = (moment, parsed)
            return parsed
        existing = _AGY_USAGE_CACHE.get(resolved)
        if existing is not None and existing[1] is not None:
            _AGY_USAGE_CACHE[resolved] = (moment, existing[1])
            return existing[1]
        _AGY_USAGE_CACHE[resolved] = (moment, None)
        return None


def collect_cli_quota(*, now: float | None = None, enabled: bool = True) -> dict[str, dict[str, Any]]:
    """Collect plan-usage quotas for installed external CLIs."""
    if not enabled:
        return {}
    quota = probe_agy_usage(now=now)
    return {"agy": quota} if quota is not None else {}


__all__ = [
    "clear_usage_cache",
    "collect_cli_quota",
    "collect_cli_workers",
    "parse_agy_usage_output",
    "parse_cli_command",
    "parse_usage_from_output",
    "probe_agy_usage",
]
