"""Stdlib-only lazy stdio proxy for ``watch-skill serve``.

Handles MCP startup discovery (``initialize``, ``tools/list``,
``resources/list``, ``prompts/list``) and ``ping`` directly from a versioned
on-disk manifest cache so an idle IDE connection keeps memory near baseline
(~5-15 MB) with no Typer, FastMCP, NumPy, or ONNX modules loaded.

The real ``watch-skill serve --direct`` worker is spawned only on the first
tool call or resource read (or once per version when the manifest cache does not
exist yet) and is shut down once idle with no active tool calls or durable jobs.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from watch_skill import __version__

_PROXY_INIT_ID = "__ws_proxy_init__"
_PROXY_LOG_ID = "__ws_proxy_log__"
_DEFAULT_IDLE_SECONDS = 300.0
_MANIFEST_CAPTURE_IDLE_SECONDS = 15.0
_LATEST_PROTOCOL_VERSION = "2025-11-25"
_SUPPORTED_PROTOCOL_VERSIONS = frozenset({
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    _LATEST_PROTOCOL_VERSION,
})
_VALID_LOG_LEVELS = frozenset({
    "debug",
    "info",
    "notice",
    "warning",
    "error",
    "critical",
    "alert",
    "emergency",
})
# Exact set of JSON-RPC request methods modeled by MCP SDK's ClientRequest.
# Non-standard discovery/probe methods (e.g. `server/discover`) always fail
# FastMCP validation with -32602 and must never wake the worker once cached.
_MCP_CLIENT_REQUEST_METHODS = frozenset({
    "ping",
    "initialize",
    "completion/complete",
    "logging/setLevel",
    "prompts/get",
    "prompts/list",
    "resources/list",
    "resources/templates/list",
    "resources/read",
    "resources/subscribe",
    "resources/unsubscribe",
    "tools/call",
    "tools/list",
    "tasks/get",
    "tasks/result",
    "tasks/list",
    "tasks/cancel",
})
_FALSEY = frozenset({"0", "false", "no", "off"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _parse_env_file(path: Path) -> dict[str, str]:
    """Read KEY=VALUE pairs from a dotenv file without third-party imports."""
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def load_proxy_settings() -> dict[str, Any]:
    """Resolve proxy settings matching ``watch_skill.config`` precedence."""
    global_env = os.environ.get("WATCHSKILL_GLOBAL_ENV_FILE")
    global_path = Path(global_env) if global_env else Path.home() / ".watch-skill" / ".env"

    merged: dict[str, str] = {}
    merged.update(_parse_env_file(global_path))
    merged.update(_parse_env_file(Path.cwd() / ".env"))
    for key in (
        "WATCHSKILL_DATA_DIR",
        "WATCHSKILL_MCP_LAZY_WORKER",
        "WATCHSKILL_MCP_PRELOAD_EMBEDDINGS",
        "WATCHSKILL_MCP_WORKER_IDLE_SECONDS",
        "WATCHSKILL_MODEL_IDLE_UNLOAD_SECONDS",
    ):
        if key in os.environ:
            merged[key] = os.environ[key]

    data_dir = (
        Path(merged["WATCHSKILL_DATA_DIR"])
        if merged.get("WATCHSKILL_DATA_DIR")
        else Path.home() / ".watch-skill"
    )
    preload = merged.get("WATCHSKILL_MCP_PRELOAD_EMBEDDINGS", "").strip().lower() in _TRUTHY
    lazy_raw = merged.get("WATCHSKILL_MCP_LAZY_WORKER", "").strip().lower()
    lazy_enabled = not preload and lazy_raw not in _FALSEY

    idle_raw = (
        merged.get("WATCHSKILL_MCP_WORKER_IDLE_SECONDS")
        or merged.get("WATCHSKILL_MODEL_IDLE_UNLOAD_SECONDS")
        or ""
    ).strip()
    try:
        idle_seconds = max(0.0, float(idle_raw)) if idle_raw else _DEFAULT_IDLE_SECONDS
    except ValueError:
        idle_seconds = _DEFAULT_IDLE_SECONDS

    return {
        "data_dir": data_dir,
        "lazy_enabled": lazy_enabled,
        "idle_seconds": idle_seconds,
    }


def _manifest_path(data_dir: Path) -> Path:
    return data_dir / "mcp-manifest.json"


_LEGACY_REMOVED_TOOLS = frozenset({
    "capture",
    "loop_start",
    "loop_iterate",
    "loop_status",
    "loop_video_gen",
    "loop_game",
    "loop_monitor",
    "verify_contract",
    "get_evidence",
    "start_live_watch",
    "observe_live",
    "ask_live",
    "aligned_evidence",
    "fused_timeline",
    "get_live_status",
    "stop_live_watch",
    "capture_capabilities",
    "watch_workspace",
    "workspace_snapshot",
    "workspace_delta",
})


def compute_schema_fingerprint(worker_command: list[str] | None = None) -> str:
    """Compute a stdlib-only fingerprint for the current MCP server contract.

    Incorporates package version, the worker server module bytes (or frozen binary
    stat), and any overridden worker command so stale v1.x manifests or edited
    tool schemas are invalidated without importing FastMCP/Typer at proxy startup.
    """
    hasher = hashlib.sha256()
    hasher.update(__version__.encode("utf-8"))
    hasher.update(b"|")
    if worker_command is None or worker_command == _default_worker_command():
        server_path = Path(__file__).with_name("server.py")
        if server_path.is_file():
            try:
                hasher.update(server_path.read_bytes())
            except OSError:
                hasher.update(str(server_path).encode("utf-8"))
        elif getattr(sys, "frozen", False):
            exe = Path(sys.executable)
            try:
                st = exe.stat()
                hasher.update(f"{exe}:{st.st_size}:{st.st_mtime_ns}".encode())
            except OSError:
                hasher.update(sys.executable.encode("utf-8"))
    else:
        hasher.update(json.dumps(worker_command, ensure_ascii=False).encode("utf-8"))
    return hasher.hexdigest()[:16]


def _has_stale_legacy_contract(data: dict[str, Any]) -> bool:
    tools_list = data.get("tools_list")
    if isinstance(tools_list, dict):
        tools = tools_list.get("tools")
        if isinstance(tools, list):
            for entry in tools:
                if isinstance(entry, dict) and entry.get("name") in _LEGACY_REMOVED_TOOLS:
                    return True
    resources_list = data.get("resources_list")
    if isinstance(resources_list, dict):
        resources = resources_list.get("resources")
        if isinstance(resources, list):
            for entry in resources:
                if isinstance(entry, dict) and entry.get("uri") == "ui://watch-skill/workspace":
                    return True
    return False


def _load_manifest(
    data_dir: Path,
    *,
    expected_fingerprint: str | None = None,
    enforce_contract_guard: bool = True,
) -> dict[str, Any]:
    fp = expected_fingerprint or compute_schema_fingerprint()
    empty = {"version": __version__, "schema_fingerprint": fp}
    path = _manifest_path(data_dir)
    if not path.is_file():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if (
        not isinstance(data, dict)
        or data.get("version") != __version__
        or data.get("schema_fingerprint") != fp
    ):
        return empty
    if enforce_contract_guard and _has_stale_legacy_contract(data):
        return empty
    return data


def _save_manifest(data_dir: Path, manifest: dict[str, Any]) -> None:
    path = _manifest_path(data_dir)
    tmp = data_dir / f"mcp-manifest.{os.getpid()}.tmp"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _sqlite_has_row(db_path: Path, query: str) -> bool:
    if not db_path.is_file():
        return False
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        return conn.execute(query).fetchone() is not None
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        return True
    except sqlite3.Error:
        return True
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _has_active_background_work(data_dir: Path) -> bool:
    """Return True if durable jobs must keep the worker alive."""
    if _sqlite_has_row(
        data_dir / "jobs.db",
        "SELECT 1 FROM jobs WHERE state IN ('queued', 'running', 'cancelling') LIMIT 1",
    ):
        return True
    return False


def _default_worker_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "serve", "--direct"]
    return [sys.executable, "-m", "watch_skill.surfaces.cli.main", "serve", "--direct"]


@dataclass
class _WorkerHandle:
    proc: subprocess.Popen[str]
    expected_shutdown: threading.Event = field(default_factory=threading.Event)
    reader: threading.Thread | None = None


class StdioMcpProxy:
    """Minimal JSON-RPC 2.0 stdio proxy fronting a lazy Watch Skill worker."""

    def __init__(
        self,
        *,
        data_dir: Path,
        idle_seconds: float = _DEFAULT_IDLE_SECONDS,
        worker_command: list[str] | None = None,
        stdin: Any = None,
        stdout: Any = None,
    ) -> None:
        self._data_dir = data_dir
        self._idle_seconds = idle_seconds
        self._worker_command = worker_command or _default_worker_command()
        self._stdin = sys.stdin if stdin is None else stdin
        self._stdout = sys.stdout if stdout is None else stdout

        self._lock = threading.RLock()
        self._stdout_lock = threading.Lock()
        self._worker: _WorkerHandle | None = None
        self._custom_worker = worker_command is not None and worker_command != _default_worker_command()
        self._fingerprint = compute_schema_fingerprint(self._worker_command)
        self._pending_client_ids: set[int | str] = set()
        self._pending_server_ids: set[int | str] = set()
        self._capture_targets: dict[int | str, str] = {}

        self._client_init_params: dict[str, Any] = {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "watch-skill-proxy", "version": __version__},
        }
        self._initialized_notif: dict[str, Any] | None = None
        self._logging_req: dict[str, Any] | None = None
        self._logging_as_request = False
        self._served_active_call = False
        self._last_activity = time.monotonic()

        self._manifest = _load_manifest(
            self._data_dir,
            expected_fingerprint=self._fingerprint,
            enforce_contract_guard=not self._custom_worker,
        )

    def _write_client(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._stdout_lock:
            self._stdout.write(line)
            self._stdout.flush()

    def _send_worker_line(self, handle: _WorkerHandle, payload: dict[str, Any]) -> None:
        assert handle.proc.stdin is not None
        handle.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        handle.proc.stdin.flush()

    def _spawn_worker_proc(self) -> subprocess.Popen[str]:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["WATCHSKILL_MCP_DIRECT"] = "1"
        kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": None,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "env": env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.Popen(self._worker_command, **kwargs)

    def _send_internal_request_locked(
        self,
        handle: _WorkerHandle,
        req_id: str,
        payload: dict[str, Any],
        label: str,
    ) -> dict[str, Any]:
        """Send an internal JSON-RPC request and drain stdout until its reply arrives."""
        self._send_worker_line(handle, payload)
        assert handle.proc.stdout is not None
        while True:
            raw = handle.proc.stdout.readline()
            if not raw:
                raise RuntimeError(f"MCP worker exited before completing {label}")
            raw_stripped = raw.strip()
            if not raw_stripped:
                continue
            try:
                msg = json.loads(raw_stripped)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == req_id:
                return msg
            self._write_client(msg)

    def _handshake_worker_locked(self, handle: _WorkerHandle) -> None:
        """Perform background MCP initialize + notifications/initialized on wake."""
        init_req = {
            "jsonrpc": "2.0",
            "id": _PROXY_INIT_ID,
            "method": "initialize",
            "params": self._client_init_params,
        }
        init_resp = self._send_internal_request_locked(
            handle,
            _PROXY_INIT_ID,
            init_req,
            "initialize",
        )
        if isinstance(init_resp.get("result"), dict):
            self._record_manifest("initialize", init_resp["result"])

        init_notif = (
            self._initialized_notif
            if self._initialized_notif is not None
            else {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        self._send_worker_line(handle, init_notif)
        if self._logging_req is not None:
            if self._logging_as_request:
                replay = dict(self._logging_req)
                replay["id"] = _PROXY_LOG_ID
                self._send_internal_request_locked(
                    handle,
                    _PROXY_LOG_ID,
                    replay,
                    "logging/setLevel",
                )
            else:
                self._send_worker_line(handle, self._logging_req)

    def _ensure_worker_locked(self, *, send_init: bool = True) -> _WorkerHandle:
        if self._worker is not None and self._worker.proc.poll() is None:
            return self._worker
        if self._worker is not None:
            self._worker = None

        proc = self._spawn_worker_proc()
        handle = _WorkerHandle(proc=proc)
        try:
            if send_init:
                self._handshake_worker_locked(handle)
        except Exception:
            self._terminate_handle(handle)
            raise

        reader = threading.Thread(
            target=self._worker_reader_loop,
            args=(handle,),
            name="ws-mcp-proxy-reader",
            daemon=True,
        )
        handle.reader = reader
        self._worker = handle
        self._last_activity = time.monotonic()
        reader.start()
        return handle

    def _terminate_handle(self, handle: _WorkerHandle) -> None:
        handle.expected_shutdown.set()
        proc = handle.proc
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)

    def _stop_worker(self) -> bool:
        with self._lock:
            handle = self._worker
            if handle is None:
                return False
            self._worker = None
            handle.expected_shutdown.set()
        self._terminate_handle(handle)
        if handle.reader is not None and handle.reader is not threading.current_thread():
            handle.reader.join(timeout=2.0)
        return True

    def _record_manifest(self, method: str, result: dict[str, Any]) -> None:
        key_map = {
            "initialize": "initialize_result",
            "tools/list": "tools_list",
            "resources/list": "resources_list",
            "resources/templates/list": "resource_templates_list",
            "prompts/list": "prompts_list",
        }
        key = key_map.get(method)
        if key is None:
            return
        existing = self._manifest.get(key)
        same_version = (
            self._manifest.get("version") == __version__
            and self._manifest.get("schema_fingerprint") == self._fingerprint
        )
        # Different IDEs negotiate different supported protocolVersion strings
        # (e.g. 2025-11-25 vs 2025-06-18); avoid rewriting the manifest for that alone.
        if (
            key == "initialize_result"
            and same_version
            and isinstance(existing, dict)
            and existing.get("protocolVersion") in _SUPPORTED_PROTOCOL_VERSIONS
            and result.get("protocolVersion") in _SUPPORTED_PROTOCOL_VERSIONS
            and {k: v for k, v in existing.items() if k != "protocolVersion"}
            == {k: v for k, v in result.items() if k != "protocolVersion"}
        ):
            return
        changed = existing != result or not same_version
        self._manifest["version"] = __version__
        self._manifest["schema_fingerprint"] = self._fingerprint
        self._manifest[key] = result
        if changed:
            _save_manifest(self._data_dir, self._manifest)

    def _manifest_ready_for_idle_fastpath(self) -> bool:
        return all(
            k in self._manifest
            for k in ("initialize_result", "tools_list")
        )

    def _worker_reader_loop(self, handle: _WorkerHandle) -> None:
        assert handle.proc.stdout is not None
        while True:
            raw = handle.proc.stdout.readline()
            if not raw:
                break
            text = raw.strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except ValueError:
                continue

            if isinstance(msg, dict):
                self._handle_worker_message(msg)
            with self._stdout_lock:
                self._stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
                self._stdout.flush()

        # Worker pipe closed: fail any requests that were still in flight on crash.
        aborted_ids: list[int | str] = []
        with self._lock:
            if self._worker is handle:
                self._worker = None
            if not handle.expected_shutdown.is_set() and self._pending_client_ids:
                aborted_ids = list(self._pending_client_ids)
                self._pending_client_ids.clear()
                self._capture_targets.clear()
            self._pending_server_ids.clear()

        for req_id in aborted_ids:
            self._write_client({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32603,
                    "message": "Watch Skill MCP worker exited unexpectedly",
                },
            })

    def _handle_worker_message(self, msg: dict[str, Any]) -> None:
        msg_id = msg.get("id")
        has_id = "id" in msg and msg_id is not None
        if "method" in msg and has_id:
            with self._lock:
                self._pending_server_ids.add(msg_id)
                self._last_activity = time.monotonic()
            return
        if not has_id:
            with self._lock:
                self._last_activity = time.monotonic()
            return
        with self._lock:
            self._pending_client_ids.discard(msg_id)
            self._last_activity = time.monotonic()
            capture_method = self._capture_targets.pop(msg_id, None)
        if capture_method and isinstance(msg.get("result"), dict):
            self._record_manifest(capture_method, msg["result"])

    def _forward_to_worker(
        self,
        msg: dict[str, Any] | list[Any],
        *,
        send_init: bool = True,
        capture_method: str | None = None,
        active_call: bool = False,
    ) -> None:
        with self._lock:
            if active_call:
                self._served_active_call = True
            self._last_activity = time.monotonic()
            handle = self._ensure_worker_locked(send_init=send_init)
            if isinstance(msg, dict) and "id" in msg and msg["id"] is not None:
                req_id = msg["id"]
                self._pending_client_ids.add(req_id)
                if capture_method:
                    self._capture_targets[req_id] = capture_method
            try:
                self._send_worker_line(handle, msg)  # type: ignore[arg-type]
            except OSError:
                if isinstance(msg, dict) and "id" in msg and msg["id"] is not None:
                    self._pending_client_ids.discard(msg["id"])
                    self._capture_targets.pop(msg["id"], None)
                raise

    def _try_cached_discovery(self, msg: dict[str, Any]) -> bool:
        method = msg.get("method")
        msg_id = msg.get("id")
        if msg_id is None:
            return False

        if method == "ping":
            self._write_client({"jsonrpc": "2.0", "id": msg_id, "result": {}})
            return True

        with self._lock:
            if (
                method not in _MCP_CLIENT_REQUEST_METHODS
                and self._manifest_ready_for_idle_fastpath()
            ):
                self._write_client({
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {
                        "code": -32602,
                        "message": "Invalid request parameters",
                        "data": "",
                    },
                })
                return True

            worker_running = self._worker is not None and self._worker.proc.poll() is None
            if worker_running:
                return False

            if method == "initialize":
                cached = self._manifest.get("initialize_result")
                if not isinstance(cached, dict):
                    return False
                params = msg.get("params") or {}
                client_pv = params.get("protocolVersion")
                result = dict(cached)
                if client_pv:
                    result["protocolVersion"] = (
                        client_pv
                        if client_pv in _SUPPORTED_PROTOCOL_VERSIONS
                        else _LATEST_PROTOCOL_VERSION
                    )
                self._write_client({"jsonrpc": "2.0", "id": msg_id, "result": result})
                return True

            if method == "logging/setLevel":
                params = msg.get("params")
                level = params.get("level") if isinstance(params, dict) else None
                if (
                    isinstance(self._manifest.get("initialize_result"), dict)
                    and isinstance(level, str)
                    and level in _VALID_LOG_LEVELS
                ):
                    self._logging_req = {
                        "jsonrpc": "2.0",
                        "method": "logging/setLevel",
                        "params": dict(params),
                    }
                    self._logging_as_request = True
                    self._write_client({"jsonrpc": "2.0", "id": msg_id, "result": {}})
                    return True
                return False

            if method == "completion/complete":
                cached_init = self._manifest.get("initialize_result")
                if isinstance(cached_init, dict):
                    caps = cached_init.get("capabilities") or {}
                    if not (isinstance(caps, dict) and caps.get("completions")):
                        self._write_client({
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "error": {
                                "code": -32601,
                                "message": "Method not found",
                            },
                        })
                        return True
                return False

            discovery_keys = {
                "tools/list": "tools_list",
                "resources/list": "resources_list",
                "resources/templates/list": "resource_templates_list",
                "prompts/list": "prompts_list",
            }
            key = discovery_keys.get(str(method))
            if key is None:
                return False
            params = msg.get("params") or {}
            if params.get("cursor"):
                return False
            cached = self._manifest.get(key)
            if not isinstance(cached, dict):
                return False
            self._write_client({"jsonrpc": "2.0", "id": msg_id, "result": cached})
            return True

    def _handle_client_message(self, msg: Any) -> None:
        if isinstance(msg, list):
            try:
                self._forward_to_worker(msg, active_call=True)
            except Exception as exc:
                print(f"[watch-skill] proxy batch forward failed: {exc}", file=sys.stderr)
            return

        if not isinstance(msg, dict):
            return

        method = msg.get("method")
        msg_id = msg.get("id")
        has_id = "id" in msg and msg_id is not None

        # Response to a server->client request.
        if method is None and has_id:
            with self._lock:
                self._pending_server_ids.discard(msg_id)
                handle = self._worker
                if handle is not None and handle.proc.poll() is None:
                    self._last_activity = time.monotonic()
                    try:
                        self._send_worker_line(handle, msg)
                    except OSError:
                        pass
            return

        # Notifications have no id.
        if not has_id:
            if method == "notifications/initialized":
                self._initialized_notif = msg
            elif method == "logging/setLevel":
                self._logging_req = msg
                self._logging_as_request = False
            with self._lock:
                handle = self._worker
                if handle is not None and handle.proc.poll() is None:
                    self._last_activity = time.monotonic()
                    try:
                        self._send_worker_line(handle, msg)
                    except OSError:
                        pass
            return

        if method == "initialize":
            params = msg.get("params")
            if isinstance(params, dict):
                self._client_init_params = params

        if self._try_cached_discovery(msg):
            return

        try:
            if method == "initialize":
                self._forward_to_worker(msg, send_init=False, capture_method="initialize")
            elif method in (
                "tools/list",
                "resources/list",
                "resources/templates/list",
                "prompts/list",
            ):
                self._forward_to_worker(msg, capture_method=str(method))
            else:
                is_active = method not in {"logging/setLevel", "completion/complete"} and (
                    method in _MCP_CLIENT_REQUEST_METHODS
                )
                self._forward_to_worker(msg, active_call=is_active)
        except Exception as exc:
            self._write_client({
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {
                    "code": -32603,
                    "message": f"Watch Skill MCP worker unavailable: {exc}",
                },
            })

    def maybe_reap_idle(self, now: float | None = None) -> bool:
        """Stop the worker if idle past threshold and no work is in flight."""
        if self._idle_seconds <= 0:
            return False
        stamp = time.monotonic() if now is None else now
        handle_to_stop: _WorkerHandle | None = None
        with self._lock:
            handle = self._worker
            if handle is None:
                return False
            if handle.proc.poll() is not None:
                self._worker = None
                return False
            if self._pending_client_ids or self._pending_server_ids:
                return False
            threshold = (
                min(self._idle_seconds, _MANIFEST_CAPTURE_IDLE_SECONDS)
                if not self._served_active_call and self._manifest_ready_for_idle_fastpath()
                else self._idle_seconds
            )
            if stamp - self._last_activity < threshold:
                return False
            if _has_active_background_work(self._data_dir):
                return False
            self._worker = None
            handle.expected_shutdown.set()
            handle_to_stop = handle
        self._terminate_handle(handle_to_stop)
        if (
            handle_to_stop.reader is not None
            and handle_to_stop.reader is not threading.current_thread()
        ):
            handle_to_stop.reader.join(timeout=2.0)
        return True

    def run(self) -> int:
        stop_event = threading.Event()

        def _reaper_loop() -> None:
            if self._idle_seconds <= 0:
                return
            interval = max(0.05, min(15.0, self._idle_seconds / 4.0))
            while not stop_event.wait(interval):
                try:
                    self.maybe_reap_idle()
                except Exception:  # noqa: BLE001 - reaper must never kill the proxy
                    pass

        reaper = threading.Thread(
            target=_reaper_loop,
            name="ws-mcp-proxy-reaper",
            daemon=True,
        )
        if self._idle_seconds > 0:
            reaper.start()

        try:
            while True:
                raw = self._stdin.readline()
                if not raw:
                    break
                text = raw.strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                self._handle_client_message(msg)
        finally:
            stop_event.set()
            if reaper.is_alive():
                reaper.join(timeout=2.0)
            self._stop_worker()
        return 0


def run_stdio_proxy_if_enabled() -> tuple[bool, int]:
    """Run the lazy stdio proxy when enabled by settings.

    Returns ``(handled, exit_code)``. When ``handled`` is False the caller
    should start the FastMCP server directly in-process.
    """
    settings = load_proxy_settings()
    if not settings["lazy_enabled"]:
        return False, 0
    proxy = StdioMcpProxy(
        data_dir=settings["data_dir"],
        idle_seconds=settings["idle_seconds"],
    )
    return True, proxy.run()
