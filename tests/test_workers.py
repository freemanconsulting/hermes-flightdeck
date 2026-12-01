"""Tests for external CLI worker collection, parsing, and snapshot/tool integration."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

import _siblings  # noqa: E402
import api  # noqa: E402
import make_example  # noqa: E402
import workers  # noqa: E402

fd_tools = _siblings.load("tools")


# ---------------------------------------------------------------------------
# Command parsing
# ---------------------------------------------------------------------------


def test_parse_cli_command_agy_codex_cursor_and_privacy():
    agy_cmd = (
        'AGY_CLI_DISABLE_AUTO_UPDATE=true /usr/local/bin/agy '
        '--model gemini-2.5-pro --mode accept-edits -C /srv/work/alpha '
        '-p "SECRET PROMPT --model fake-model" --output-format json '
        '> /tmp/agy-out.json 2>&1'
    )
    parsed = workers.parse_cli_command(agy_cmd)
    assert parsed == {
        "tool": "agy",
        "model": "gemini-2.5-pro",
        "mode": "accept-edits",
        "workdir_flag": "/srv/work/alpha",
        "output_redirect": "/tmp/agy-out.json",
    }
    assert "SECRET" not in json.dumps(parsed)

    codex_cmd = [
        "/usr/bin/node",
        "/opt/tools/codex/bin/codex.js",
        "exec",
        "--model=o3",
        "--sandbox",
        "workspace-write",
        "--cd=/srv/work/beta",
        "--json",
        "SECRET CODEX PROMPT",
    ]
    parsed_codex = workers.parse_cli_command(codex_cmd)
    assert parsed_codex == {
        "tool": "codex",
        "model": "o3",
        "mode": "workspace-write",
        "workdir_flag": "/srv/work/beta",
        "output_redirect": None,
    }
    assert "SECRET" not in json.dumps(parsed_codex)

    parsed_codex_auto = workers.parse_cli_command(
        "codex --full-auto -m gpt-5-codex --workdir /srv/work/gamma 'fix tests'"
    )
    assert parsed_codex_auto == {
        "tool": "codex",
        "model": "gpt-5-codex",
        "mode": "full-auto",
        "workdir_flag": "/srv/work/gamma",
        "output_redirect": None,
    }

    parsed_cursor_agent = workers.parse_cli_command(
        "cursor-agent --model claude-sonnet-4 --mode plan --print 'do work'"
    )
    assert parsed_cursor_agent == {
        "tool": "cursor",
        "model": "claude-sonnet-4",
        "mode": "plan",
        "workdir_flag": None,
        "output_redirect": None,
    }

    parsed_cursor_sub = workers.parse_cli_command(
        ["/usr/local/bin/cursor", "agent", "-m", "claude-opus-4", "--workdir", "/srv/repo", "-p", "prompt"]
    )
    assert parsed_cursor_sub == {
        "tool": "cursor",
        "model": "claude-opus-4",
        "mode": None,
        "workdir_flag": "/srv/repo",
        "output_redirect": None,
    }

    parsed_cursor_path_agent = workers.parse_cli_command(
        ["/opt/cursor-cli/bin/agent", "--model=sonnet-4", "implement"]
    )
    assert parsed_cursor_path_agent is not None
    assert parsed_cursor_path_agent["tool"] == "cursor"
    assert parsed_cursor_path_agent["model"] == "sonnet-4"


def test_parse_cli_command_excludes_utility_and_gui_processes():
    excluded = [
        "agy --help",
        "agy -h",
        "agy --version",
        "agy update",
        "agy models",
        "agy conversations list",
        "agy mcp status",
        "agy remote-control",
        "codex --help",
        "codex login",
        "codex logout",
        "cursor /srv/repo",
        "/usr/share/cursor/cursor --type=renderer --no-sandbox",
        "/usr/share/cursor/chrome_crashpad_handler --monitor-self",
        "/Applications/Cursor.app/Contents/Frameworks/Cursor Helper (Renderer) --type=renderer",
        "python3 -m pytest -q",
    ]
    for cmd in excluded:
        assert workers.parse_cli_command(cmd) is None, f"should exclude: {cmd}"


# ---------------------------------------------------------------------------
# JSON usage extraction & redirect fallback
# ---------------------------------------------------------------------------


def test_parse_usage_agy_with_noisy_prefix():
    raw = (
        "jetski: warning: telemetry disabled\n"
        "jetski: initializing session\n"
        + json.dumps({
            "status": "OK",
            "duration_seconds": 42.5,
            "num_turns": 6,
            "usage": {
                "input_tokens": 61300,
                "output_tokens": 792,
                "thinking_tokens": 410,
                "cache_read_tokens": 48000,
                "total_tokens": 62092,
            },
        })
    )
    parsed = workers.parse_usage_from_output(raw)
    assert parsed["duration_seconds"] == 42.5
    assert parsed["num_turns"] == 6
    assert parsed["status"] == "OK"
    assert parsed["usage"] == {
        "input_tokens": 61300,
        "output_tokens": 792,
        "thinking_tokens": 410,
        "cache_read_tokens": 48000,
        "total_tokens": 62092,
    }


def test_parse_usage_codex_ndjson_sums_turns():
    lines = [
        json.dumps({"type": "thread.started", "thread_id": "t1"}),
        json.dumps({
            "type": "turn.completed",
            "usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 150},
        }),
        json.dumps({
            "type": "turn.completed",
            "usage": {"input_tokens": 2500, "cached_input_tokens": 1200, "output_tokens": 350},
        }),
    ]
    parsed = workers.parse_usage_from_output("\n".join(lines))
    assert parsed["num_turns"] == 2
    assert parsed["usage"] == {
        "input_tokens": 3500,
        "output_tokens": 500,
        "thinking_tokens": None,
        "cache_read_tokens": 1600,
        "total_tokens": 4000,
    }


def test_parse_usage_cursor_duration_ms():
    raw = json.dumps({
        "type": "result",
        "duration_ms": 18400,
        "num_turns": 3,
        "usage": {
            "input_tokens": 9000,
            "output_tokens": 1000,
            "cache_read_tokens": 5000,
        },
    })
    parsed = workers.parse_usage_from_output(raw)
    assert parsed["duration_seconds"] == 18.4
    assert parsed["num_turns"] == 3
    assert parsed["usage"] == {
        "input_tokens": 9000,
        "output_tokens": 1000,
        "thinking_tokens": None,
        "cache_read_tokens": 5000,
        "total_tokens": 10000,
    }


def test_redirect_fallback_and_stale_mtime_rejection(tmp_path):
    now = 1_800_000_000.0
    hermes_root = tmp_path / "hermes"
    results_dir = hermes_root / "logs" / "process-results"
    results_dir.mkdir(parents=True)

    fresh_out = tmp_path / "fresh.json"
    fresh_out.write_text(
        json.dumps({
            "duration_seconds": 12.0,
            "num_turns": 2,
            "usage": {"input_tokens": 2000, "output_tokens": 300, "total_tokens": 2300},
        }),
        encoding="utf-8",
    )
    os.utime(fresh_out, (now - 10, now - 10))

    stale_out = tmp_path / "stale.json"
    stale_out.write_text(
        json.dumps({
            "duration_seconds": 99.0,
            "usage": {"input_tokens": 99999, "output_tokens": 1, "total_tokens": 100000},
        }),
        encoding="utf-8",
    )
    # Older than started_at - 1.0 -> must be rejected
    os.utime(stale_out, (now - 500, now - 500))

    fresh_rec = results_dir / "proc_fresh.json"
    fresh_rec.write_text(
        json.dumps({
            "id": "proc_fresh",
            "command": f"agy --model gemini-2.5-pro -p 'secret' --output-format json > {fresh_out}",
            "cwd": str(tmp_path / "repo-a"),
            "started_at": now - 25.0,
            "exit_code": 0,
            "output": "",
        }),
        encoding="utf-8",
    )
    os.utime(fresh_rec, (now - 10, now - 10))

    stale_rec = results_dir / "proc_stale.json"
    stale_rec.write_text(
        json.dumps({
            "id": "proc_stale",
            "command": f"agy --model gemini-2.5-pro -p 'secret' --output-format json > {stale_out}",
            "cwd": str(tmp_path / "repo-b"),
            "started_at": now - 20.0,
            "exit_code": 0,
            "output": "",
        }),
        encoding="utf-8",
    )
    os.utime(stale_rec, (now - 5, now - 5))

    collected = workers.collect_cli_workers(
        300, now=now, hermes_root=hermes_root, include_os_processes=False
    )
    by_id = {w["id"]: w for w in collected}
    assert by_id["proc_fresh"]["usage"]["total_tokens"] == 2300
    assert by_id["proc_fresh"]["elapsed_seconds"] == 12.0
    assert by_id["proc_stale"]["usage"] is None


def test_shared_redirect_only_attributes_usage_to_latest_receipt(tmp_path):
    now = 1_800_000_000.0
    hermes_root = tmp_path / "hermes"
    results_dir = hermes_root / "logs" / "process-results"
    results_dir.mkdir(parents=True)

    # Second run overwrote the shared scratch redirect file
    shared_out = tmp_path / "task.out.json"
    shared_out.write_text(
        json.dumps({
            "duration_seconds": 15.0,
            "num_turns": 4,
            "usage": {"input_tokens": 4000, "output_tokens": 500, "total_tokens": 4500},
        }),
        encoding="utf-8",
    )
    os.utime(shared_out, (now - 10.0, now - 10.0))

    first_rec = results_dir / "proc_attempt_1.json"
    first_rec.write_text(
        json.dumps({
            "id": "proc_attempt_1",
            "command": f"agy --model gemini-2.5-pro -p 'try 1' --output-format json > {shared_out} 2>&1",
            "cwd": str(tmp_path / "repo"),
            "started_at": now - 60.0,
            "exit_code": 1,
            "output": "",
        }),
        encoding="utf-8",
    )
    os.utime(first_rec, (now - 40.0, now - 40.0))

    second_rec = results_dir / "proc_attempt_2.json"
    second_rec.write_text(
        json.dumps({
            "id": "proc_attempt_2",
            "command": f"agy --model gemini-2.5-pro -p 'try 2' --output-format json > {shared_out} 2>&1",
            "cwd": str(tmp_path / "repo"),
            "started_at": now - 25.0,
            "exit_code": 0,
            "output": "",
        }),
        encoding="utf-8",
    )
    os.utime(second_rec, (now - 10.0, now - 10.0))

    collected = workers.collect_cli_workers(
        300, now=now, hermes_root=hermes_root, include_os_processes=False
    )
    by_id = {w["id"]: w for w in collected}
    assert by_id["proc_attempt_2"]["usage"]["total_tokens"] == 4500
    assert by_id["proc_attempt_2"]["elapsed_seconds"] == 15.0
    assert by_id["proc_attempt_1"]["usage"] is None
    assert by_id["proc_attempt_1"]["elapsed_seconds"] == 20.0


# ---------------------------------------------------------------------------
# Registry + /proc collection & parent-child PID deduplication
# ---------------------------------------------------------------------------


def _write_fake_proc(
    proc_root: Path,
    pid: int,
    *,
    ppid: int,
    cmdline: list[str],
    start_ticks: int,
    cwd: Path | None = None,
    comm: str = "worker",
) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "cmdline").write_bytes(b"\x00".join(arg.encode("utf-8") for arg in cmdline) + b"\x00")
    # /proc/<pid>/stat: fields 3..22 -> 19 fields after state(0), ppid(1), ..., starttime(19)
    rest = ["S", str(ppid)] + ["0"] * 17 + [str(start_ticks)]
    (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(rest) + "\n", encoding="utf-8")
    if cwd is not None:
        cwd.mkdir(parents=True, exist_ok=True)
        os.symlink(str(cwd), pdir / "cwd")


def test_collect_registry_and_proc_deduplicates_parent_child_pids(tmp_path, monkeypatch):
    btime = 1_799_990_000
    now = float(btime + 10_000)
    clk_tck = 100
    monkeypatch.setattr(os, "sysconf", lambda name: clk_tck if name == "SC_CLK_TCK" else 100)

    hermes_root = tmp_path / "hermes"
    hermes_root.mkdir()
    results_dir = hermes_root / "logs" / "process-results"
    results_dir.mkdir(parents=True)

    # Registry running worker uses our own PID (guaranteed alive under os.kill(pid, 0))
    live_shell_pid = os.getpid()
    (hermes_root / "processes.json").write_text(
        json.dumps([
            {
                "session_id": "proc_live_1",
                "command": "sh -c 'agy --mode accept-edits -p \"SECRET\"'",
                "pid": live_shell_pid,
                "pid_scope": "host",
                "cwd": str(tmp_path / "proj-reg"),
                "started_at": now - 30.0,
                "parent_session_id": "sess_parent",
            },
            {
                # Dead PID should be skipped
                "session_id": "proc_dead_1",
                "command": "codex -m o3 'dead'",
                "pid": 99999999,
                "pid_scope": "host",
                "cwd": str(tmp_path / "proj-dead"),
                "started_at": now - 40.0,
            },
        ]),
        encoding="utf-8",
    )

    # Completed result for same live ID must be skipped; another completed one included
    (results_dir / "proc_live_1.json").write_text(
        json.dumps({
            "id": "proc_live_1",
            "command": "agy -p 'still live'",
            "cwd": str(tmp_path / "proj-reg"),
            "started_at": now - 30.0,
            "exit_code": 0,
            "output": "",
        }),
        encoding="utf-8",
    )
    done_path = results_dir / "proc_done_1.json"
    done_path.write_text(
        json.dumps({
            "id": "proc_done_1",
            "command": "codex --model o3 --json 'done'",
            "cwd": str(tmp_path / "proj-done"),
            "started_at": now - 50.0,
            "exit_code": 1,
            "output": json.dumps({
                "type": "turn.completed",
                "usage": {"input_tokens": 500, "output_tokens": 100},
            }),
        }),
        encoding="utf-8",
    )
    os.utime(done_path, (now - 10, now - 10))

    # Fake /proc: child of live_shell_pid (must be deduped, and enriches model!) + standalone cursor-agent
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    (proc_root / "stat").write_text(f"cpu 0 0 0\nbtime {btime}\n", encoding="utf-8")

    _write_fake_proc(
        proc_root,
        live_shell_pid,
        ppid=1,
        cmdline=["sh", "-c", "agy --mode accept-edits"],
        start_ticks=(10_000 - 30) * clk_tck,
        comm="sh",
    )
    _write_fake_proc(
        proc_root,
        live_shell_pid + 50000,
        ppid=live_shell_pid,
        cmdline=["/usr/local/bin/agy", "--model", "gemini-2.5-pro", "--mode", "accept-edits", "-p", "SECRET"],
        start_ticks=(10_000 - 29) * clk_tck,
        cwd=tmp_path / "proj-reg",
        comm="agy",
    )
    _write_fake_proc(
        proc_root,
        424242,
        ppid=1,
        cmdline=["/usr/local/bin/cursor-agent", "--model", "claude-sonnet-4", "--print", "PRIVATE PROMPT"],
        start_ticks=(10_000 - 15) * clk_tck,
        cwd=tmp_path / "proj-cursor",
        comm="cursor-agent",
    )

    collected = workers.collect_cli_workers(
        300, now=now, hermes_root=hermes_root, proc_root=proc_root, include_os_processes=True
    )
    ids = [w["id"] for w in collected]
    assert ids == ["proc_live_1", "pid:424242", "proc_done_1"]

    # Enriched model from child /proc process without double counting
    reg_worker = collected[0]
    assert reg_worker["source"] == "registry"
    assert reg_worker["model"] == "gemini-2.5-pro"
    assert reg_worker["mode"] == "accept-edits"
    assert reg_worker["workdir_name"] == "proj-reg"

    # Standalone /proc process
    proc_worker = collected[1]
    assert proc_worker["source"] == "process"
    assert proc_worker["tool"] == "cursor"
    assert proc_worker["model"] == "claude-sonnet-4"
    assert proc_worker["workdir_name"] == "proj-cursor"
    assert proc_worker["started_at"] == now - 15.0
    assert proc_worker["elapsed_seconds"] == 15.0

    # Completed error worker
    done_worker = collected[2]
    assert done_worker["status"] == "error"
    assert done_worker["exit_code"] == 1
    assert done_worker["usage"]["total_tokens"] == 600

    # Privacy invariant: never leak prompts or raw commands
    serialized = json.dumps(collected)
    assert "SECRET" not in serialized
    assert "PRIVATE PROMPT" not in serialized


# ---------------------------------------------------------------------------
# api.build_snapshot & tools.fleet_status integration
# ---------------------------------------------------------------------------


def test_build_snapshot_and_fleet_status_surface_cli_workers(tmp_path, monkeypatch):
    db = sqlite3.connect(str(tmp_path / "requests.db"))
    make_example.seed(db)
    sample_workers = [
        {
            "id": "proc_active",
            "tool": "agy",
            "model": "gemini-2.5-pro",
            "mode": "accept-edits",
            "workdir": "/srv/work/demo",
            "workdir_name": "demo",
            "status": "running",
            "pid": 1234,
            "source": "registry",
            "profile": "default",
            "parent_session_id": None,
            "started_at": make_example.NOW - 12.0,
            "ended_at": None,
            "elapsed_seconds": 12.0,
            "exit_code": None,
            "num_turns": None,
            "usage": None,
        },
        {
            "id": "proc_finished",
            "tool": "codex",
            "model": "o3",
            "mode": "full-auto",
            "workdir": "/srv/work/demo",
            "workdir_name": "demo",
            "status": "completed",
            "pid": None,
            "source": "registry",
            "profile": "default",
            "parent_session_id": None,
            "started_at": make_example.NOW - 60.0,
            "ended_at": make_example.NOW - 20.0,
            "elapsed_seconds": 40.0,
            "exit_code": 0,
            "num_turns": 2,
            "usage": {
                "input_tokens": 5000,
                "output_tokens": 500,
                "thinking_tokens": None,
                "cache_read_tokens": 1000,
                "total_tokens": 5500,
            },
        },
    ]
    sample_quota = {
        "agy": {
            "plan": "Antigravity",
            "source": "agy /usage",
            "fetched_at": make_example.NOW,
            "windows": [
                {"label": "Gemini · 5h", "used_percent": 11.4, "reset_at": "2026-12-01T21:50:11Z"},
            ],
        }
    }
    try:
        snapshot = api.build_snapshot(
            300,
            servers=make_example.server_samples(),
            conn=db,
            now=make_example.NOW,
            cli_workers=sample_workers,
            cli_quota=sample_quota,
        )
    finally:
        db.close()

    assert snapshot["cli_workers"] == sample_workers
    assert snapshot["cli_quota"] == sample_quota
    assert snapshot["totals"]["cli_workers_running"] == 1

    monkeypatch.setattr(fd_tools, "_demo_mode", lambda: False)
    monkeypatch.setattr(fd_tools._api(), "build_snapshot", lambda **kwargs: snapshot)
    payload = json.loads(fd_tools.fleet_status(window="5m"))
    assert payload["cli_workers"] == sample_workers
    assert payload["cli_quota"] == sample_quota
    assert "lanes" in payload and "cloud" in payload and "routing" in payload


# ---------------------------------------------------------------------------
# agy /usage parsing & TTL-cached probe
# ---------------------------------------------------------------------------


def test_parse_agy_usage_output_noisy_prefix_ordering_and_epoch_zero():
    raw = (
        "jetski: warning: telemetry disabled\n"
        "loading usage...\n"
        + json.dumps({
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 0.9716,
                                    "reset_time": "2026-12-08T16:50:11Z",
                                },
                                {
                                    "id": "gemini-5h",
                                    "window": "5h",
                                    "remaining_fraction": 0.8865,
                                    "reset_time": "2026-12-01T21:50:11Z",
                                },
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {
                                    "id": "3p-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 1,
                                    "reset_time": "1970-01-01T00:00:00Z",
                                },
                                {
                                    "id": "3p-5h",
                                    "window": "5h",
                                    "remaining_fraction": 1,
                                    "reset_time": "1970-01-01T00:00:00Z",
                                },
                            ],
                        },
                    ]
                },
            },
        })
    )
    parsed = workers.parse_agy_usage_output(raw, fetched_at=1_800_000_000.0)
    assert parsed == {
        "plan": "Antigravity",
        "source": "agy /usage",
        "fetched_at": 1_800_000_000.0,
        "windows": [
            {"label": "Gemini · 5h", "used_percent": 11.4, "reset_at": "2026-12-01T21:50:11Z"},
            {"label": "Gemini · weekly", "used_percent": 2.8, "reset_at": "2026-12-08T16:50:11Z"},
            {"label": "Claude & GPT · 5h", "used_percent": 0.0, "reset_at": None},
            {"label": "Claude & GPT · weekly", "used_percent": 0.0, "reset_at": None},
        ],
    }


def test_probe_agy_usage_ttl_cache_and_error_fallback(monkeypatch):
    workers.clear_usage_cache()
    calls: list[list[str]] = []

    class FakeProc:
        def __init__(self, returncode: int, stdout: str):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = ""

    payload = json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-5h",
                                "window": "5h",
                                "remaining_fraction": 0.8865,
                                "reset_time": "2026-12-01T21:50:11Z",
                            },
                        ],
                    }
                ]
            },
        },
    })

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if len(calls) == 1:
            return FakeProc(0, payload)
        raise TimeoutError("simulated timeout")

    monkeypatch.setattr(workers.subprocess, "run", fake_run)

    t0 = 1_800_000_000.0
    first = workers.probe_agy_usage(ttl_seconds=60.0, now=t0, agy_bin="/fake/bin/agy")
    assert first is not None
    assert first["windows"][0]["used_percent"] == 11.4
    assert len(calls) == 1

    # Second call within TTL must hit cache without re-invoking subprocess
    second = workers.probe_agy_usage(ttl_seconds=60.0, now=t0 + 25.0, agy_bin="/fake/bin/agy")
    assert second == first
    assert len(calls) == 1

    # After TTL expires, probe fails -> keeps and returns last cached good value
    third = workers.probe_agy_usage(ttl_seconds=60.0, now=t0 + 65.0, agy_bin="/fake/bin/agy")
    assert third == first
    assert len(calls) == 2

    # collect_cli_quota respects enabled=False
    assert workers.collect_cli_quota(now=t0, enabled=False) == {}
    workers.clear_usage_cache()
