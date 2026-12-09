"""Tests for the stdlib-only lazy stdio MCP proxy (`watch-skill serve`).

Verifies four guarantees:
1. Cold discovery (initialize/tools/list/resources/list) caches a versioned
   manifest and subsequent sessions answer discovery + ping with ZERO worker
   spawns.
2. Only real work (`tools/call`, `resources/read`) spawns the worker, performing
   transparent initialize/initialized replay beforehand.
3. Idle worker reclamation terminates the child process ONLY when no tool calls
   are pending and neither `jobs.db` nor `live.db` has active work.
4. The proxy fast-path in `surfaces.cli.main` imports no heavy packages
   (`typer`, `fastmcp`, `pydantic`, `numpy`, `onnxruntime`).
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from watch_skill.surfaces.mcp import proxy as proxy_mod

# Tiny stdlib mock MCP worker that logs each spawn, checks the handshake order,
# echoes tool calls, or simulates crashes cleanly.
_FAKE_WORKER_SCRIPT = r"""
import json, pathlib, sys

log_path = pathlib.Path(sys.argv[1])
crash_on_call = len(sys.argv) > 2 and sys.argv[2] == "crash"

with log_path.open("a", encoding="utf-8") as fh:
    fh.write("spawn\n")

initialized = False
saw_notif = False
while True:
    raw = sys.stdin.readline()
    if not raw:
        break
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    msg_id = msg.get("id")
    if method == "initialize":
        initialized = True
        pv = (msg.get("params") or {}).get("protocolVersion", "2025-03-26")
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": pv,
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "watch-skill", "version": sys.argv[3] if len(sys.argv) > 3 else "test"},
            },
        }) + "\n")
        sys.stdout.flush()
    elif method == "notifications/initialized":
        saw_notif = True
    elif method == "tools/list":
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": [{"name": "list_videos", "description": "demo", "inputSchema": {"type": "object"}}]},
        }) + "\n")
        sys.stdout.flush()
    elif method == "resources/list":
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"resources": [{"name": "workspace", "uri": "ui://watch-skill/workspace"}]},
        }) + "\n")
        sys.stdout.flush()
    elif method == "logging/setLevel":
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {},
        }) + "\n")
        sys.stdout.flush()
    elif method == "tools/call":
        if crash_on_call:
            sys.exit(2)
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps({"initialized": initialized, "saw_notif": saw_notif, "tool": (msg.get("params") or {}).get("name")})}],
            },
        }) + "\n")
        sys.stdout.flush()
