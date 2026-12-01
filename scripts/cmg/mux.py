"""Local singleton MCP JSON-RPC 2.0 multiplexer (pure Python 3 stdlib).

Eliminates duplicate stdio MCP server processes spawned by Codex across sessions/threads:
- `mux daemon`: hosts ONE shared backend subprocess per MCP server on localhost (127.0.0.1) with token auth.
  - Caches the backend's `initialize` response so subsequent Codex threads attach instantly without re-initializing.
  - Remaps JSON-RPC request IDs cleanly per client so concurrent threads never collide.
  - Automatically terminates idle backends after `idle_timeout` seconds with zero attached clients.
- `mux attach <server>`: ultra-light stdio bridge invoked by Codex; auto-starts daemon if needed and exits on stdin EOF.
- `mux enable/disable <server...>`: surgically rewrites ~/.codex/config.toml (with backup + reversible registry).
"""

from __future__ import annotations

import itertools
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import DEFAULT_STATE_DIR_NAME
from .doctor import parse_npx_package_and_extra_args, resolve_npm_bin_entrypoint
from .process_tree import IS_WINDOWS, _subprocess_creationflags, sample_cpu_seconds, terminate_pid
from .toml_edit import default_codex_dir, default_config_path, load_config, upsert_section_keys, write_config_safely


def default_mux_dir(state_dir: Optional[Path] = None) -> Path:
    base = state_dir or (default_codex_dir() / DEFAULT_STATE_DIR_NAME)
    return base / "mux"


def registry_path(state_dir: Optional[Path] = None) -> Path:
    return default_mux_dir(state_dir) / "registry.json"


def daemon_info_path(state_dir: Optional[Path] = None) -> Path:
    return default_mux_dir(state_dir) / "daemon.json"


def load_registry(state_dir: Optional[Path] = None) -> Dict[str, dict]:
    p = registry_path(state_dir)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_registry(data: Dict[str, dict], state_dir: Optional[Path] = None) -> None:
    _write_private_json(registry_path(state_dir), data)


def load_daemon_info(state_dir: Optional[Path] = None) -> Optional[dict]:
    p = daemon_info_path(state_dir)
    if not p.exists():
        return None
    try:
        info = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(info, dict) and info.get("host") == "127.0.0.1":
            return info
        return None
    except Exception:
        return None


def _write_private_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".cmg-tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(payload, out, ensure_ascii=False)
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _is_daemon_alive(info: Optional[dict]) -> bool:
    if not info:
        return False
    host = info.get("host", "127.0.0.1")
    port = int(info.get("port", 0))
    token = str(info.get("token", ""))
    if port <= 0 or not token:
        return False
    try:
        with socket.create_connection((host, port), timeout=1.5) as sock:
            sock.settimeout(2.0)
            req = json.dumps({"type": "ping", "token": token}) + "\n"
            sock.sendall(req.encode("utf-8"))
            line = sock.makefile("r", encoding="utf-8").readline()
            resp = json.loads(line)
            return bool(resp.get("ok"))
    except Exception:
        return False


def _send_control_command(cmd_type: str, state_dir: Optional[Path] = None, extra: Optional[dict] = None) -> Optional[dict]:
    info = load_daemon_info(state_dir)
    if not info:
        return None
    host = info.get("host", "127.0.0.1")
    port = int(info.get("port", 0))
    token = str(info.get("token", ""))
    payload = {"type": cmd_type, "token": token}
    if extra:
        payload.update(extra)
    try:
        with socket.create_connection((host, port), timeout=2.0) as sock:
            sock.settimeout(5.0)
            sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            line = sock.makefile("r", encoding="utf-8").readline()
            return json.loads(line) if line else None
    except Exception:
        return None