"""


def _read_responses(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_proxy_settings_respect_env_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_env = tmp_path / "global.env"
    global_env.write_text(
        f"WATCHSKILL_DATA_DIR={tmp_path / 'gdata'}\n"
        "WATCHSKILL_MCP_WORKER_IDLE_SECONDS=120\n",
        encoding="utf-8",
    )
    cwd_dir = tmp_path / "cwd"
    cwd_dir.mkdir()
    (cwd_dir / ".env").write_text(
        f"WATCHSKILL_DATA_DIR={tmp_path / 'cdata'}\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(cwd_dir)
    monkeypatch.setenv("WATCHSKILL_GLOBAL_ENV_FILE", str(global_env))
    monkeypatch.delenv("WATCHSKILL_DATA_DIR", raising=False)
    monkeypatch.delenv("WATCHSKILL_MCP_LAZY_WORKER", raising=False)
    monkeypatch.delenv("WATCHSKILL_MCP_PRELOAD_EMBEDDINGS", raising=False)
    monkeypatch.delenv("WATCHSKILL_MCP_WORKER_IDLE_SECONDS", raising=False)

    cfg = proxy_mod.load_proxy_settings()
    assert cfg["data_dir"] == tmp_path / "cdata"
    assert cfg["lazy_enabled"] is True
    assert cfg["idle_seconds"] == 120.0

    monkeypatch.setenv("WATCHSKILL_MCP_PRELOAD_EMBEDDINGS", "true")
    assert proxy_mod.load_proxy_settings()["lazy_enabled"] is False

    monkeypatch.setenv("WATCHSKILL_MCP_PRELOAD_EMBEDDINGS", "false")
    monkeypatch.setenv("WATCHSKILL_MCP_LAZY_WORKER", "false")
    assert proxy_mod.load_proxy_settings()["lazy_enabled"] is False


def test_proxy_discovery_uses_cached_manifest_without_spawning_worker(
    tmp_path: Path,
) -> None:
    worker_py = tmp_path / "fake_worker.py"
    worker_py.write_text(_FAKE_WORKER_SCRIPT, encoding="utf-8")
    spawn_log = tmp_path / "spawns.txt"
    data_dir = tmp_path / "data"
    worker_cmd = [sys.executable, str(worker_py), str(spawn_log), "ok", proxy_mod.__version__]

    # Run 1: no manifest yet -> worker spawns once and writes mcp-manifest.json.
    discovery_msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
    ]
    out1 = io.StringIO()
    p1 = proxy_mod.StdioMcpProxy(
        data_dir=data_dir,
        idle_seconds=0.0,
        worker_command=worker_cmd,
        stdin=io.StringIO("\n".join(json.dumps(m) for m in discovery_msgs) + "\n"),
        stdout=out1,
    )
    assert p1.run() == 0
    resps1 = {r["id"]: r for r in _read_responses(out1.getvalue())}
    assert resps1[2]["result"]["tools"][0]["name"] == "list_videos"
    assert (data_dir / "mcp-manifest.json").is_file()
    assert len(spawn_log.read_text(encoding="utf-8").splitlines()) == 1

    # Run 2: cached manifest handles initialize + tools/list + resources/list + ping with ZERO spawns.
    discovery_only = [
        {"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 12, "method": "resources/list"},
        {"jsonrpc": "2.0", "id": 13, "method": "ping"},
    ]
    out2 = io.StringIO()
    p2 = proxy_mod.StdioMcpProxy(
        data_dir=data_dir,
        idle_seconds=0.0,
        worker_command=worker_cmd,
        stdin=io.StringIO("\n".join(json.dumps(m) for m in discovery_only) + "\n"),
        stdout=out2,
    )
    assert p2.run() == 0
    resps2 = {r["id"]: r for r in _read_responses(out2.getvalue())}
    assert resps2[10]["result"]["protocolVersion"] == "2024-11-05"
    assert resps2[11]["result"]["tools"][0]["name"] == "list_videos"
    assert resps2[12]["result"]["resources"][0]["uri"] == "ui://watch-skill/workspace"
    assert resps2[13]["result"] == {}
    assert len(spawn_log.read_text(encoding="utf-8").splitlines()) == 1

    # Run 3: tools/call wakes the worker lazily, replays initialize + initialized, and succeeds.
    call_msgs = [
        *discovery_only,
        {"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "list_videos", "arguments": {}}},
    ]
    out3 = io.StringIO()
    p3 = proxy_mod.StdioMcpProxy(
        data_dir=data_dir,
        idle_seconds=0.0,
        worker_command=worker_cmd,
        stdin=io.StringIO("\n".join(json.dumps(m) for m in call_msgs) + "\n"),
        stdout=out3,
    )
    assert p3.run() == 0
    resps3 = {r["id"]: r for r in _read_responses(out3.getvalue())}
    payload = json.loads(resps3[14]["result"]["content"][0]["text"])
    assert payload == {"initialized": True, "saw_notif": True, "tool": "list_videos"}
    assert len(spawn_log.read_text(encoding="utf-8").splitlines()) == 2


def test_proxy_reap_respects_active_jobs(tmp_path: Path) -> None:
    worker_py = tmp_path / "fake_worker.py"
    worker_py.write_text(_FAKE_WORKER_SCRIPT, encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)

    # Seed active durable job; a stale v1.x live.db must NOT pin the worker alive.
    jobs_conn = sqlite3.connect(data_dir / "jobs.db")
    jobs_conn.execute("CREATE TABLE jobs (job_id TEXT PRIMARY KEY, state TEXT NOT NULL)")
    jobs_conn.execute("INSERT INTO jobs VALUES ('j1', 'running')")
    jobs_conn.commit()
    jobs_conn.close()

    live_conn = sqlite3.connect(data_dir / "live.db")
    live_conn.execute("CREATE TABLE live_sessions (session_id TEXT PRIMARY KEY, state TEXT NOT NULL)")
    live_conn.execute("INSERT INTO live_sessions VALUES ('s1', 'running')")
    live_conn.commit()
    live_conn.close()

    proxy = proxy_mod.StdioMcpProxy(
        data_dir=data_dir,
        idle_seconds=5.0,
        worker_command=[sys.executable, str(worker_py), str(tmp_path / "spawns.txt"), "ok"],
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
    )
    try:
        proxy._handle_client_message({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "list_videos", "arguments": {}},
        })
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and proxy._pending_client_ids:
            time.sleep(0.02)
        assert not proxy._pending_client_ids
        assert proxy._worker is not None

        far_future = time.monotonic() + 100.0
        # Active job blocks reaper.
        assert proxy.maybe_reap_idle(now=far_future) is False
        assert proxy._worker is not None

        # Clearing jobs lets the worker reap even if a legacy live.db sits on disk.
        jobs_conn = sqlite3.connect(data_dir / "jobs.db")
        jobs_conn.execute("UPDATE jobs SET state = 'succeeded'")
        jobs_conn.commit()
        jobs_conn.close()
        assert proxy.maybe_reap_idle(now=far_future) is True
        assert proxy._worker is None
    finally:
        proxy._stop_worker()


def test_proxy_reports_error_when_worker_crashes_mid_call(tmp_path: Path) -> None:
    import queue
    import threading

    worker_py = tmp_path / "fake_worker.py"
    worker_py.write_text(_FAKE_WORKER_SCRIPT, encoding="utf-8")

    # Simulate an interactive client that keeps stdin open while awaiting its reply.
    in_queue: queue.Queue[str] = queue.Queue()
    out_queue: queue.Queue[dict] = queue.Queue()

    class _QueueStdin:
        def readline(self) -> str:
            return in_queue.get()

    class _QueueStdout:
        def write(self, text: str) -> int:
            for line in text.splitlines():
                if line.strip():
                    out_queue.put(json.loads(line))
            return len(text)

        def flush(self) -> None:
            pass

    proxy = proxy_mod.StdioMcpProxy(
        data_dir=tmp_path / "data",
        idle_seconds=0.0,
        worker_command=[sys.executable, str(worker_py), str(tmp_path / "spawns.txt"), "crash"],
        stdin=_QueueStdin(),
        stdout=_QueueStdout(),
    )
    runner = threading.Thread(target=proxy.run, daemon=True)
    runner.start()
    try:
        in_queue.put(json.dumps({
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "list_videos", "arguments": {}},
        }) + "\n")
        resp = out_queue.get(timeout=10.0)
        assert resp["id"] == 99
        assert resp["error"]["code"] == -32603
    finally:
        in_queue.put("")
        runner.join(timeout=5.0)


def test_cli_serve_proxy_fastpath_skips_heavy_imports(tmp_path: Path) -> None:
    """Running `watch_skill.surfaces.cli.main serve` must NOT import typer,
    rich, fastmcp, pydantic, numpy, or onnxruntime while the proxy sits idle."""
    probe = """
import sys
sys.argv = ["watch-skill", "serve"]
import watch_skill.surfaces.mcp.proxy as p
orig = p.run_stdio_proxy_if_enabled
loaded = []
def spy():
    loaded.extend(sorted(sys.modules.keys()))
    return True, 0
p.run_stdio_proxy_if_enabled = spy
import runpy
try:
    runpy.run_module("watch_skill.surfaces.cli.main", run_name="__main__")
except SystemExit:
    pass
heavy = {"typer", "rich", "fastmcp", "mcp", "pydantic", "numpy", "onnxruntime", "fastembed", "cv2"}
found = sorted(heavy & set(loaded))
print("HEAVY=" + json.dumps(found) if "json" in sys.modules else "HEAVY=" + str(found))
assert not found, f"heavy modules imported on idle serve fast-path: {found}"
"""
    env = dict(os.environ, PYTHONUTF8="1", WATCHSKILL_DATA_DIR=str(tmp_path))
    result = subprocess.run(
        [sys.executable, "-c", "import json\n" + probe],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0, f"stderr={result.stderr}\nstdout={result.stdout}"
    assert "HEAVY=[]" in result.stdout


def test_proxy_client_probes_do_not_spawn_worker_once_manifest_cached(
    tmp_path: Path,
) -> None:
    """Startup probes (`server/discover`, `logging/setLevel` request,
    unsupported `completion/complete`, or newer `protocolVersion`) must never
    wake the heavy worker once `mcp-manifest.json` is cached."""
    worker_py = tmp_path / "fake_worker.py"
    worker_py.write_text(_FAKE_WORKER_SCRIPT, encoding="utf-8")
    spawn_log = tmp_path / "spawns.txt"
    data_dir = tmp_path / "data"
    worker_cmd = [sys.executable, str(worker_py), str(spawn_log), "ok", proxy_mod.__version__]

    # Run 1: cold start with only initialize + tools/list + server/discover (no resources/list).
    out1 = io.StringIO()
    p1 = proxy_mod.StdioMcpProxy(
        data_dir=data_dir,
        idle_seconds=0.0,
        worker_command=worker_cmd,
        stdin=io.StringIO(
            "\n".join([
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "server/discover", "params": {"_meta": {"io.modelcontextprotocol/ui": {}}}}),
            ])
            + "\n"
        ),
        stdout=out1,
    )
    assert p1.run() == 0
    assert len(spawn_log.read_text(encoding="utf-8").splitlines()) == 1
    assert p1._manifest_ready_for_idle_fastpath() is True
    assert p1._served_active_call is False

    # Run 2: second IDE launch with future protocolVersion + startup probes -> ZERO worker spawns.
    probe_msgs = [
        {"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {"protocolVersion": "2026-01-20", "capabilities": {}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 11, "method": "logging/setLevel", "params": {"level": "info"}},
        {"jsonrpc": "2.0", "id": 12, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 13, "method": "server/discover", "params": {"_meta": {"io.modelcontextprotocol/ui": {}}}},
        {"jsonrpc": "2.0", "id": 14, "method": "completion/complete", "params": {"ref": {"type": "ref/resource", "uri": "ui://watch-skill/workspace"}, "argument": {"name": "x", "value": ""}}},
    ]
    out2 = io.StringIO()
    p2 = proxy_mod.StdioMcpProxy(
        data_dir=data_dir,
        idle_seconds=0.0,
        worker_command=worker_cmd,
        stdin=io.StringIO("\n".join(json.dumps(m) for m in probe_msgs) + "\n"),
        stdout=out2,
    )
    assert p2.run() == 0
    assert len(spawn_log.read_text(encoding="utf-8").splitlines()) == 1
    resps2 = {r["id"]: r for r in _read_responses(out2.getvalue())}
    assert resps2[10]["result"]["protocolVersion"] == "2025-11-25"
    assert resps2[11]["result"] == {}
    assert resps2[12]["result"]["tools"][0]["name"] == "list_videos"
    assert resps2[13]["error"]["code"] == -32602
    assert resps2[14]["error"]["code"] == -32601

    # Run 3: cached logging/setLevel request is replayed silently on real wake, with no leaked internal ID.
    out3 = io.StringIO()
    p3 = proxy_mod.StdioMcpProxy(
        data_dir=data_dir,
        idle_seconds=0.0,
        worker_command=worker_cmd,
        stdin=io.StringIO(
            "\n".join([
                json.dumps({"jsonrpc": "2.0", "id": 20, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 21, "method": "logging/setLevel", "params": {"level": "debug"}}),
                json.dumps({"jsonrpc": "2.0", "id": 22, "method": "tools/call", "params": {"name": "list_videos", "arguments": {}}}),
            ])
            + "\n"
        ),
        stdout=out3,
    )
    assert p3.run() == 0
    assert len(spawn_log.read_text(encoding="utf-8").splitlines()) == 2
    resps3 = _read_responses(out3.getvalue())
    assert [r["id"] for r in resps3] == [20, 21, 22]
    assert json.loads(resps3[2]["result"]["content"][0]["text"])["tool"] == "list_videos"


def test_proxy_fast_idle_reap_without_resources_list(tmp_path: Path) -> None:
    """Clients that only discover tools (without `resources/list`) must still
    trigger the 15s manifest-capture fast reap instead of idling for 300s."""
    worker_py = tmp_path / "fake_worker.py"
    worker_py.write_text(_FAKE_WORKER_SCRIPT, encoding="utf-8")
    proxy = proxy_mod.StdioMcpProxy(
        data_dir=tmp_path / "data",
        idle_seconds=300.0,
        worker_command=[sys.executable, str(worker_py), str(tmp_path / "spawns.txt"), "ok"],
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
    )
    try:
        proxy._handle_client_message({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {}},
        })
        proxy._handle_client_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
        proxy._handle_client_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and proxy._pending_client_ids:
            time.sleep(0.02)
        assert not proxy._pending_client_ids
        assert proxy._worker is not None

        past_fast_idle = proxy._last_activity + proxy_mod._MANIFEST_CAPTURE_IDLE_SECONDS + 1.0
        assert proxy.maybe_reap_idle(now=past_fast_idle) is True
        assert proxy._worker is None
    finally:
        proxy._stop_worker()


def test_proxy_invalidates_stale_v1514_manifest_and_schema_fingerprint(tmp_path: Path) -> None:
    """Version changes, schema fingerprint drift, and legacy tools must invalidate cache."""
    from watch_skill import __version__

    worker_py = tmp_path / "fake_worker.py"
    worker_py.write_text(_FAKE_WORKER_SCRIPT, encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    worker_cmd = [sys.executable, str(worker_py), str(tmp_path / "spawns.txt"), "ok"]

    # 1. Stale v1.5.14 manifest carrying pruned workspace/loop tools is ignored.
    stale_v15 = {
        "version": "1.5.14",
        "initialize_result": {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "watch-skill", "version": "1.5.14"}},
        "tools_list": {"tools": [{"name": "loop_start"}, {"name": "watch_workspace"}]},
        "resources_list": {"resources": [{"uri": "ui://watch-skill/workspace"}]},
    }
    (data_dir / "mcp-manifest.json").write_text(json.dumps(stale_v15), encoding="utf-8")
    loaded_old = proxy_mod._load_manifest(
        data_dir, expected_fingerprint=proxy_mod.compute_schema_fingerprint(worker_cmd)
    )
    assert "tools_list" not in loaded_old

    # 2. Same version, mismatched schema fingerprint is invalidated.
    fp = proxy_mod.compute_schema_fingerprint(worker_cmd)
    drifted = {
        "version": __version__,
        "schema_fingerprint": "0000000000000000",
        "initialize_result": {"protocolVersion": "2025-11-25"},
        "tools_list": {"tools": [{"name": "list_videos"}]},
    }
    (data_dir / "mcp-manifest.json").write_text(json.dumps(drifted), encoding="utf-8")
    assert "tools_list" not in proxy_mod._load_manifest(data_dir, expected_fingerprint=fp)

    # 3. Default-worker guard rejects legacy tool names even if version+fingerprint match.
    forged = {
        "version": __version__,
        "schema_fingerprint": fp,
        "initialize_result": {"protocolVersion": "2025-11-25"},
        "tools_list": {"tools": [{"name": "watch_video"}, {"name": "loop_start"}]},
    }
    (data_dir / "mcp-manifest.json").write_text(json.dumps(forged), encoding="utf-8")
    assert "tools_list" not in proxy_mod._load_manifest(
        data_dir, expected_fingerprint=fp, enforce_contract_guard=True
    )

    # 4. End-to-end: proxy overwrites stale v1.5.14 manifest on fresh worker discovery.
    (data_dir / "mcp-manifest.json").write_text(json.dumps(stale_v15), encoding="utf-8")
    out = io.StringIO()
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    proxy = proxy_mod.StdioMcpProxy(
        data_dir=data_dir,
        idle_seconds=0.0,
        worker_command=worker_cmd,
        stdin=io.StringIO("\n".join(json.dumps(m) for m in msgs) + "\n"),
        stdout=out,
    )
    assert proxy.run() == 0
    resps = {r["id"]: r for r in _read_responses(out.getvalue())}
    assert [t["name"] for t in resps[2]["result"]["tools"]] == ["list_videos"]
    saved = json.loads((data_dir / "mcp-manifest.json").read_text(encoding="utf-8"))
    assert saved["schema_fingerprint"] == fp