class _ClientSession:
    def __init__(self, client_id: int, sock: socket.socket):
        self.client_id = client_id
        self.sock = sock
        self.lock = threading.Lock()
        self.closed = False

    def send_json(self, msg: dict) -> bool:
        if self.closed:
            return False
        data = (json.dumps(msg, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        with self.lock:
            if self.closed:
                return False
            try:
                self.sock.sendall(data)
                return True
            except OSError:
                self.closed = True
                return False

    def close(self) -> None:
        with self.lock:
            self.closed = True
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass


class SharedMcpBackend:
    """Hosts ONE stdio MCP child process and multiplexes JSON-RPC 2.0 across multiple clients."""

    def __init__(self, server_name: str, spec: dict, idle_timeout_sec: float = 600.0):
        self.server_name = server_name
        self.spec = spec
        self.idle_timeout_sec = idle_timeout_sec
        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._clients: Dict[int, _ClientSession] = {}
        self._id_counter = itertools.count(1)
        # mux_id -> (client_id, original_id, is_initialize)
        self._pending: Dict[int, Tuple[int, Any, bool]] = {}
        self._cached_init_result: Optional[dict] = None
        self._init_in_flight: bool = False
        self._waiting_init_clients: List[Tuple[int, Any]] = []
        self._initialized_notified: bool = False
        self._last_activity_ts: float = time.time()
        self._started_ts: float = 0.0

    def _build_launch_command(self) -> Tuple[List[str], Dict[str, str], Optional[str]]:
        cmd = str(self.spec.get("command") or "")
        args = [str(a) for a in (self.spec.get("args") or [])]
        settings = self.spec
        if "config_path" in self.spec:
            servers = load_config(Path(self.spec["config_path"])).get("mcp_servers", {})
            settings = servers.get(self.server_name)
            if not isinstance(settings, dict):
                raise RuntimeError("The selected server is missing from the local configuration.")
        cwd = settings.get("cwd") or None
        env = os.environ.copy()
        extra_env = settings.get("env") or {}
        if isinstance(extra_env, dict):
            for k, v in extra_env.items():
                env[str(k)] = str(v)

        # Auto-unwrap npx if a local entrypoint is already cached
        base = os.path.basename(cmd.replace("\\", "/")).lower()
        if base in ("npx", "npx.cmd"):
            pkg_spec, extra = parse_npx_package_and_extra_args(args)
            entry = resolve_npm_bin_entrypoint(pkg_spec)
            node_bin = shutil.which("node.exe") or shutil.which("node")
            if entry and node_bin:
                return [node_bin, str(entry), *extra], env, cwd

        resolved_cmd = shutil.which(cmd) or cmd
        return [resolved_cmd, *args], env, cwd

    def ensure_started(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            argv, env, cwd = self._build_launch_command()
            self._cached_init_result = None
            self._init_in_flight = False
            self._initialized_notified = False
            self._pending.clear()
            self._waiting_init_clients.clear()

            self._proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=cwd,
                env=env,
                creationflags=_subprocess_creationflags(),
            )
            self._started_ts = time.time()
            self._last_activity_ts = self._started_ts
            self._reader_thread = threading.Thread(
                target=self._stdout_loop,
                name=f"mux-read-{self.server_name}",
                daemon=True,
            )
            self._reader_thread.start()

    def attach_client(self, client: _ClientSession) -> None:
        with self._lock:
            self._clients[client.client_id] = client
            self._last_activity_ts = time.time()
            self.ensure_started()

    def detach_client(self, client_id: int) -> None:
        with self._lock:
            self._clients.pop(client_id, None)
            self._last_activity_ts = time.time()
            # Drop pending entries owned by this disconnected client
            stale = [mid for mid, (cid, _, _) in self._pending.items() if cid == client_id]
            for mid in stale:
                self._pending.pop(mid, None)
            self._waiting_init_clients = [pair for pair in self._waiting_init_clients if pair[0] != client_id]

    def _write_backend(self, msg: dict) -> bool:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None or self._proc.stdin is None:
                return False
            raw = (json.dumps(msg, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
            try:
                self._proc.stdin.write(raw)
                self._proc.stdin.flush()
                self._last_activity_ts = time.time()
                return True
            except OSError:
                return False

    def handle_client_message(self, client: _ClientSession, msg: dict) -> None:
        self._last_activity_ts = time.time()
        method = msg.get("method")
        has_id = "id" in msg and msg["id"] is not None

        # 1. Multiplex `initialize` safely: forward once, cache result for subsequent clients
        if method == "initialize" and has_id:
            orig_id = msg["id"]
            with self._lock:
                self.ensure_started()
                if self._cached_init_result is not None:
                    reply = {"jsonrpc": "2.0", "id": orig_id, "result": self._cached_init_result}
                    client.send_json(reply)
                    return
                if self._init_in_flight:
                    self._waiting_init_clients.append((client.client_id, orig_id))
                    return
                self._init_in_flight = True
                mux_id = next(self._id_counter)
                self._pending[mux_id] = (client.client_id, orig_id, True)
                fwd = dict(msg)
                fwd["id"] = mux_id
                ok = self._write_backend(fwd)
            if not ok:
                self._fail_request(client, orig_id, "Backend MCP process is unavailable")
            return

        # 2. Absorb duplicate `notifications/initialized`
        if method == "notifications/initialized" and not has_id:
            with self._lock:
                if self._initialized_notified:
                    return
                self._initialized_notified = True
                self._write_backend(msg)
            return

        # 3. Standard JSON-RPC request with ID remapping
        if has_id and method:
            orig_id = msg["id"]
            with self._lock:
                self.ensure_started()
                mux_id = next(self._id_counter)
                self._pending[mux_id] = (client.client_id, orig_id, False)
                fwd = dict(msg)
                fwd["id"] = mux_id
                ok = self._write_backend(fwd)
            if not ok:
                with self._lock:
                    self._pending.pop(mux_id, None)
                self._fail_request(client, orig_id, "Failed to write to backend MCP process")
            return

        # 4. Notifications or client-side responses to backend requests
        with self._lock:
            self.ensure_started()
            self._write_backend(msg)

    def _fail_request(self, client: _ClientSession, orig_id: Any, message: str) -> None:
        client.send_json(
            {
                "jsonrpc": "2.0",
                "id": orig_id,
                "error": {"code": -32000, "message": message},
            }
        )

    def _stdout_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line_bytes = proc.stdout.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                # Support Content-Length framing if a backend emits LSP-style headers
                if line.lower().startswith("content-length:"):
                    try:
                        length = int(line.split(":", 1)[1].strip())
                        # Consume blank separator line
                        while True:
                            hdr = proc.stdout.readline()
                            if not hdr or hdr.strip() == b"":
                                break
                        body = proc.stdout.read(length)
                        line = body.decode("utf-8", errors="replace").strip()
                    except Exception:
                        continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self._dispatch_backend_message(msg)
        finally:
            self._handle_backend_exit(proc)

    def _dispatch_backend_message(self, msg: dict) -> None:
        self._last_activity_ts = time.time()
        has_id = "id" in msg and msg["id"] is not None
        is_response = has_id and ("result" in msg or "error" in msg)

        if is_response:
            try:
                mux_id = int(msg["id"])
            except (TypeError, ValueError):
                mux_id = -1
            with self._lock:
                route = self._pending.pop(mux_id, None)
                if route is None:
                    return
                cid, orig_id, is_init = route
                if is_init:
                    self._init_in_flight = False
                    if "result" in msg and isinstance(msg["result"], dict):
                        self._cached_init_result = msg["result"]
                    waiters = list(self._waiting_init_clients)
                    self._waiting_init_clients.clear()
                else:
                    waiters = []
                target = self._clients.get(cid)
                waiter_targets = [(self._clients.get(wcid), woid) for wcid, woid in waiters]

            if target:
                out = dict(msg)
                out["id"] = orig_id
                target.send_json(out)

            for wclient, woid in waiter_targets:
                if not wclient:
                    continue
                if "result" in msg:
                    wclient.send_json({"jsonrpc": "2.0", "id": woid, "result": msg["result"]})
                else:
                    wclient.send_json({"jsonrpc": "2.0", "id": woid, "error": msg.get("error", {"code": -32000, "message": "init failed"})})
            return

        # Notification or server-initiated message -> broadcast to all attached clients
        with self._lock:
            targets = list(self._clients.values())
        for c in targets:
            c.send_json(msg)

    def _handle_backend_exit(self, exited_proc: subprocess.Popen) -> None:
        with self._lock:
            if self._proc is not exited_proc:
                return
            self._proc = None
            self._cached_init_result = None
            self._init_in_flight = False
            self._initialized_notified = False
            pending_items = list(self._pending.values())
            self._pending.clear()
            waiters = list(self._waiting_init_clients)
            self._waiting_init_clients.clear()
            clients_snapshot = dict(self._clients)

        for cid, orig_id, _ in pending_items:
            c = clients_snapshot.get(cid)
            if c:
                self._fail_request(c, orig_id, f"Backend MCP '{self.server_name}' exited unexpectedly")
        for cid, orig_id in waiters:
            c = clients_snapshot.get(cid)
            if c:
                self._fail_request(c, orig_id, f"Backend MCP '{self.server_name}' exited during initialize")

    def maybe_reap_idle(self, now: Optional[float] = None) -> bool:
        t = now if now is not None else time.time()
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                return False
            if self._clients:
                return False
            if (t - self._last_activity_ts) < self.idle_timeout_sec:
                return False
            self.shutdown()
            return True

    def shutdown(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._cached_init_result = None
            self._init_in_flight = False
            self._initialized_notified = False
        if proc is not None:
            if proc.poll() is None:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except OSError:
                    pass
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except Exception:
                        pass
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

    def status_dict(self) -> dict:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            pid = self._proc.pid if running and self._proc is not None else None
            return {
                "server": self.server_name,
                "running": running,
                "pid": pid,
                "attached_clients": len(self._clients),
                "initialized_cached": self._cached_init_result is not None,
                "idle_seconds": round(max(0.0, time.time() - self._last_activity_ts), 1),
                "idle_timeout_sec": self.idle_timeout_sec,
            }


class McpMuxDaemon:
    """Multi-threaded localhost TCP daemon hosting singleton SharedMcpBackends."""

    def __init__(
        self,
        state_dir: Optional[Path] = None,
        host: str = "127.0.0.1",
        port: int = 0,
        idle_timeout_sec: float = 600.0,
    ):
        self.state_dir = state_dir
        self.host = host
        self.requested_port = port
        self.idle_timeout_sec = idle_timeout_sec
        self.token = secrets.token_hex(24)
        self._lock = threading.RLock()
        self._backends: Dict[str, SharedMcpBackend] = {}
        self._client_id_counter = itertools.count(1)
        self._stop_event = threading.Event()
        self._server_sock: Optional[socket.socket] = None
        self.bound_port: int = 0

    def _get_or_create_backend(self, server_name: str) -> Optional[SharedMcpBackend]:
        with self._lock:
            if server_name in self._backends:
                return self._backends[server_name]
            reg = load_registry(self.state_dir)
            spec = reg.get(server_name)
            if not spec:
                return None
            backend = SharedMcpBackend(server_name, spec, idle_timeout_sec=self.idle_timeout_sec)
            self._backends[server_name] = backend
            return backend

    def start(self) -> Tuple[str, int]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.requested_port))
        sock.listen(64)
        sock.settimeout(1.0)
        self._server_sock = sock
        self.bound_port = sock.getsockname()[1]

        _write_private_json(
            daemon_info_path(self.state_dir),
            {
                "pid": os.getpid(),
                "host": self.host,
                "port": self.bound_port,
                "token": self.token,
                "started_ts": time.time(),
                "idle_timeout_sec": self.idle_timeout_sec,
            },
        )
        threading.Thread(target=self._idle_reaper_loop, name="mux-idle-reaper", daemon=True).start()
        return self.host, self.bound_port

    def serve_forever(self) -> None:
        if self._server_sock is None:
            self.start()
        assert self._server_sock is not None
        try:
            while not self._stop_event.is_set():
                try:
                    conn, _ = self._server_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=self._handle_connection, args=(conn,), daemon=True).start()
        finally:
            self.stop()

    def stop(self) -> None:
        self._stop_event.set()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        with self._lock:
            backends = list(self._backends.values())
            self._backends.clear()
        for b in backends:
            b.shutdown()
        # Clean up daemon.json only if it belongs to us
        info = load_daemon_info(self.state_dir)
        if info and info.get("pid") == os.getpid() and info.get("token") == self.token:
            try:
                daemon_info_path(self.state_dir).unlink(missing_ok=True)
            except OSError:
                pass

    def _idle_reaper_loop(self) -> None:
        while not self._stop_event.wait(10.0):
            with self._lock:
                backends = list(self._backends.values())
            for b in backends:
                b.maybe_reap_idle()

    def _handle_connection(self, conn: socket.socket) -> None:
        rfile = conn.makefile("rb")
        try:
            conn.settimeout(5.0)
            first = rfile.readline()
            if not first:
                conn.close()
                return
            hello = json.loads(first.decode("utf-8", errors="replace"))
            if hello.get("token") != self.token:
                conn.sendall(b'{"ok":false,"error":"unauthorized"}\n')
                conn.close()
                return

            ctype = hello.get("type")
            if ctype == "ping":
                conn.sendall(b'{"ok":true}\n')
                conn.close()
                return

            if ctype == "status":
                with self._lock:
                    b_list = [b.status_dict() for b in self._backends.values()]
                reg = load_registry(self.state_dir)
                resp = {
                    "ok": True,
                    "pid": os.getpid(),
                    "port": self.bound_port,
                    "registered_servers": sorted(reg.keys()),
                    "backends": b_list,
                }
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                conn.close()
                return

            if ctype == "shutdown":
                conn.sendall(b'{"ok":true,"stopping":true}\n')
                conn.close()
                self._stop_event.set()
                return

            if ctype == "attach":
                server_name = str(hello.get("server") or "")
                backend = self._get_or_create_backend(server_name)
                if backend is None:
                    conn.sendall((json.dumps({"ok": False, "error": f"Unknown server: {server_name}"}) + "\n").encode("utf-8"))
                    conn.close()
                    return
                conn.settimeout(None)
                client_id = next(self._client_id_counter)
                session = _ClientSession(client_id, conn)
                try:
                    backend.attach_client(session)
                except Exception as exc:
                    session.send_json({"ok": False, "error": f"Failed to start backend ({type(exc).__name__})"})
                    session.close()
                    return

                session.send_json({"ok": True, "client_id": client_id, "server": server_name})
                try:
                    while not self._stop_event.is_set():
                        raw_line = rfile.readline()
                        if not raw_line:
                            break
                        text = raw_line.decode("utf-8", errors="replace").strip()
                        if not text:
                            continue
                        try:
                            msg = json.loads(text)
                        except json.JSONDecodeError:
                            continue
                        backend.handle_client_message(session, msg)
                finally:
                    backend.detach_client(client_id)
                    session.close()
                return

            conn.sendall(b'{"ok":false,"error":"unknown_command"}\n')
            conn.close()
        except Exception:
            try:
                conn.close()
            except OSError:
                pass
        finally:
            try:
                rfile.close()
            except OSError:
                pass


def ensure_daemon_running(
    script_path: Path,
    state_dir: Optional[Path] = None,
    idle_timeout_sec: float = 600.0,
) -> dict:
    """Start `mux daemon` detached in the background if not already alive."""
    info = load_daemon_info(state_dir)
    if _is_daemon_alive(info):
        assert info is not None
        return info

    # Prefer pythonw.exe on Windows to avoid any conhost window
    py_exe = sys.executable
    if IS_WINDOWS and py_exe.lower().endswith("python.exe"):
        pyw = py_exe[:-10] + "pythonw.exe"
        if os.path.exists(pyw):
            py_exe = pyw

    cmd = [py_exe, str(script_path), "mux"]
    if state_dir is not None:
        cmd.extend(["--state-dir", str(state_dir)])
    cmd.extend(["daemon", "--idle-timeout", str(int(idle_timeout_sec))])

    kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        kwargs["start_new_session"] = True

    subprocess.Popen(cmd, **kwargs)
    deadline = time.time() + 8.0
    while time.time() < deadline:
        time.sleep(0.15)
        info = load_daemon_info(state_dir)
        if _is_daemon_alive(info):
            assert info is not None
            return info
    raise RuntimeError("Timed out waiting for codex-memory-guard mux daemon to start")


def attach_stdio_bridge(
    server_name: str,
    script_path: Path,
    state_dir: Optional[Path] = None,
    idle_timeout_sec: float = 600.0,
) -> int:
    """Connect stdin/stdout to the shared singleton MCP backend via localhost daemon."""
    info = ensure_daemon_running(script_path, state_dir=state_dir, idle_timeout_sec=idle_timeout_sec)
    sock = socket.create_connection((info["host"], int(info["port"])), timeout=5.0)
    sock.settimeout(None)
    sock.sendall(
        (json.dumps({"type": "attach", "token": info["token"], "server": server_name}) + "\n").encode("utf-8")
    )
    rfile = sock.makefile("rb")
    ack_raw = rfile.readline()
    if not ack_raw:
        return 1
    ack = json.loads(ack_raw.decode("utf-8", errors="replace"))
    if not ack.get("ok"):
        sys.stderr.write(f"[cmg-mux] attach failed: {ack.get('error')}\n")
        return 1

    stop_ev = threading.Event()

    def sock_to_stdout() -> None:
        stdout_buf = sys.stdout.buffer
        try:
            while not stop_ev.is_set():
                line = rfile.readline()
                if not line:
                    break
                stdout_buf.write(line)
                stdout_buf.flush()
        except OSError:
            pass
        finally:
            stop_ev.set()

    t = threading.Thread(target=sock_to_stdout, daemon=True)
    t.start()

    stdin_buf = sys.stdin.buffer
    try:
        while not stop_ev.is_set():
            line = stdin_buf.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue
            # Handle LSP-style Content-Length if a client ever sends it
            if stripped.lower().startswith(b"content-length:"):
                try:
                    length = int(stripped.split(b":", 1)[1].strip())
                    while True:
                        hdr = stdin_buf.readline()
                        if not hdr or hdr.strip() == b"":
                            break
                    body = stdin_buf.read(length)
                    sock.sendall(body.strip() + b"\n")
                except Exception:
                    break
            else:
                sock.sendall(stripped + b"\n")
    except OSError:
        pass
    finally:
        stop_ev.set()
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
    return 0


def mux_enable_servers(
    server_names: List[str],
    script_path: Path,
    config_path: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    apply: bool = False,
) -> dict:
    """Wrap selected [mcp_servers.<name>] entries in config.toml behind the singleton mux."""
    cfg_path = config_path or default_config_path()
    cfg = load_config(cfg_path)
    mcp_cfg = cfg.get("mcp_servers") or {}
    reg = load_registry(state_dir)

    py_exe = sys.executable.replace("\\", "/")
    script_str = str(script_path.resolve()).replace("\\", "/")

    planned: List[dict] = []
    skipped: List[dict] = []

    for name in server_names:
        if name.lower() in ("node_repl", "cua_repl", "artifact_session"):
            skipped.append({"server": name, "reason": "protected Codex built-in runtime"})
            continue
        scfg = mcp_cfg.get(name)
        if not isinstance(scfg, dict):
            skipped.append({"server": name, "reason": "not found in config.toml"})
            continue
        if "url" in scfg and not scfg.get("command"):
            skipped.append({"server": name, "reason": "already HTTP/URL transport"})
            continue
        cmd = str(scfg.get("command") or "")
        args = [str(a) for a in (scfg.get("args") or [])]
        if any("codex_memory_guard" in a for a in args) and "attach" in args:
            skipped.append({"server": name, "reason": "already mux-enabled"})
            continue
        spec = {
            "command": cmd,
            "args": args,
            "config_path": str(cfg_path.resolve()),
        }
        new_args = [script_str, "mux", "attach", name]
        if state_dir is not None:
            new_args.extend(["--state-dir", str(state_dir.resolve()).replace("\\", "/")])
        planned.append({"server": name, "original": spec, "new_command": py_exe, "new_args": new_args})

    backup_str = ""
    if apply and planned:
        text = cfg_path.read_text(encoding="utf-8")
        for item in planned:
            reg[item["server"]] = item["original"]
            text = upsert_section_keys(
                text,
                ["mcp_servers", item["server"]],
                {"command": item["new_command"], "args": item["new_args"]},
            )
        save_registry(reg, state_dir)
        bak = write_config_safely(cfg_path, text, create_backup=True)
        if bak:
            backup_str = str(bak)

    return {
        "dry_run": not apply,
        "planned_or_applied": [{"server": item["server"]} for item in planned],
        "skipped": skipped,
        "backup_created": bool(backup_str),
    }


def mux_disable_servers(
    server_names: List[str],
    config_path: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    apply: bool = False,
) -> dict:
    """Restore mux-wrapped MCP servers back to their original config.toml definitions."""
    cfg_path = config_path or default_config_path()
    reg = load_registry(state_dir)
    targets = server_names if server_names else sorted(reg.keys())

    restored: List[dict] = []
    skipped: List[dict] = []

    for name in targets:
        orig = reg.get(name)
        if not orig:
            skipped.append({"server": name, "reason": "not found in mux registry"})
            continue
        restored.append({"server": name, "restored_command": orig["command"], "restored_args": orig["args"]})

    backup_str = ""
    if apply and restored and cfg_path.exists():
        text = cfg_path.read_text(encoding="utf-8")
        for item in restored:
            text = upsert_section_keys(
                text,
                ["mcp_servers", item["server"]],
                {"command": item["restored_command"], "args": item["restored_args"]},
            )
            reg.pop(item["server"], None)
        bak = write_config_safely(cfg_path, text, create_backup=True)
        save_registry(reg, state_dir)
        if bak:
            backup_str = str(bak)

    return {
        "dry_run": not apply,
        "restored": [{"server": item["server"]} for item in restored],
        "skipped": skipped,
        "backup_created": bool(backup_str),
    }


def mux_status(state_dir: Optional[Path] = None) -> dict:
    resp = _send_control_command("status", state_dir=state_dir)
    if resp and resp.get("ok"):
        return resp
    reg = load_registry(state_dir)
    return {
        "ok": True,
        "running": False,
        "pid": None,
        "port": None,
        "registered_servers": sorted(reg.keys()),
        "backends": [],
    }


def mux_stop(state_dir: Optional[Path] = None) -> dict:
    info = load_daemon_info(state_dir)
    resp = _send_control_command("shutdown", state_dir=state_dir)
    if resp and resp.get("ok"):
        time.sleep(0.3)
        return {"stopped": True, "method": "graceful"}
    if info and info.get("pid"):
        pid = int(info["pid"])
        if pid in sample_cpu_seconds([pid]):
            terminate_pid(pid, force=True)
        try:
            daemon_info_path(state_dir).unlink(missing_ok=True)
        except OSError:
            pass
        return {"stopped": True, "method": "terminated", "pid": pid}
    return {"stopped": False, "reason": "daemon not running"}
