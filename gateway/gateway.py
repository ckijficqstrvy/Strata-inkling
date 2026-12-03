from __future__ import annotations

import collections
import concurrent.futures
import datetime
import email.utils
import hmac
import http.client
import ipaddress
import json
import os
import queue
import select
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
GATEWAY_CONFIG_FILE = ROOT / "gateway-config.json"

MAX_REQUEST_BODY_BYTES = 32 * 1024 * 1024  # 32 MiB cap (supports base64 images while preventing OOM DoS)
MAX_CONCURRENT_REQUESTS = 32
AUTH_FAIL_WINDOW_S = 30.0
AUTH_FAIL_MAX = 12


def _mac_default_mode() -> str:
    """Base Apple Silicon (M1-M5 <=24GB) runs 2.5-2.8x faster on CJK/long-ctx with draft=off;
    Max/Ultra high-bandwidth chips default to dspark."""
    if sys.platform != "darwin":
        return "fast"
    try:
        chip = subprocess.check_output(
            ["sysctl", "-n", "machdep.cpu.brand_string"], text=True, timeout=2
        ).strip()
        if any(tier in chip for tier in ("Max", "Ultra")):
            return "dspark"
    except Exception:
        pass
    return "fast"


DEFAULT_GATEWAY_CONFIG = {
    "enabled": True,
    "host": "127.0.0.1",      # "127.0.0.1" (local only) or "0.0.0.0" (LAN / Tailscale)
    "port": 11435,            # Clean default (avoids Ollama 11434 & LM Studio 1234)
    "api_key": "",            # Optional; recommended when host == "0.0.0.0"
    "auto_wake": True,        # Auto-start Strata engine when an external Agent calls
    "idle_unload_min": 0,     # 0 = never auto-unload; >0 = unload model after N idle minutes
    "default_reasoning_effort": "none",  # Default thinking level when external Agent omits it
    "force_reasoning_effort": False,     # False = honor external Agent's thinking param; True = override with gateway default
    "default_pack": "SQ-10",
    "default_mode": _mac_default_mode(),
    "default_context": 32768,
    "default_kv": "fp16" if sys.platform == "darwin" else "k8v8",
    "default_chunk": 1024 if sys.platform == "darwin" else 512,
    "backend_port": 8081,
}

THINKING_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
SUPPORTED_REASONING_LEVELS = (
    {"effort": "none", "description": "No thinking (fastest direct answer)"},
    {"effort": "minimal", "description": "Minimal thinking (0.1)"},
    {"effort": "low", "description": "Light thinking (0.2)"},
    {"effort": "medium", "description": "Balanced thinking (0.7)"},
    {"effort": "high", "description": "Deep thinking (0.9)"},
    {"effort": "xhigh", "description": "Extra deep thinking (0.99)"},
    {"effort": "max", "description": "Maximum thinking (0.99)"},
)
_THINKING_ALIASES: dict[str, str] = {
    "none": "none", "off": "none", "no_think": "none", "disabled": "none",
    "disable": "none", "false": "none", "0": "none", "0.0": "none",
    "minimal": "minimal", "min": "minimal",
    "low": "low",
    "medium": "medium", "med": "medium", "mid": "medium", "normal": "medium",
    "high": "high", "on": "high", "enabled": "high", "enable": "high",
    "true": "high", "auto": "high", "default": "high", "adaptive": "high",
    "xhigh": "xhigh", "very_high": "xhigh",
    "max": "max", "maximum": "max",
}


def normalize_thinking_level(value, default: str | None = None) -> str | float | None:
    """Normalize any client thinking level / reasoning_effort value to Inkling-2-Mini's native scale."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return "high" if value else "none"
    if isinstance(value, (int, float)):
        v = float(value)
        if v <= 0.0:
            return "none"
        if v <= 1.0:
            return 0.99 if v > 0.99 else v
        return default
    key = str(value).strip().lower()
    if key in _THINKING_ALIASES:
        return _THINKING_ALIASES[key]
    try:
        v = float(key)
        if v <= 0.0:
            return "none"
        if v <= 1.0:
            return 0.99 if v > 0.99 else v
    except ValueError:
        pass
    return default


def _normalize_config_effort(value) -> str:
    norm = normalize_thinking_level(value, "none")
    if isinstance(norm, float):
        if norm <= 0.0:
            return "none"
        if norm <= 0.15:
            return "minimal"
        if norm <= 0.45:
            return "low"
        if norm <= 0.8:
            return "medium"
        if norm <= 0.95:
            return "high"
        return "xhigh"
    return str(norm or "none")


def _budget_to_effort(tokens) -> str | None:
    if isinstance(tokens, bool) or tokens is None:
        return None
    try:
        n = int(tokens)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return "none"
    if n < 2048:
        return "low"
    if n < 8192:
        return "medium"
    return "high"


def _extract_request_thinking(
    req_obj: dict,
    header_effort: str | None = None,
) -> tuple[str | float | None, int | None]:
    """Extract (explicit_effort, explicit_budget_tokens) from OpenAI / Responses / Anthropic / Ollama / custom payloads."""
    if not isinstance(req_obj, dict):
        eff = normalize_thinking_level(header_effort, None) if header_effort else None
        return eff, None

    extra = req_obj.get("extra_body") if isinstance(req_obj.get("extra_body"), dict) else {}
    sources = (req_obj, extra) if extra else (req_obj,)

    budget: int | None = None
    for src in sources:
        for bkey in ("reasoning_budget_tokens", "thinking_budget_tokens", "thinking_token_budget", "thinking_budget"):
            bv = src.get(bkey)
            if isinstance(bv, int) and not isinstance(bv, bool) and bv >= 0:
                budget = bv
                break
        if budget is not None:
            break

    for src in sources:
        th = src.get("thinking")
        if isinstance(th, dict) and str(th.get("type") or "").strip().lower() != "disabled":
            bt = th.get("budget_tokens")
            if isinstance(bt, int) and not isinstance(bt, bool) and bt > 0 and budget is None:
                budget = bt
        rs = src.get("reasoning")
        if isinstance(rs, dict) and rs.get("enabled") is not False:
            mt = rs.get("max_tokens")
            if isinstance(mt, int) and not isinstance(mt, bool) and mt > 0 and budget is None:
                budget = mt

    for src in sources:
        # Explicit disables (Anthropic thinking.type=disabled / vLLM chat_template_kwargs.enable_thinking=false)
        th = src.get("thinking")
        if isinstance(th, dict) and str(th.get("type") or "").strip().lower() == "disabled":
            return "none", budget
        ctk = src.get("chat_template_kwargs")
        if isinstance(ctk, dict) and ctk.get("enable_thinking") is False:
            return "none", budget

        # Direct effort keys
        for key in ("reasoning_effort", "thinking_level", "thinking_mode"):
            if key in src and src[key] not in (None, ""):
                eff = normalize_thinking_level(src[key], None)
                if eff is not None:
                    return eff, budget

        # Anthropic output_config.effort
        oc = src.get("output_config")
        if isinstance(oc, dict) and oc.get("effort") not in (None, ""):
            eff = normalize_thinking_level(oc["effort"], None)
            if eff is not None:
                return eff, budget

        # OpenAI Responses / OpenRouter / LM Studio `reasoning`
        rs = src.get("reasoning")
        if isinstance(rs, dict):
            if rs.get("effort") not in (None, ""):
                eff = normalize_thinking_level(rs["effort"], None)
                if eff is not None:
                    return eff, budget
            if rs.get("enabled") is False:
                return "none", budget
            if isinstance(rs.get("max_tokens"), int) and not isinstance(rs.get("max_tokens"), bool):
                eff = _budget_to_effort(rs["max_tokens"])
                if eff is not None:
                    return eff, budget
            if rs.get("enabled") is True:
                return "high", budget
        elif rs not in (None, ""):
            eff = normalize_thinking_level(rs, None)
            if eff is not None:
                return eff, budget

        # Anthropic / generic `thinking`
        if isinstance(th, dict):
            if th.get("enabled") is False:
                return "none", budget
            for tk in ("effort", "level"):
                if th.get(tk) not in (None, ""):
                    eff = normalize_thinking_level(th[tk], None)
                    if eff is not None:
                        return eff, budget
            if isinstance(th.get("budget_tokens"), int) and not isinstance(th.get("budget_tokens"), bool):
                eff = _budget_to_effort(th["budget_tokens"])
                if eff is not None:
                    return eff, budget
            if str(th.get("type") or "").strip().lower() in ("enabled", "adaptive") or th.get("enabled") is True:
                return "high", budget
        elif th not in (None, ""):
            eff = normalize_thinking_level(th, None)
            if eff is not None:
                return eff, budget

        # Ollama native `think`
        if "think" in src and src["think"] not in (None, ""):
            eff = normalize_thinking_level(src["think"], None)
            if eff is not None:
                return eff, budget

        # vLLM / llama.cpp `chat_template_kwargs`
        if isinstance(ctk, dict):
            for ck in ("reasoning_effort", "thinking_level", "thinking_mode"):
                if ctk.get(ck) not in (None, ""):
                    eff = normalize_thinking_level(ctk[ck], None)
                    if eff is not None:
                        return eff, budget
            if ctk.get("enable_thinking") is True:
                return "high", budget

        # Top-level `enable_thinking` (Qwen / DeepSeek / Cherry Studio / Open WebUI)
        if "enable_thinking" in src and src["enable_thinking"] not in (None, ""):
            eff = normalize_thinking_level(src["enable_thinking"], None)
            if eff is not None:
                return eff, budget

        # Ollama `options`
        opts = src.get("options")
        if isinstance(opts, dict):
            for ok in ("reasoning_effort", "thinking_level", "thinking_mode", "think", "enable_thinking"):
                if ok in opts and opts[ok] not in (None, ""):
                    eff = normalize_thinking_level(opts[ok], None)
                    if eff is not None:
                        return eff, budget

    if budget is not None and budget > 0:
        return _budget_to_effort(budget), budget

    if header_effort:
        eff = normalize_thinking_level(header_effort, None)
        if eff is not None:
            return eff, budget

    return None, budget

MODEL_PRIMARY = "inkling-2-mini-sq-10"
MODEL_ALIASES = [
    "inkling-2-mini-sq-10",
    "inkling-2-mini-sq-15",
    "inkling-2-mini-sq-20",
    "inkling-2-mini",
    "inkling-2-mini:latest",
    "inkling",
    "strata",
]
MODEL_BYTES = 10_471_526_400
MODEL_DIGEST = "ac4d452ad03e4930abd9d46f9c5eec22b2f75a1da45a1e49bd24ccd58b065934"


def load_gateway_config() -> dict:
    cfg = dict(DEFAULT_GATEWAY_CONFIG)
    if GATEWAY_CONFIG_FILE.is_file():
        try:
            raw = json.loads(GATEWAY_CONFIG_FILE.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            pass
    cfg["default_reasoning_effort"] = _normalize_config_effort(cfg.get("default_reasoning_effort"))
    cfg["force_reasoning_effort"] = bool(cfg.get("force_reasoning_effort", False))
    return cfg


def save_gateway_config(cfg: dict) -> dict:
    merged = dict(DEFAULT_GATEWAY_CONFIG)
    merged.update(cfg)
    merged["default_reasoning_effort"] = _normalize_config_effort(merged.get("default_reasoning_effort"))
    merged["force_reasoning_effort"] = bool(merged.get("force_reasoning_effort", False))
    GATEWAY_CONFIG_FILE.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(GATEWAY_CONFIG_FILE, 0o600)
        except OSError:
            pass
    return merged


_LAN_IP_CACHE: dict = {"ts": 0.0, "ips": []}


def get_lan_ips() -> list[str]:
    now = time.monotonic()
    if now - _LAN_IP_CACHE["ts"] < 30.0:
        return list(_LAN_IP_CACHE["ips"])
    ips: list[str] = []
    try:
        import psutil
        for _, addrs in psutil.net_if_addrs().items():
            for a in addrs:
                if a.family == socket.AF_INET:
                    ip = a.address
                    if not ip.startswith(("127.", "169.254.", "172.17.", "172.31.")):
                        if ip not in ips:
                            ips.append(ip)
    except Exception:
        pass
    _LAN_IP_CACHE["ts"] = now
    _LAN_IP_CACHE["ips"] = ips
    return list(ips)


def _normalize_bind_host(raw_host: str | None) -> str:
    """Allow 127.0.0.1, 0.0.0.0, or a specific local interface IPv4 (e.g. Tailscale 100.x.y.z)."""
    h = str(raw_host or "127.0.0.1").strip()
    if h in ("127.0.0.1", "0.0.0.0"):
        return h
    if h.lower() == "localhost":
        return "127.0.0.1"
    try:
        addr = ipaddress.ip_address(h)
        if addr.version == 4:
            if addr.is_loopback:
                return str(addr)
            if str(addr) in get_lan_ips():
                return str(addr)
    except ValueError:
        pass
    return "127.0.0.1"


_VISION_NEEDLES = (b"image_url", b"input_image", b'"images"', b'"source"', b"\\u")
_COMPACT_SEPS = (",", ":")
_OLLAMA_ROOT_BYTES = b"Ollama is running"
_API_VERSION_BYTES = b'{"version":"0.6.8-strata-inkling"}'
_CORS_HEADERS_BLOCK = (
    b"Access-Control-Allow-Origin: *\r\n"
    b"Access-Control-Allow-Methods: GET, POST, PUT, DELETE, OPTIONS\r\n"
    b"Access-Control-Allow-Headers: Authorization, Content-Type, x-api-key, api-key, anthropic-version, anthropic-beta, x-thinking-level, x-reasoning-effort\r\n"
    b"Access-Control-Max-Age: 86400\r\n"
)
_HTTP_DATE_CACHE: tuple[int, bytes] = (0, b"")


def _fast_http_date() -> bytes:
    sec = int(time.time())
    c_sec, c_val = _HTTP_DATE_CACHE
    if sec != c_sec:
        c_val = email.utils.formatdate(sec, usegmt=True).encode("ascii")
        globals()["_HTTP_DATE_CACHE"] = (sec, c_val)
    return c_val


def _raw_may_contain_vision(raw: bytes) -> bool:
    """C-speed pre-check: skip deep recursive dict walk when payload cannot contain any vision/image keys."""
    for needle in _VISION_NEEDLES:
        if needle in raw:
            return True
    return False


def _splice_stream_options(raw: bytes) -> bytes | None:
    """Zero-re-serialization splice of stream_options.include_usage into an unmodified JSON object."""
    trimmed = raw.rstrip()
    if len(trimmed) < 4 or not trimmed.endswith(b"}"):
        return None
    inner = trimmed[:-1].rstrip()
    if not inner or inner.endswith((b"{", b",")):
        return None
    return inner + b',"stream_options":{"include_usage":true}}'


def _sanitize_vision_sources(obj, _depth: int = 0) -> str | None:
    """Block local file path disclosure and SSRF in multimodal image fields on the external gateway.
    Returns an error string if an unsafe image source is detected, or None if clean."""
    if _depth > 16:
        return None
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                err = _sanitize_vision_sources(item, _depth + 1)
                if err:
                    return err
        return None
    if not isinstance(obj, dict):
        return None

    ptype = str(obj.get("type") or "").strip().lower()
    if ptype in ("image_url", "input_image") or "image_url" in obj:
        raw_u = obj.get("image_url")
        url_str = raw_u.get("url") if isinstance(raw_u, dict) else raw_u
        if not isinstance(url_str, str) or not url_str.strip().lower().startswith("data:image/"):
            return "Security policy: external gateway only accepts inline base64 data:image/... URIs for image inputs (local file paths and remote URLs are blocked)."
        if ptype == "input_image" and any(k in obj for k in ("file_id", "file_path", "path")):
            return "Security policy: file_id / local image paths are not permitted on external gateway."
    elif ptype == "image" and "source" in obj:
        src = obj.get("source")
        if not isinstance(src, dict) or str(src.get("type") or "").strip().lower() != "base64":
            return "Security policy: Anthropic image blocks must use source.type='base64' (local file paths and remote URLs are blocked)."

    imgs = obj.get("images")
    if isinstance(imgs, list):
        for im in imgs:
            if not isinstance(im, str):
                return "Invalid image payload in images array."
            s = im.strip()
            s_low = s.lower()
            if s_low.startswith(("file:", "http:", "https:", "/", "\\")) or (len(s) > 2 and s[1] == ":" and s[2] in ("/", "\\")):
                return "Security policy: Ollama images must be base64-encoded strings, not file paths or URLs."

    for val in obj.values():
        if isinstance(val, (dict, list)):
            err = _sanitize_vision_sources(val, _depth + 1)
            if err:
                return err
    return None


class _FastThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._conn_sem = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT_REQUESTS,
            thread_name_prefix="FastHTTP",
        )

    def process_request(self, request, client_address) -> None:
        if not self._conn_sem.acquire(timeout=5.0):
            self.close_request(request)
            return
        try:
            self._executor.submit(self._process_request_guarded, request, client_address)
        except RuntimeError:
            self._conn_sem.release()
            self.close_request(request)

    def _process_request_guarded(self, request, client_address) -> None:
        try:
            self.process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()

    def server_close(self) -> None:
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        super().server_close()


class _BackendConnPool:
    """Thread-safe HTTP/1.1 Keep-Alive connection pool to loopback Strata backend with TCP_NODELAY."""

    def __init__(self, maxsize: int = 16) -> None:
        self._lock = threading.Lock()
        self._pools: dict[int, queue.LifoQueue[tuple[http.client.HTTPConnection, float]]] = {}
        self._maxsize = maxsize

    def _pool_for(self, port: int) -> queue.LifoQueue[tuple[http.client.HTTPConnection, float]]:
        with self._lock:
            q = self._pools.get(port)
            if q is None:
                q = queue.LifoQueue(maxsize=self._maxsize)
                self._pools[port] = q
            return q

    def acquire(self, port: int, timeout: float = 300.0) -> http.client.HTTPConnection:
        q = self._pool_for(port)
        now = time.monotonic()
        while True:
            try:
                conn, released_at = q.get_nowait()
            except queue.Empty:
                break
            sock = conn.sock
            if sock is not None:
                try:
                    # Skip select() on hot sub-500ms loopback reuse; check idle sockets for server FIN.
                    if (now - released_at) >= 0.5:
                        rdy, _, _ = select.select([sock], [], [], 0.0)
                        if rdy:
                            conn.close()
                            continue
                    if conn.timeout != timeout:
                        conn.timeout = timeout
                        sock.settimeout(timeout)
                except OSError:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    continue
                return conn
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.connect()
        if conn.sock is not None:
            try:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        return conn

    def release(self, port: int, conn: http.client.HTTPConnection) -> None:
        if conn.sock is None:
            return
        q = self._pool_for(port)
        try:
            q.put_nowait((conn, time.monotonic()))
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def discard(self, conn: http.client.HTTPConnection | None) -> None:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def request(
        self,
        port: int,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 300.0,
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        hdrs = dict(headers or {})
        hdrs.setdefault("Connection", "keep-alive")
        if body is not None:
            hdrs.setdefault("Content-Length", str(len(body)))
        last_err: Exception | None = None
        for attempt in range(2):
            conn = self.acquire(port, timeout=timeout)
            try:
                conn.request(method, path, body=body, headers=hdrs)
                resp = conn.getresponse()
                return conn, resp
            except (http.client.HTTPException, OSError) as e:
                self.discard(conn)
                last_err = e
                if attempt == 0:
                    continue
                raise
        raise last_err or RuntimeError("backend connection failed")

    def close_all(self) -> None:
        with self._lock:
            pools = list(self._pools.values())
            self._pools.clear()
        for q in pools:
            while True:
                try:
                    c, _ = q.get_nowait()
                    self.discard(c)
                except queue.Empty:
                    break


class AgentGatewayManager:
    """Unified OpenAI + Ollama + LM Studio + Anthropic gateway with auto-wake & idle unload."""

    def __init__(
        self,
        get_model_status: Callable[[], dict],
        start_model_fn: Callable[[dict], dict],
        stop_model_fn: Callable[[], dict],
    ) -> None:
        self.get_model_status = get_model_status
        self.start_model_fn = start_model_fn
        self.stop_model_fn = stop_model_fn
        self.config = load_gateway_config()
        self._lock = threading.Lock()
        self._wake_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._auth_lock = threading.Lock()
        self._auth_failures: dict[str, list[float]] = {}
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._idle_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._started_at = 0.0
        self._last_activity = time.time()
        self._active_requests = 0
        self._total_requests = 0
        self._history: collections.deque[dict] = collections.deque(maxlen=60)
        self._pool = _BackendConnPool(maxsize=16)
        # Fast-path TTL caches to eliminate psutil / subprocess overhead on hot API paths
        self._ready_cache: dict = {"ts": 0.0, "ready": False, "port": int(self.config.get("backend_port") or 8081)}
        self._status_cache: dict = {"ts": 0.0, "data": None}
        self._resp_cache: dict[str, tuple[tuple, bytes]] = {}

    def check_auth_rate_limit(self, client_ip: str) -> bool:
        """Return True if client_ip is allowed to attempt authentication, False if rate-limited."""
        if client_ip in ("127.0.0.1", "::1"):
            return True
        now = time.monotonic()
        with self._auth_lock:
            hits = self._auth_failures.get(client_ip)
            if not hits:
                return True
            hits[:] = [t for t in hits if now - t < AUTH_FAIL_WINDOW_S]
            if not hits:
                self._auth_failures.pop(client_ip, None)
                return True
            return len(hits) < AUTH_FAIL_MAX

    def record_auth_failure(self, client_ip: str) -> None:
        if client_ip in ("127.0.0.1", "::1"):
            return
        now = time.monotonic()
        with self._auth_lock:
            hits = self._auth_failures.setdefault(client_ip, [])
            hits[:] = [t for t in hits if now - t < AUTH_FAIL_WINDOW_S]
            hits.append(now)
            if len(self._auth_failures) > 256:
                stale = [ip for ip, ts in self._auth_failures.items() if not ts or now - ts[-1] >= AUTH_FAIL_WINDOW_S]
                for ip in stale:
                    self._auth_failures.pop(ip, None)

    @property
    def running(self) -> bool:
        return self._httpd is not None and self._thread is not None and self._thread.is_alive()

    def start(self, override_cfg: dict | None = None) -> dict:
        with self._lock:
            if override_cfg:
                self.config = save_gateway_config({**self.config, **override_cfg})
            if self.running:
                return {"ok": True, "already_running": True, "gateway": self.status()}

            host = _normalize_bind_host(self.config.get("host"))
            port = int(self.config.get("port") or 11435)
            if not (1024 <= port <= 65535):
                return {"ok": False, "error": f"無效的閘道連接埠：{port}"}

            manager = self

            class Handler(_GatewayHTTPHandler):
                mgr = manager

            try:
                httpd = _FastThreadingHTTPServer((host, port), Handler)
            except OSError as e:
                return {"ok": False, "error": f"無法綁定 {host}:{port}（可能已被佔用）：{e}"}

            self._httpd = httpd
            self._stop_event.clear()
            self._started_at = time.time()
            self._last_activity = time.time()
            self._thread = threading.Thread(target=httpd.serve_forever, name="AgentGatewayHTTP", daemon=True)
            self._thread.start()

            if self._idle_thread is None or not self._idle_thread.is_alive():
                self._idle_thread = threading.Thread(target=self._idle_watcher, name="AgentGatewayIdle", daemon=True)
                self._idle_thread.start()

            return {"ok": True, "gateway": self.status()}

    def stop(self) -> dict:
        with self._lock:
            self._stop_event.set()
            if self._httpd is not None:
                try:
                    self._httpd.shutdown()
                    self._httpd.server_close()
                except Exception:
                    pass
                self._httpd = None
            self._thread = None
            self._pool.close_all()
            return {"ok": True, "gateway": self.status()}

    def update_config(self, new_cfg: dict, restart_if_running: bool = True) -> dict:
        was_running = self.running
        prev_host = _normalize_bind_host(self.config.get("host"))
        prev_port = self.config.get("port")
        self.config = save_gateway_config({**self.config, **new_cfg})
        self._resp_cache.clear()
        cur_host = _normalize_bind_host(self.config.get("host"))
        need_restart = was_running and restart_if_running and (
            cur_host != prev_host or self.config.get("port") != prev_port
        )
        if need_restart:
            self.stop()
            return self.start()
        return {"ok": True, "gateway": self.status()}

    def status(self, include_secret: bool = True) -> dict:
        host = _normalize_bind_host(self.config.get("host"))
        port = int(self.config.get("port") or 11435)
        lan_ips = get_lan_ips()
        is_lan = host == "0.0.0.0" or (not host.startswith("127."))
        if host == "0.0.0.0":
            lan_urls = [f"http://{ip}:{port}" for ip in lan_ips]
        elif is_lan:
            lan_urls = [f"http://{host}:{port}"]
        else:
            lan_urls = []
        primary_base = f"http://{host}:{port}" if (is_lan and host != "0.0.0.0") else f"http://127.0.0.1:{port}"
        idle_s = round(max(0.0, time.time() - self._last_activity), 1) if self.running else 0.0
        default_eff = _normalize_config_effort(self.config.get("default_reasoning_effort"))
        raw_key = str(self.config.get("api_key") or "")
        return {
            "running": self.running,
            "host": host,
            "port": port,
            "lan_enabled": is_lan,
            "lan_ips": lan_ips,
            "api_key_set": bool(raw_key),
            "api_key": raw_key if include_secret else "",
            "auto_wake": bool(self.config.get("auto_wake", True)),
            "idle_unload_min": int(self.config.get("idle_unload_min") or 0),
            "default_reasoning_effort": default_eff,
            "force_reasoning_effort": bool(self.config.get("force_reasoning_effort", False)),
            "reasoning_effort_levels": list(THINKING_LEVELS),
            "uptime_s": round(max(0.0, time.time() - self._started_at), 1) if self.running else 0.0,
            "idle_s": idle_s,
            "active_requests": self._active_requests,
            "total_requests": self._total_requests,
            "local_base": primary_base,
            "lan_bases": lan_urls,
            "endpoints": {
                "openai": f"{primary_base}/v1",
                "ollama": primary_base,
                "lmstudio": f"{primary_base}/v1",
                "anthropic": primary_base,
            },
        }

    def recent_requests(self) -> list[dict]:
        return list(self._history)

    def record_request(self, entry: dict) -> None:
        with self._stats_lock:
            self._last_activity = time.time()
            self._total_requests += 1
            self._history.appendleft(entry)

    def _inc_active(self, delta: int) -> None:
        with self._stats_lock:
            self._active_requests = max(0, self._active_requests + delta)

    def invalidate_cache(self) -> None:
        self._ready_cache["ts"] = 0.0
        self._status_cache["ts"] = 0.0
        self._resp_cache.clear()

    def cached_model_status(self, max_age_s: float = 3.0) -> dict:
        """Return model status with short TTL cache so /health and /v1/models never stall on psutil/ollama."""
        now = time.monotonic()
        cached = self._status_cache.get("data")
        if cached is not None and (now - self._status_cache["ts"]) < max_age_s:
            return cached
        st = self.get_model_status()
        self._status_cache["data"] = st
        self._status_cache["ts"] = now
        if st.get("state") == "running":
            self._ready_cache["ts"] = now
            self._ready_cache["ready"] = True
            self._ready_cache["port"] = int(st.get("port") or self.config.get("backend_port") or 8081)
        return st

    def _probe_backend_fast(self, port: int) -> bool:
        conn = None
        try:
            conn, resp = self._pool.request(port, "GET", "/health", timeout=0.6)
            data = resp.read()
            if resp.status == 200 and not resp.will_close:
                self._pool.release(port, conn)
            else:
                self._pool.discard(conn)
            if resp.status == 200:
                obj = json.loads(data.decode("utf-8", errors="ignore"))
                return obj.get("status") == "ok" and obj.get("loaded", True)
        except Exception:
            self._pool.discard(conn)
        return False

    def ensure_backend_ready(self) -> tuple[bool, int, bool, str]:
        """Returns (ready, backend_port, auto_woke, error_msg). Uses 2s fast-path cache to stay sub-ms."""
        now = time.monotonic()
        if self._ready_cache["ready"] and (now - self._ready_cache["ts"]) < 2.0:
            return True, int(self._ready_cache["port"]), False, ""

        fast_port = int(self._ready_cache.get("port") or self.config.get("backend_port") or 8081)
        if self._probe_backend_fast(fast_port):
            self._ready_cache["ts"] = now
            self._ready_cache["ready"] = True
            self._ready_cache["port"] = fast_port
            return True, fast_port, False, ""

        st = self.get_model_status()
        self._status_cache["data"] = st
        self._status_cache["ts"] = now
        bport = int(st.get("port") or self.config.get("backend_port") or 8081)
        if st.get("state") == "running":
            self._ready_cache.update({"ts": now, "ready": True, "port": bport})
            return True, bport, False, ""

        if st.get("state") == "stopped":
            if not self.config.get("auto_wake", True):
                return False, bport, False, "Inkling-2-Mini 模型尚未啟動，且已關閉自動喚醒功能。請先於控制台啟動模型。"

        with self._wake_lock:
            st = self.get_model_status()
            bport = int(st.get("port") or self.config.get("backend_port") or 8081)
            if st.get("state") == "running":
                self._ready_cache.update({"ts": time.monotonic(), "ready": True, "port": bport})
                return True, bport, False, ""
            auto_woke = False
            if st.get("state") == "stopped":
                res = self.start_model_fn({
                    "pack": self.config.get("default_pack", "SQ-10"),
                    "mode": self.config.get("default_mode", DEFAULT_GATEWAY_CONFIG["default_mode"]),
                    "context": int(self.config.get("default_context") or 32768),
                    "kv": self.config.get("default_kv", DEFAULT_GATEWAY_CONFIG["default_kv"]),
                    "chunk": int(self.config.get("default_chunk") or DEFAULT_GATEWAY_CONFIG["default_chunk"]),
                    "port": bport,
                })
                if not res.get("ok"):
                    return False, bport, False, str(res.get("error") or "自動喚醒模型失敗")
                auto_woke = True

            deadline = time.time() + 120.0
            while time.time() < deadline:
                if self._probe_backend_fast(bport):
                    self.invalidate_cache()
                    self._ready_cache.update({"ts": time.monotonic(), "ready": True, "port": bport})
                    return True, bport, auto_woke, ""
                st = self.get_model_status()
                if st.get("state") == "running":
                    rport = int(st.get("port") or bport)
                    self._ready_cache.update({"ts": time.monotonic(), "ready": True, "port": rport})
                    return True, rport, auto_woke, ""
                if st.get("state") == "stopped":
                    return False, bport, auto_woke, "模型啟動過程中意外停止，請查看引擎日誌。"
                time.sleep(0.25)
            return False, bport, auto_woke, "等待模型載入逾時（120 秒）。"

    def _idle_watcher(self) -> None:
        while not self._stop_event.wait(15.0):
            try:
                limit_min = int(self.config.get("idle_unload_min") or 0)
                if limit_min <= 0 or self._active_requests > 0:
                    continue
                if time.time() - self._last_activity < limit_min * 60:
                    continue
                st = self.get_model_status()
                if st.get("state") == "running":
                    self.stop_model_fn()
                    self.record_request({
                        "time": datetime.datetime.now().strftime("%H:%M:%S"),
                        "protocol": "System",
                        "method": "IDLE",
                        "path": f"自動釋放顯存（閒置 {limit_min} 分鐘）",
                        "client": "localhost",
                        "model": MODEL_PRIMARY,
                        "status": 200,
                        "prompt_tok": 0,
                        "gen_tok": 0,
                        "tps": 0.0,
                        "elapsed_s": 0.0,
                        "auto_woke": False,
                    })
            except Exception:
                pass


_ISO_CACHE: tuple[int, str] = (0, "")


def _fast_utc_iso() -> str:
    ns = time.time_ns()
    sec = ns // 1_000_000_000
    c_sec, c_str = _ISO_CACHE
    if sec != c_sec:
        c_str = datetime.datetime.fromtimestamp(sec, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        globals()["_ISO_CACHE"] = (sec, c_str)
    return f"{c_str}.{(ns % 1_000_000_000) // 1000:06d}Z"


class _GatewayHTTPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30
    mgr: AgentGatewayManager

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def log_message(self, format: str, *args) -> None:
        return

    def _cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Authorization, Content-Type, x-api-key, api-key, anthropic-version, anthropic-beta, x-thinking-level, x-reasoning-effort",
        )
        self.send_header("Access-Control-Max-Age", "86400")

    def _header_thinking_effort(self) -> str | None:
        return (
            self.headers.get("X-Thinking-Level")
            or self.headers.get("X-Reasoning-Effort")
            or None
        )

    @staticmethod
    def _normalize_path(raw_path: str) -> str:
        q = raw_path.find("?")
        path = raw_path[:q] if q != -1 else raw_path
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/") or "/"
        if path.startswith("/v1/v1/"):
            path = path[3:]
        return path

    def _send_raw_bytes(self, body: bytes, content_type: bytes, status: int = 200) -> None:
        """Write HTTP/1.1 status + headers + body in a single socket write with 1s cached Date."""
        reason = HTTPStatus(status).phrase if status != 200 else "OK"
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Server: StrataGateway\r\n"
            f"Date: "
        ).encode("ascii") + _fast_http_date() + b"\r\n" + _CORS_HEADERS_BLOCK + (
            b"Content-Type: " + content_type + b"\r\n"
            b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n"
        )
        self.wfile.write(head + body)
        self.wfile.flush()

    def _send_json(self, obj: dict, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False, separators=_COMPACT_SEPS).encode("utf-8")
        self._send_raw_bytes(body, b"application/json; charset=utf-8", status=status)

    def _send_text(self, text: str, status: int = 200) -> None:
        body = text.encode("utf-8")
        self._send_raw_bytes(body, b"text/plain; charset=utf-8", status=status)

    def _read_raw_body(self, max_bytes: int = MAX_REQUEST_BODY_BYTES) -> bytes | None:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            total = 0
            try:
                while True:
                    size_line = self.rfile.readline(128)
                    if not size_line:
                        break
                    chunk_len = int(size_line.split(b";", 1)[0].strip(), 16)
                    if chunk_len == 0:
                        self.rfile.readline(128)
                        break
                    if chunk_len < 0 or total + chunk_len > max_bytes:
                        self.close_connection = True
                        self._send_json({"error": {"message": f"Request body exceeds {max_bytes // (1024 * 1024)} MiB limit", "type": "invalid_request_error"}}, status=413)
                        return None
                    data = self.rfile.read(chunk_len)
                    self.rfile.read(2)  # trailing CRLF
                    chunks.append(data)
                    total += len(data)
            except (ValueError, OSError):
                self.close_connection = True
                self._send_json({"error": {"message": "Malformed chunked request body", "type": "invalid_request_error"}}, status=400)
                return None
            return b"".join(chunks)

        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return b""
        try:
            length = int(raw_len.strip())
        except ValueError:
            self.close_connection = True
            self._send_json({"error": {"message": "Invalid Content-Length header", "type": "invalid_request_error"}}, status=400)
            return None
        if length < 0:
            self.close_connection = True
            self._send_json({"error": {"message": "Negative Content-Length header", "type": "invalid_request_error"}}, status=400)
            return None
        if length > max_bytes:
            self.close_connection = True
            self._send_json({"error": {"message": f"Request body exceeds {max_bytes // (1024 * 1024)} MiB limit", "type": "invalid_request_error"}}, status=413)
            return None
        return self.rfile.read(length) if length > 0 else b""

    def _has_valid_auth(self) -> bool:
        expected = str(self.mgr.config.get("api_key") or "").strip()
        if not expected:
            return True
        exp_bytes = expected.encode("utf-8")
        candidates: list[str] = []
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            candidates.append(auth[7:].strip())
        if self.headers.get("x-api-key"):
            candidates.append((self.headers.get("x-api-key") or "").strip())
        if self.headers.get("api-key"):
            candidates.append((self.headers.get("api-key") or "").strip())
        for cand in candidates:
            if hmac.compare_digest(cand.encode("utf-8"), exp_bytes):
                return True
        return False

    def _check_auth(self) -> bool:
        client_ip = self.client_address[0]
        if not self.mgr.check_auth_rate_limit(client_ip):
            self._send_json({"error": {"message": "Too many failed authentication attempts; retry shortly", "type": "rate_limit_error"}}, status=429)
            return False
        if self._has_valid_auth():
            return True
        self.mgr.record_auth_failure(client_ip)
        self._send_json({"error": {"message": "Invalid or missing API key", "type": "authentication_error"}}, status=401)
        return False

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:
        self.send_response(HTTPStatus.OK)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        path = self._normalize_path(self.path)
        # Public probe endpoints (Ollama & health probes expect 200 without auth)
        if path == "/":
            return self._send_raw_bytes(_OLLAMA_ROOT_BYTES, b"text/plain; charset=utf-8")
        if path in ("/health", "/v1/health"):
            st = self.mgr.cached_model_status(max_age_s=2.0)
            authed = self._has_valid_auth()
            if not authed:
                ck = ("health_pub", st.get("state"), bool(self.mgr.config.get("auto_wake", True)))
                cached = self.mgr._resp_cache.get("health_pub")
                if cached and cached[0] == ck:
                    return self._send_raw_bytes(cached[1], b"application/json; charset=utf-8")
                body = json.dumps({
                    "status": "ok",
                    "gateway": "strata-inkling-open-gateway",
                    "model_state": st.get("state"),
                    "auto_wake": bool(self.mgr.config.get("auto_wake", True)),
                }, ensure_ascii=False, separators=_COMPACT_SEPS).encode("utf-8")
                self.mgr._resp_cache["health_pub"] = (ck, body)
                return self._send_raw_bytes(body, b"application/json; charset=utf-8")
            info = self._active_model_info(st)
            def_eff = _normalize_config_effort(self.mgr.config.get("default_reasoning_effort"))
            force_eff = bool(self.mgr.config.get("force_reasoning_effort", False))
            auto_wake = bool(self.mgr.config.get("auto_wake", True))
            ck = ("health_auth", st.get("state"), info["key"], info["ctx"], auto_wake, def_eff, force_eff)
            cached = self.mgr._resp_cache.get("health_auth")
            if cached and cached[0] == ck:
                return self._send_raw_bytes(cached[1], b"application/json; charset=utf-8")
            body = json.dumps({
                "status": "ok",
                "gateway": "strata-inkling-open-gateway",
                "model_state": st.get("state"),
                "model": info["key"],
                "max_context": info["ctx"],
                "auto_wake": auto_wake,
                "default_reasoning_effort": def_eff,
                "force_reasoning_effort": force_eff,
                "reasoning_effort_levels": list(THINKING_LEVELS),
            }, ensure_ascii=False, separators=_COMPACT_SEPS).encode("utf-8")
            self.mgr._resp_cache["health_auth"] = (ck, body)
            return self._send_raw_bytes(body, b"application/json; charset=utf-8")
        if path == "/api/version":
            return self._send_raw_bytes(_API_VERSION_BYTES, b"application/json; charset=utf-8")

        if not self._check_auth():
            return

        if path in ("/v1/models", "/models"):
            return self._handle_openai_models()
        if path.startswith("/v1/models/"):
            mid = urllib.parse.unquote(path[len("/v1/models/"):])
            return self._send_json(self._openai_model_obj(mid))
        if path in ("/api/v0/models", "/api/v1/models"):
            return self._handle_lmstudio_models()
        if path == "/props":
            return self._handle_props()
        if path == "/api/tags":
            return self._handle_ollama_tags()
        if path == "/api/ps":
            return self._handle_ollama_ps()

        self._send_json({"error": {"message": f"Unknown GET endpoint: {path}"}}, status=404)

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        path = self._normalize_path(self.path)

        if path == "/api/show":
            return self._handle_ollama_show()
        if path == "/api/chat":
            return self._handle_ollama_chat()
        if path == "/api/generate":
            return self._handle_ollama_generate()
        if path == "/v1/chat/completions":
            return self._proxy_inference("OpenAI", "/v1/chat/completions")
        if path == "/v1/completions":
            return self._handle_legacy_completions()
        if path == "/v1/responses":
            return self._proxy_inference("OpenAI-Responses", "/v1/responses")
        if path == "/v1/messages":
            return self._proxy_inference("Anthropic", "/v1/messages")
        if path == "/v1/messages/count_tokens":
            return self._proxy_count_tokens()

        self._send_json({"error": {"message": f"Unknown POST endpoint: {path}"}}, status=404)

    def _active_model_info(self, st: dict | None = None) -> dict:
        if st is None:
            st = self.mgr.cached_model_status(max_age_s=3.0)
        files = st.get("files") or {}
        health = st.get("health") or {}
        pack = files.get("model_pack") or self.mgr.config.get("default_pack") or "SQ-10"
        key = files.get("model_key") or MODEL_PRIMARY
        nbytes = int(files.get("model_bytes") or MODEL_BYTES)
        sha = str(files.get("model_sha") or MODEL_DIGEST)
        ctx = int(st.get("context") or 32768)
        vision = bool(health.get("images"))
        aliases = [key, f"{key}:latest", "inkling-2-mini", "inkling-2-mini:latest", "inkling", "strata"]
        dedup = []
        for a in aliases:
            if a not in dedup:
                dedup.append(a)
        return {
            "pack": pack,
            "key": key,
            "bytes": nbytes,
            "sha": sha,
            "ctx": ctx,
            "vision": vision,
            "aliases": dedup,
            "state": st.get("state"),
        }

    # ---------- Model Catalogs ----------
    def _openai_model_obj(self, model_id: str, info: dict | None = None) -> dict:
        if info is None:
            info = self._active_model_info()
        default_eff = _normalize_config_effort(self.mgr.config.get("default_reasoning_effort"))
        return {
            "id": model_id,
            "object": "model",
            "created": 1763900000,
            "owned_by": "strata-inkling",
            "max_model_len": info["ctx"],
            "context_length": info["ctx"],
            "max_context_length": info["ctx"],
            "meta": {"n_ctx": info["ctx"]},
            "reasoning": True,
            "thinking": True,
            "architecture": {
                "input_modalities": ["text", "image"] if info["vision"] else ["text"],
                "output_modalities": ["text"],
            },
            "capabilities": {
                "reasoning": True,
                "thinking": True,
                "tools": True,
                "function_calling": True,
                "structured_outputs": True,
                "vision": info["vision"],
                "supports": {
                    "reasoning_effort": True,
                    "thinking": True,
                    "tool_calls": True,
                    "parallel_tool_calls": True,
                    "structured_outputs": True,
                    "vision": info["vision"],
                },
            },
            "supported_parameters": [
                "reasoning",
                "include_reasoning",
                "reasoning_effort",
                "thinking",
                "thinking_level",
                "enable_thinking",
                "tools",
                "tool_choice",
                "response_format",
                "temperature",
                "top_p",
                "top_k",
                "max_tokens",
                "max_completion_tokens",
                "stop",
                "seed",
            ],
            "supported_reasoning_levels": [dict(item) for item in SUPPORTED_REASONING_LEVELS],
            "reasoning_levels": list(THINKING_LEVELS),
            "reasoning_effort_levels": list(THINKING_LEVELS),
            "default_reasoning_effort": default_eff,
        }

    def _handle_openai_models(self) -> None:
        info = self._active_model_info()
        def_eff = _normalize_config_effort(self.mgr.config.get("default_reasoning_effort"))
        ck = (info["key"], info["ctx"], info["vision"], def_eff)
        cached = self.mgr._resp_cache.get("openai_models")
        if cached and cached[0] == ck:
            return self._send_raw_bytes(cached[1], b"application/json; charset=utf-8")
        data = [self._openai_model_obj(m, info=info) for m in info["aliases"]]
        body = json.dumps({"object": "list", "data": data}, ensure_ascii=False, separators=_COMPACT_SEPS).encode("utf-8")
        self.mgr._resp_cache["openai_models"] = (ck, body)
        self._send_raw_bytes(body, b"application/json; charset=utf-8")

    def _handle_lmstudio_models(self) -> None:
        info = self._active_model_info()
        state = "loaded" if info["state"] == "running" else "not-loaded"
        def_eff = _normalize_config_effort(self.mgr.config.get("default_reasoning_effort"))
        ck = (info["key"], info["pack"], info["ctx"], info["vision"], state, def_eff)
        cached = self.mgr._resp_cache.get("lmstudio_models")
        if cached and cached[0] == ck:
            return self._send_raw_bytes(cached[1], b"application/json; charset=utf-8")
        ctx = info["ctx"]
        caps = ["tool_use", "reasoning"]
        if info["vision"]:
            caps.append("vision")
        body = json.dumps({
            "object": "list",
            "data": [
                {
                    "id": info["key"],
                    "object": "model",
                    "type": "llm",
                    "publisher": "thinkingmachines / strata",
                    "arch": "inkling2_loop",
                    "compatibility_type": "strata",
                    "quantization": info["pack"],
                    "state": state,
                    "max_context_length": ctx,
                    "loaded_context_length": ctx if state == "loaded" else 0,
                    "capabilities": caps,
                    "reasoning": True,
                    "reasoning_effort_levels": list(THINKING_LEVELS),
                    "default_reasoning_effort": def_eff,
                }
            ],
        }, ensure_ascii=False, separators=_COMPACT_SEPS).encode("utf-8")
        self.mgr._resp_cache["lmstudio_models"] = (ck, body)
        self._send_raw_bytes(body, b"application/json; charset=utf-8")

    def _handle_props(self) -> None:
        """Proxy llama.cpp/Strata /props when backend is running, or return lightweight caps without waking."""
        st = self.mgr.cached_model_status(max_age_s=2.0)
        bport = int(st.get("port") or self.mgr.config.get("backend_port") or 8081)
        if st.get("state") == "running":
            conn = None
            reusable = False
            try:
                conn, resp = self.mgr._pool.request(bport, "GET", "/props", timeout=3.0)
                data = resp.read()
                reusable = not resp.will_close
                if resp.status == 200:
                    self.send_response(200)
                    self._cors_headers()
                    self.send_header("Content-Type", resp.getheader("Content-Type") or "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
            except Exception:
                pass
            finally:
                if conn is not None:
                    if reusable:
                        self.mgr._pool.release(bport, conn)
                    else:
                        self.mgr._pool.discard(conn)
        info = self._active_model_info(st)
        self._send_json({
            "default_generation_settings": {
                "n_ctx": info["ctx"],
                "params": {"temperature": 1.0, "n_predict": -1},
            },
            "total_slots": 1,
            "model_alias": info["key"],
            "chat_template_caps": {
                "supports_tools": True,
                "supports_tool_calls": True,
                "supports_system_role": True,
                "supports_parallel_tool_calls": True,
                "supports_preserve_reasoning": True,
            },
            "modalities": {"vision": info["vision"]},
            "is_sleeping": info["state"] != "running",
            "reasoning_effort_levels": list(THINKING_LEVELS),
            "default_reasoning_effort": _normalize_config_effort(self.mgr.config.get("default_reasoning_effort")),
        })

    def _ollama_model_entry(self, name: str, info: dict | None = None) -> dict:
        if info is None:
            info = self._active_model_info()
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "name": name,
            "model": name,
            "modified_at": now_iso,
            "size": info["bytes"],
            "digest": info["sha"],
            "details": {
                "parent_model": "",
                "format": "strata",
                "family": "inkling2",
                "families": ["inkling2"],
                "parameter_size": "26.4B",
                "quantization_level": info["pack"],
            },
        }

    def _handle_ollama_tags(self) -> None:
        info = self._active_model_info()
        sec = int(time.time())
        ck = (info["key"], info["pack"], info["bytes"], info["sha"], sec)
        cached = self.mgr._resp_cache.get("ollama_tags")
        if cached and cached[0] == ck:
            return self._send_raw_bytes(cached[1], b"application/json; charset=utf-8")
        body = json.dumps({
            "models": [
                self._ollama_model_entry("inkling-2-mini:latest", info=info),
                self._ollama_model_entry(f"{info['key']}:latest", info=info),
            ]
        }, ensure_ascii=False, separators=_COMPACT_SEPS).encode("utf-8")
        self.mgr._resp_cache["ollama_tags"] = (ck, body)
        self._send_raw_bytes(body, b"application/json; charset=utf-8")

    def _handle_ollama_ps(self) -> None:
        info = self._active_model_info()
        if info["state"] != "running":
            return self._send_json({"models": []})
        exp = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        entry = self._ollama_model_entry("inkling-2-mini:latest", info=info)
        entry["size_vram"] = int(info["bytes"] * 1.08)
        entry["expires_at"] = exp
        entry["context_length"] = info["ctx"]
        self._send_json({"models": [entry]})

    def _handle_ollama_show(self) -> None:
        info = self._active_model_info()
        ctx = info["ctx"]
        caps = ["completion", "tools", "thinking"]
        if info["vision"]:
            caps.append("vision")
        self._send_json({
            "modelfile": f"# Strata Inkling-2-Mini {info['pack']} (Strata native)\nFROM Inkling-2-Mini-{info['pack']}.strata",
            "parameters": f"num_ctx {ctx}\ntemperature 1.0",
            "template": "{{ .Prompt }}",
            "details": {
                "parent_model": "",
                "format": "strata",
                "family": "inkling2",
                "families": ["inkling2"],
                "parameter_size": "26.4B",
                "quantization_level": info["pack"],
            },
            "model_info": {
                "general.architecture": "inkling2",
                "general.parameter_count": 26400000000,
                "inkling2.context_length": ctx,
                "inkling2.reasoning_effort_levels": list(THINKING_LEVELS),
            },
            "capabilities": caps,
        })

    # ---------- Thinking Level Resolution Across All Protocols ----------
    def _resolve_thinking(self, req_obj: dict) -> tuple[str | float | None, int | None, str]:
        """Return (applied_effort_or_None, explicit_budget, source).
        source is one of: 'force', 'client', 'default', 'server'.
        When applied_effort is None (source == 'server'), Strata backend uses its own default or shared Chat settings."""
        cfg_default = _normalize_config_effort(self.mgr.config.get("default_reasoning_effort"))
        force_default = bool(self.mgr.config.get("force_reasoning_effort", False))
        explicit_effort, explicit_budget = _extract_request_thinking(req_obj, self._header_thinking_effort())

        if force_default:
            return cfg_default, None if cfg_default == "none" else explicit_budget, "force"
        if explicit_effort is not None:
            return explicit_effort, explicit_budget, "client"
        if cfg_default != "none":
            return cfg_default, explicit_budget, "default"
        return None, explicit_budget, "server"

    def _apply_thinking_to_body(self, body_obj: dict, proto_label: str) -> tuple[bool, str, str]:
        """Normalize incoming client thinking parameters and apply gateway default/force policy in place.
        Returns (modified, thinking_display, thinking_source)."""
        applied_effort, explicit_budget, source = self._resolve_thinking(body_obj)
        force_default = source == "force"
        if applied_effort is None:
            return False, "none", source

        modified = False
        if proto_label == "OpenAI":
            body_obj["reasoning_effort"] = applied_effort
            modified = True
            rs = body_obj.get("reasoning")
            if isinstance(rs, dict):
                if force_default or "effort" not in rs:
                    body_obj["reasoning"] = {**rs, "effort": applied_effort}
            elif "reasoning" in body_obj:
                body_obj.pop("reasoning", None)
            ctk = body_obj.get("chat_template_kwargs")
            if isinstance(ctk, dict) and force_default:
                new_ctk = dict(ctk)
                new_ctk["enable_thinking"] = applied_effort != "none"
                new_ctk["reasoning_effort"] = applied_effort
                new_ctk.pop("thinking_mode", None)
                body_obj["chat_template_kwargs"] = new_ctk
            if explicit_budget is not None and explicit_budget > 0 and applied_effort != "none" and not force_default:
                if body_obj.get("reasoning_budget_tokens") is None:
                    body_obj["reasoning_budget_tokens"] = explicit_budget
            if force_default and applied_effort == "none":
                body_obj.pop("reasoning_budget_tokens", None)

        elif proto_label == "OpenAI-Responses":
            rs = dict(body_obj["reasoning"]) if isinstance(body_obj.get("reasoning"), dict) else {}
            rs["effort"] = applied_effort
            body_obj["reasoning"] = rs
            modified = True
            if explicit_budget is not None and explicit_budget > 0 and applied_effort != "none" and not force_default:
                if body_obj.get("reasoning_budget_tokens") is None:
                    body_obj["reasoning_budget_tokens"] = explicit_budget
            if force_default and applied_effort == "none":
                body_obj.pop("reasoning_budget_tokens", None)

        elif proto_label == "Anthropic":
            th = body_obj.get("thinking")
            oc = body_obj.get("output_config")
            has_native_th = isinstance(th, dict) and (
                str(th.get("type") or "").lower() in ("disabled", "enabled", "adaptive")
                or th.get("budget_tokens") is not None
            )
            has_native_oc = isinstance(oc, dict) and oc.get("effort") not in (None, "")
            has_nested_effort = isinstance(th, dict) and any(th.get(k) not in (None, "") for k in ("effort", "level"))
            if not force_default and source == "client" and (has_native_th or has_native_oc) and not has_nested_effort:
                # Native Anthropic thinking / output_config is already understood directly by Strata
                modified = False
            elif applied_effort == "none":
                body_obj["thinking"] = {"type": "disabled"}
                if isinstance(oc, dict):
                    new_oc = dict(oc)
                    new_oc.pop("effort", None)
                    if new_oc:
                        body_obj["output_config"] = new_oc
                    else:
                        body_obj.pop("output_config", None)
                if force_default:
                    body_obj.pop("reasoning_budget_tokens", None)
                modified = True
            else:
                new_oc = dict(oc) if isinstance(oc, dict) else {}
                new_oc["effort"] = applied_effort
                body_obj["output_config"] = new_oc
                if isinstance(th, dict) and str(th.get("type") or "").lower() == "disabled":
                    body_obj["thinking"] = {"type": "enabled"}
                if explicit_budget is not None and explicit_budget > 0 and not force_default:
                    if body_obj.get("reasoning_budget_tokens") is None:
                        body_obj["reasoning_budget_tokens"] = explicit_budget
                modified = True

        return modified, str(applied_effort), source

    def _begin_stream(self, status_code: int, content_type: str) -> tuple[Callable[[bytes], None], Callable[[], None]]:
        """Start an HTTP streaming response using HTTP/1.1 Transfer-Encoding: chunked Keep-Alive when supported,
        eliminating TCP reconnect overhead across multi-turn Agent tool calls."""
        conn_hdr = (self.headers.get("Connection") or "").lower()
        use_chunked = self.request_version >= "HTTP/1.1" and "close" not in conn_hdr
        self.send_response(status_code)
        self._cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        w_write = self.wfile.write
        w_flush = self.wfile.flush
        if use_chunked:
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            def write_chunk(data: bytes) -> None:
                if not data:
                    return
                w_write(b"%x\r\n%s\r\n" % (len(data), data))
                w_flush()

            def finish_stream() -> None:
                w_write(b"0\r\n\r\n")
                w_flush()

            return write_chunk, finish_stream

        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def write_raw(data: bytes) -> None:
            if not data:
                return
            w_write(data)
            w_flush()

        def finish_raw() -> None:
            return

        return write_raw, finish_raw

    @staticmethod
    def _extract_sse_metrics(line: bytes, prompt_tok: int, gen_tok: int, tps: float) -> tuple[int, int, float]:
        if line.startswith(b"data:") and (b'"usage"' in line or b'"timings"' in line):
            payload = line[5:].strip()
            if payload and payload != b"[DONE]":
                try:
                    ev = json.loads(payload.decode("utf-8", errors="ignore"))
                    if isinstance(ev, dict):
                        u = ev.get("usage")
                        if isinstance(u, dict):
                            prompt_tok = int(u.get("prompt_tokens") or u.get("input_tokens") or prompt_tok)
                            gen_tok = int(u.get("completion_tokens") or u.get("output_tokens") or gen_tok)
                        tm = ev.get("timings")
                        if isinstance(tm, dict) and tm.get("predicted_per_second"):
                            tps = float(tm["predicted_per_second"])
                except Exception:
                    pass
        return prompt_tok, gen_tok, tps

    def _proxy_count_tokens(self) -> None:
        """Proxy Anthropic POST /v1/messages/count_tokens with the same thinking normalization & vision sanitization."""
        raw = self._read_raw_body()
        if raw is None:
            return
        try:
            body_obj = json.loads(raw) if raw else {}
            if isinstance(body_obj, dict):
                if _raw_may_contain_vision(raw):
                    vis_err = _sanitize_vision_sources(body_obj)
                    if vis_err:
                        return self._send_json({"error": {"message": vis_err, "type": "invalid_request_error"}}, status=400)
                modified, _, _ = self._apply_thinking_to_body(body_obj, "Anthropic")
                if modified:
                    raw = json.dumps(body_obj, ensure_ascii=False, separators=_COMPACT_SEPS).encode("utf-8")
        except Exception:
            pass
        ok, bport, _, err = self.mgr.ensure_backend_ready()
        if not ok:
            return self._send_json({"error": {"message": err, "type": "service_unavailable"}}, status=503)
        conn: http.client.HTTPConnection | None = None
        reusable = False
        try:
            fwd_headers = {"Content-Type": self.headers.get("Content-Type") or "application/json"}
            for h in ("anthropic-version", "anthropic-beta", "Accept"):
                if self.headers.get(h):
                    fwd_headers[h] = self.headers.get(h)
            conn, resp = self.mgr._pool.request(
                bport, "POST", "/v1/messages/count_tokens", body=raw, headers=fwd_headers, timeout=60.0
            )
            data = resp.read()
            reusable = not resp.will_close
            self.send_response(resp.status)
            self._cors_headers()
            self.send_header("Content-Type", resp.getheader("Content-Type") or "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            self.mgr.invalidate_cache()
            self._send_json({"error": {"message": "Upstream count_tokens backend unavailable", "type": "api_error"}}, status=502)
        finally:
            if conn is not None:
                if reusable:
                    self.mgr._pool.release(bport, conn)
                else:
                    self.mgr._pool.discard(conn)

    # ---------- OpenAI / Anthropic / Responses Pass-Through Proxy ----------
    def _proxy_inference(self, proto_label: str, backend_path: str) -> None:
        t0 = time.perf_counter()
        raw = self._read_raw_body()
        if raw is None:
            return
        req_model = MODEL_PRIMARY
        is_stream = False
        thinking_label = "none"
        thinking_source = "server"
        try:
            body_obj = json.loads(raw) if raw else {}
            if isinstance(body_obj, dict):
                if _raw_may_contain_vision(raw):
                    vis_err = _sanitize_vision_sources(body_obj)
                    if vis_err:
                        self._send_json({"error": {"message": vis_err, "type": "invalid_request_error"}}, status=400)
                        return
                req_model = str(body_obj.get("model") or MODEL_PRIMARY)[:120]
                is_stream = bool(body_obj.get("stream"))
                modified, thinking_label, thinking_source = self._apply_thinking_to_body(body_obj, proto_label)
                # Ensure usage & timings come back on OpenAI stream when client didn't object
                if proto_label == "OpenAI" and is_stream and "stream_options" not in body_obj:
                    if not modified:
                        spliced = _splice_stream_options(raw)
                        if spliced is not None:
                            raw = spliced
                        else:
                            body_obj["stream_options"] = {"include_usage": True}
                            modified = True
                    else:
                        body_obj["stream_options"] = {"include_usage": True}
                if modified:
                    raw = json.dumps(body_obj, ensure_ascii=False, separators=_COMPACT_SEPS).encode("utf-8")
        except Exception:
            body_obj = {}

        self.mgr._inc_active(1)
        auto_woke = False
        prompt_tok = 0
        gen_tok = 0
        tps = 0.0
        status_code = 500
        headers_sent = False
        conn: http.client.HTTPConnection | None = None
        reusable = False
        bport = int(self.mgr.config.get("backend_port") or 8081)
        try:
            ok, bport, auto_woke, err = self.mgr.ensure_backend_ready()
            if not ok:
                status_code = 503
                self._send_json({"error": {"message": err, "type": "service_unavailable"}}, status=503)
                return

            fwd_headers = {"Content-Type": self.headers.get("Content-Type") or "application/json"}
            for h in ("anthropic-version", "anthropic-beta", "Accept"):
                if self.headers.get(h):
                    fwd_headers[h] = self.headers.get(h)

            conn, resp = self.mgr._pool.request(
                bport, "POST", backend_path, body=raw, headers=fwd_headers, timeout=300.0
            )
            status_code = resp.status
            ctype = resp.getheader("Content-Type") or "application/json"

            if status_code >= 400:
                err_bytes = resp.read()
                reusable = not resp.will_close
                headers_sent = True
                self.send_response(status_code)
                self._cors_headers()
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(err_bytes)))
                self.end_headers()
                self.wfile.write(err_bytes)
                return

            if "text/event-stream" in ctype.lower() or is_stream:
                headers_sent = True
                write_chunk, finish_stream = self._begin_stream(status_code, ctype)
                read_fn = resp.read1 if hasattr(resp, "read1") else resp.read
                tail_buf = b""
                while True:
                    chunk = read_fn(65536)
                    if not chunk:
                        break
                    write_chunk(chunk)
                    # Zero-allocation hot path: only split lines when usage/timings markers appear
                    # (typically 1-2 times at the end of the stream); otherwise track only trailing fragment.
                    if b'"usage"' in chunk or b'"timings"' in chunk or (
                        tail_buf and (b'"usage"' in tail_buf or b'"timings"' in tail_buf or b'"usage"' in (tail_buf + chunk[:32]) or b'"timings"' in (tail_buf + chunk[:32]))
                    ):
                        combined = tail_buf + chunk
                        if b"\n" in combined:
                            lines = combined.split(b"\n")
                            tail_buf = lines.pop()
                            for ln in lines:
                                if b'"usage"' in ln or b'"timings"' in ln:
                                    prompt_tok, gen_tok, tps = self._extract_sse_metrics(ln.strip(), prompt_tok, gen_tok, tps)
                        elif len(combined) < 65536:
                            tail_buf = combined
                        else:
                            tail_buf = b""
                    else:
                        nl = chunk.rfind(b"\n")
                        if nl != -1:
                            tail_buf = chunk[nl + 1:]
                        elif len(tail_buf) + len(chunk) < 4096:
                            tail_buf += chunk
                        else:
                            tail_buf = chunk[-256:]
                if tail_buf and (b'"usage"' in tail_buf or b'"timings"' in tail_buf):
                    prompt_tok, gen_tok, tps = self._extract_sse_metrics(tail_buf.strip(), prompt_tok, gen_tok, tps)
                finish_stream()
                reusable = (not resp.will_close) and resp.isclosed()
            else:
                data = resp.read()
                reusable = not resp.will_close
                try:
                    obj = json.loads(data.decode("utf-8", errors="ignore"))
                    if isinstance(obj, dict):
                        u = obj.get("usage") or {}
                        prompt_tok = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
                        gen_tok = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
                        tm = obj.get("timings") or {}
                        if tm.get("predicted_per_second"):
                            tps = float(tm["predicted_per_second"])
                except Exception:
                    pass
                headers_sent = True
                self.send_response(status_code)
                self._cors_headers()
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        except Exception:
            self.mgr.invalidate_cache()
            status_code = 502
            if headers_sent:
                self.close_connection = True
            else:
                try:
                    self._send_json({"error": {"message": "Upstream inference backend connection failed", "type": "api_error"}}, status=502)
                except Exception:
                    self.close_connection = True
        finally:
            if conn is not None:
                if reusable:
                    self.mgr._pool.release(bport, conn)
                else:
                    self.mgr._pool.discard(conn)
            self.mgr._inc_active(-1)
            dt = time.perf_counter() - t0
            if tps == 0.0 and gen_tok > 0 and dt > 0:
                tps = gen_tok / dt
            self.mgr.record_request({
                "time": datetime.datetime.now().strftime("%H:%M:%S"),
                "protocol": proto_label,
                "method": "POST",
                "path": backend_path,
                "client": self.client_address[0],
                "model": req_model,
                "thinking": thinking_label,
                "thinking_source": thinking_source,
                "status": status_code,
                "prompt_tok": prompt_tok,
                "gen_tok": gen_tok,
                "tps": round(tps, 1),
                "elapsed_s": round(dt, 2),
                "auto_woke": auto_woke,
            })

    # ---------- Legacy OpenAI /v1/completions Adapter ----------
    def _handle_legacy_completions(self) -> None:
        t0 = time.perf_counter()
        raw = self._read_raw_body()
        if raw is None:
            return
        try:
            req_obj = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            return self._send_json({"error": {"message": "Invalid JSON"}}, status=400)

        prompt = req_obj.get("prompt", "")
        if isinstance(prompt, list):
            prompt = "\n".join(str(x) for x in prompt)
        model = str(req_obj.get("model") or MODEL_PRIMARY)[:120]
        stream = bool(req_obj.get("stream"))

        active_key = self._active_model_info()["key"]
        chat_payload: dict = {
            "model": active_key,
            "messages": [{"role": "user", "content": str(prompt)}],
            "stream": stream,
        }
        for k in ("max_tokens", "temperature", "top_p", "stop"):
            if k in req_obj and req_obj[k] is not None:
                chat_payload[k] = req_obj[k]
        applied_effort, explicit_budget, thinking_source = self._resolve_thinking(req_obj)
        thinking_label = str(applied_effort if applied_effort is not None else "none")
        if applied_effort is not None:
            chat_payload["reasoning_effort"] = applied_effort
            if explicit_budget is not None and explicit_budget > 0 and applied_effort != "none":
                chat_payload["reasoning_budget_tokens"] = explicit_budget
        if stream:
            chat_payload["stream_options"] = {"include_usage": True}

        self.mgr._inc_active(1)
        auto_woke = False
        prompt_tok = gen_tok = 0
        tps = 0.0
        status_code = 200
        headers_sent = False
        conn: http.client.HTTPConnection | None = None
        reusable = False
        bport = int(self.mgr.config.get("backend_port") or 8081)
        try:
            ok, bport, auto_woke, err = self.mgr.ensure_backend_ready()
            if not ok:
                status_code = 503
                return self._send_json({"error": {"message": err}}, status=503)

            body_bytes = json.dumps(chat_payload, ensure_ascii=False).encode("utf-8")
            conn, resp = self.mgr._pool.request(
                bport, "POST", "/v1/chat/completions",
                body=body_bytes, headers={"Content-Type": "application/json"}, timeout=300.0,
            )
            if stream:
                headers_sent = True
                write_chunk, finish_stream = self._begin_stream(200, "text/event-stream; charset=utf-8")
                created_ts = int(time.time())
                read_fn = resp.read1 if hasattr(resp, "read1") else resp.read
                tail_buf = b""
                done_seen = False
                while True:
                    raw_chunk = read_fn(32768)
                    if not raw_chunk:
                        break
                    if done_seen:
                        continue
                    combined = tail_buf + raw_chunk
                    lines = combined.split(b"\n")
                    tail_buf = lines.pop()
                    out_batch: list[bytes] = []
                    for raw_line in lines:
                        if not raw_line.startswith(b"data:"):
                            continue
                        pl = raw_line[5:].strip()
                        if not pl:
                            continue
                        if pl == b"[DONE]":
                            out_batch.append(b"data: [DONE]\n\n")
                            done_seen = True
                            break
                        ev = json.loads(pl)
                        u = ev.get("usage")
                        if isinstance(u, dict):
                            prompt_tok = int(u.get("prompt_tokens") or prompt_tok)
                            gen_tok = int(u.get("completion_tokens") or gen_tok)
                        tm = ev.get("timings")
                        if isinstance(tm, dict) and tm.get("predicted_per_second"):
                            tps = float(tm["predicted_per_second"])
                        ch = ev.get("choices") or []
                        text = ((ch[0].get("delta") or {}).get("content") or "") if ch else ""
                        fin = ch[0].get("finish_reason") if ch else None
                        out = {
                            "id": ev.get("id", "cmpl-strata"),
                            "object": "text_completion",
                            "created": created_ts,
                            "model": model,
                            "choices": [{"text": text, "index": 0, "finish_reason": fin}],
                        }
                        out_batch.append(b"data: " + json.dumps(out, ensure_ascii=False, separators=_COMPACT_SEPS).encode("utf-8") + b"\n\n")
                    if out_batch:
                        write_chunk(b"".join(out_batch))
                finish_stream()
                reusable = (not resp.will_close) and resp.isclosed()
            else:
                obj = json.loads(resp.read().decode("utf-8"))
                reusable = not resp.will_close
                u = obj.get("usage") or {}
                prompt_tok = int(u.get("prompt_tokens") or 0)
                gen_tok = int(u.get("completion_tokens") or 0)
                tm = obj.get("timings") or {}
                if tm.get("predicted_per_second"):
                    tps = float(tm["predicted_per_second"])
                ch = (obj.get("choices") or [{}])[0]
                content = (ch.get("message") or {}).get("content") or ""
                headers_sent = True
                self._send_json({
                    "id": obj.get("id", "cmpl-strata"),
                    "object": "text_completion",
                    "created": int(time.time()),
                    "model": model,
                    "choices": [{"text": content, "index": 0, "finish_reason": ch.get("finish_reason") or "stop"}],
                    "usage": u,
                })
        except Exception:
            self.mgr.invalidate_cache()
            status_code = 502
            if headers_sent:
                self.close_connection = True
            else:
                self._send_json({"error": {"message": "Upstream inference backend connection failed"}}, status=502)
        finally:
            if conn is not None:
                if reusable:
                    self.mgr._pool.release(bport, conn)
                else:
                    self.mgr._pool.discard(conn)
            self.mgr._inc_active(-1)
            dt = time.perf_counter() - t0
            self.mgr.record_request({
                "time": datetime.datetime.now().strftime("%H:%M:%S"),
                "protocol": "OpenAI-Legacy",
                "method": "POST",
                "path": "/v1/completions",
                "client": self.client_address[0],
                "model": model,
                "thinking": thinking_label,
                "thinking_source": thinking_source,
                "status": status_code,
                "prompt_tok": prompt_tok,
                "gen_tok": gen_tok,
                "tps": round(tps or (gen_tok / dt if dt > 0 else 0.0), 1),
                "elapsed_s": round(dt, 2),
                "auto_woke": auto_woke,
            })

    # ---------- Ollama /api/chat & /api/generate Adapters ----------
    def _ollama_to_openai_chat(self, req_obj: dict, is_generate: bool) -> tuple[dict, str, str]:
        opts = req_obj.get("options") if isinstance(req_obj.get("options"), dict) else {}
        if is_generate:
            raw_msgs: list = []
            if req_obj.get("system"):
                raw_msgs.append({"role": "system", "content": str(req_obj["system"])})
            user_msg: dict = {"role": "user", "content": str(req_obj.get("prompt") or "")}
            if isinstance(req_obj.get("images"), list) and req_obj["images"]:
                user_msg["images"] = req_obj["images"]
            raw_msgs.append(user_msg)
        else:
            raw_msgs = list(req_obj.get("messages") or [])

        # Normalize Ollama multi-turn history (thinking -> reasoning_content, tool_calls dict -> JSON str,
        # images -> data:image/png;base64) to preserve Strata's prefix KV cache across turns.
        msgs: list[dict] = []
        for idx, m in enumerate(raw_msgs):
            if not isinstance(m, dict):
                continue
            nm = dict(m)
            if nm.get("thinking") and "reasoning_content" not in nm:
                nm["reasoning_content"] = str(nm.pop("thinking"))
            else:
                nm.pop("thinking", None)
            if isinstance(nm.get("tool_calls"), list):
                oai_tcs = []
                for tidx, tc in enumerate(nm["tool_calls"]):
                    if not isinstance(tc, dict):
                        continue
                    fn = dict(tc.get("function") or {})
                    raw_args = fn.get("arguments")
                    arg_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args if raw_args is not None else {}, ensure_ascii=False)
                    oai_tcs.append({
                        "id": tc.get("id") or f"call_{idx}_{tidx}",
                        "type": "function",
                        "function": {"name": str(fn.get("name") or ""), "arguments": arg_str},
                    })
                nm["tool_calls"] = oai_tcs
            imgs = nm.pop("images", None)
            if isinstance(imgs, list) and imgs:
                parts: list[dict] = []
                txt = nm.get("content")
                if txt:
                    parts.append({"type": "text", "text": str(txt)})
                for im in imgs:
                    b64 = str(im).strip()
                    uri = b64 if b64.lower().startswith("data:image/") else f"data:image/png;base64,{b64}"
                    parts.append({"type": "image_url", "image_url": {"url": uri}})
                nm["content"] = parts
            msgs.append(nm)

        stream = req_obj.get("stream", True) is not False
        payload: dict = {
            "model": self._active_model_info()["key"],
            "messages": msgs,
            "stream": stream,
        }
        if stream:
            payload["stream_options"] = {"include_usage": True}
        if "temperature" in opts:
            payload["temperature"] = opts["temperature"]
        if "top_p" in opts:
            payload["top_p"] = opts["top_p"]
        if "top_k" in opts:
            payload["top_k"] = opts["top_k"]
        if "seed" in opts:
            payload["seed"] = opts["seed"]
        if "repeat_penalty" in opts:
            payload["repeat_penalty"] = opts["repeat_penalty"]
        if "num_predict" in opts and int(opts["num_predict"]) > 0:
            payload["max_tokens"] = int(opts["num_predict"])
        if "stop" in opts:
            payload["stop"] = opts["stop"]
        if req_obj.get("tools"):
            payload["tools"] = req_obj["tools"]
        if req_obj.get("format") == "json":
            payload["response_format"] = {"type": "json_object"}
        applied_effort, explicit_budget, thinking_source = self._resolve_thinking(req_obj)
        thinking_label = str(applied_effort if applied_effort is not None else "none")
        if applied_effort is not None:
            payload["reasoning_effort"] = applied_effort
            if explicit_budget is not None and explicit_budget > 0 and applied_effort != "none":
                payload["reasoning_budget_tokens"] = explicit_budget
        return payload, thinking_label, thinking_source

    def _run_ollama_adapter(self, is_generate: bool) -> None:
        t0 = time.perf_counter()
        raw = self._read_raw_body()
        if raw is None:
            return
        try:
            req_obj = json.loads(raw) if raw else {}
        except Exception:
            return self._send_json({"error": "invalid json"}, status=400)
        if not isinstance(req_obj, dict):
            return self._send_json({"error": "invalid json object"}, status=400)

        if _raw_may_contain_vision(raw):
            vis_err = _sanitize_vision_sources(req_obj)
            if vis_err:
                return self._send_json({"error": vis_err}, status=400)

        req_model = str(req_obj.get("model") or "inkling-2-mini:latest")[:120]
        stream = req_obj.get("stream", True) is not False
        chat_payload, thinking_label, thinking_source = self._ollama_to_openai_chat(req_obj, is_generate=is_generate)
        endpoint_path = "/api/generate" if is_generate else "/api/chat"

        self.mgr._inc_active(1)
        auto_woke = False
        prompt_tok = gen_tok = 0
        prompt_ms = gen_ms = 0.0
        tps = 0.0
        status_code = 200
        headers_sent = False
        conn: http.client.HTTPConnection | None = None
        reusable = False
        bport = int(self.mgr.config.get("backend_port") or 8081)
        try:
            ok, bport, auto_woke, err = self.mgr.ensure_backend_ready()
            if not ok:
                status_code = 503
                return self._send_json({"error": err}, status=503)

            body_bytes = json.dumps(chat_payload, ensure_ascii=False, separators=_COMPACT_SEPS).encode("utf-8")
            conn, resp = self.mgr._pool.request(
                bport, "POST", "/v1/chat/completions",
                body=body_bytes, headers={"Content-Type": "application/json"}, timeout=300.0,
            )
            if stream:
                headers_sent = True
                write_chunk, finish_stream = self._begin_stream(200, "application/x-ndjson; charset=utf-8")
                accum_tool_calls: dict[int, dict] = {}
                read_fn = resp.read1 if hasattr(resp, "read1") else resp.read
                tail_buf = b""
                done_seen = False
                while True:
                    raw_chunk = read_fn(32768)
                    if not raw_chunk:
                        break
                    if done_seen:
                        continue
                    combined = tail_buf + raw_chunk
                    lines = combined.split(b"\n")
                    tail_buf = lines.pop()
                    out_batch: list[bytes] = []
                    for raw_line in lines:
                        if not raw_line.startswith(b"data:"):
                            continue
                        pl = raw_line[5:].strip()
                        if not pl:
                            continue
                        if pl == b"[DONE]":
                            done_seen = True
                            break
                        ev = json.loads(pl)
                        u = ev.get("usage")
                        if isinstance(u, dict):
                            prompt_tok = int(u.get("prompt_tokens") or prompt_tok)
                            gen_tok = int(u.get("completion_tokens") or gen_tok)
                        tm = ev.get("timings")
                        if isinstance(tm, dict):
                            prompt_ms = float(tm.get("prompt_ms") or prompt_ms)
                            gen_ms = float(tm.get("predicted_ms") or gen_ms)
                            if tm.get("predicted_per_second"):
                                tps = float(tm["predicted_per_second"])
                        ch = ev.get("choices") or []
                        if not ch:
                            continue
                        delta = ch[0].get("delta") or {}
                        reasoning_piece = delta.get("reasoning_content") or ""
                        piece = delta.get("content") or ""
                        if delta.get("tool_calls"):
                            for tc in delta["tool_calls"]:
                                idx = int(tc.get("index", 0))
                                cur = accum_tool_calls.setdefault(idx, {"function": {"name": "", "arguments": ""}})
                                fn = tc.get("function") or {}
                                if fn.get("name"):
                                    cur["function"]["name"] += fn["name"]
                                if fn.get("arguments"):
                                    cur["function"]["arguments"] += fn["arguments"]
                        if reasoning_piece or piece:
                            now_iso = _fast_utc_iso()
                            if is_generate:
                                chunk: dict = {"model": req_model, "created_at": now_iso, "response": piece, "done": False}
                                if reasoning_piece:
                                    chunk["thinking"] = reasoning_piece
                            else:
                                msg_chunk: dict = {"role": "assistant", "content": piece}
                                if reasoning_piece:
                                    msg_chunk["thinking"] = reasoning_piece
                                chunk = {
                                    "model": req_model,
                                    "created_at": now_iso,
                                    "message": msg_chunk,
                                    "done": False,
                                }
                            out_batch.append(json.dumps(chunk, ensure_ascii=False, separators=_COMPACT_SEPS).encode("utf-8") + b"\n")
                    if out_batch:
                        write_chunk(b"".join(out_batch))

                reusable = (not resp.will_close) and resp.isclosed()
                # Emit final done=true NDJSON frame with Ollama timing fields
                total_ns = int((time.perf_counter() - t0) * 1e9)
                now_iso = _fast_utc_iso()
                final_msg: dict = {"role": "assistant", "content": ""}
                if accum_tool_calls and not is_generate:
                    final_tcs = []
                    for _, tc in sorted(accum_tool_calls.items()):
                        args_raw = tc["function"]["arguments"]
                        try:
                            args_val = json.loads(args_raw) if args_raw else {}
                        except Exception:
                            args_val = {"raw": args_raw}
                        final_tcs.append({"function": {"name": tc["function"]["name"], "arguments": args_val}})
                    final_msg["tool_calls"] = final_tcs
                done_obj: dict = {
                    "model": req_model,
                    "created_at": now_iso,
                    "done": True,
                    "done_reason": "stop",
                    "total_duration": total_ns,
                    "load_duration": 0,
                    "prompt_eval_count": prompt_tok,
                    "prompt_eval_duration": int(prompt_ms * 1e6),
                    "eval_count": gen_tok,
                    "eval_duration": int(gen_ms * 1e6) if gen_ms > 0 else total_ns,
                }
                if is_generate:
                    done_obj["response"] = ""
                else:
                    done_obj["message"] = final_msg
                write_chunk(json.dumps(done_obj, ensure_ascii=False, separators=_COMPACT_SEPS).encode("utf-8") + b"\n")
                finish_stream()
            else:
                obj = json.loads(resp.read().decode("utf-8"))
                reusable = not resp.will_close
                u = obj.get("usage") or {}
                prompt_tok = int(u.get("prompt_tokens") or 0)
                gen_tok = int(u.get("completion_tokens") or 0)
                tm = obj.get("timings") or {}
                prompt_ms = float(tm.get("prompt_ms") or 0.0)
                gen_ms = float(tm.get("predicted_ms") or 0.0)
                if tm.get("predicted_per_second"):
                    tps = float(tm["predicted_per_second"])
                ch = (obj.get("choices") or [{}])[0]
                msg = ch.get("message") or {}
                content = msg.get("content") or ""
                reasoning_text = msg.get("reasoning_content") or ""
                total_ns = int((time.perf_counter() - t0) * 1e9)
                now_iso = _fast_utc_iso()
                out_obj: dict = {
                    "model": req_model,
                    "created_at": now_iso,
                    "done": True,
                    "done_reason": ch.get("finish_reason") or "stop",
                    "total_duration": total_ns,
                    "load_duration": 0,
                    "prompt_eval_count": prompt_tok,
                    "prompt_eval_duration": int(prompt_ms * 1e6),
                    "eval_count": gen_tok,
                    "eval_duration": int(gen_ms * 1e6) if gen_ms > 0 else total_ns,
                }
                if is_generate:
                    out_obj["response"] = content
                    if reasoning_text:
                        out_obj["thinking"] = reasoning_text
                else:
                    out_msg: dict = {"role": "assistant", "content": content}
                    if reasoning_text:
                        out_msg["thinking"] = reasoning_text
                    if msg.get("tool_calls"):
                        out_tcs = []
                        for tc in msg["tool_calls"]:
                            fn = tc.get("function") or {}
                            raw_a = fn.get("arguments")
                            try:
                                parsed_a = json.loads(raw_a) if isinstance(raw_a, str) else (raw_a or {})
                            except Exception:
                                parsed_a = {"raw": raw_a}
                            out_tcs.append({"function": {"name": fn.get("name", ""), "arguments": parsed_a}})
                        out_msg["tool_calls"] = out_tcs
                    out_obj["message"] = out_msg
                headers_sent = True
                self._send_json(out_obj)
        except Exception:
            self.mgr.invalidate_cache()
            status_code = 502
            if headers_sent:
                self.close_connection = True
            else:
                try:
                    self._send_json({"error": "Upstream inference backend connection failed"}, status=502)
                except Exception:
                    self.close_connection = True
        finally:
            if conn is not None:
                if reusable:
                    self.mgr._pool.release(bport, conn)
                else:
                    self.mgr._pool.discard(conn)
            self.mgr._inc_active(-1)
            dt = time.perf_counter() - t0
            self.mgr.record_request({
                "time": datetime.datetime.now().strftime("%H:%M:%S"),
                "protocol": "Ollama",
                "method": "POST",
                "path": endpoint_path,
                "client": self.client_address[0],
                "model": req_model,
                "thinking": thinking_label,
                "thinking_source": thinking_source,
                "status": status_code,
                "prompt_tok": prompt_tok,
                "gen_tok": gen_tok,
                "tps": round(tps or (gen_tok / dt if dt > 0 else 0.0), 1),
                "elapsed_s": round(dt, 2),
                "auto_woke": auto_woke,
            })

    def _handle_ollama_chat(self) -> None:
        self._run_ollama_adapter(is_generate=False)

    def _handle_ollama_generate(self) -> None:
        self._run_ollama_adapter(is_generate=True)


def run_standalone() -> None:
    """Headless standalone entrypoint (used by Start-Gateway.cmd)."""
    sys.path.insert(0, str(ROOT / "gui"))
    import app as gui_app

    mgr = AgentGatewayManager(gui_app.get_status, gui_app.start_model, gui_app.stop_model)
    gui_app._GATEWAY_REF[:] = [mgr]
    res = mgr.start()
    if not res.get("ok"):
        print("Failed to start Agent Gateway:", res.get("error"), flush=True)
        sys.exit(1)
    st = mgr.status()
    print(f"Strata Inkling Open Agent Gateway listening on {st['host']}:{st['port']}", flush=True)
    print(f"  OpenAI / LM Studio : {st['endpoints']['openai']}", flush=True)
    print(f"  Ollama Compatible  : {st['endpoints']['ollama']}", flush=True)
    print(f"  Anthropic Messages : {st['endpoints']['anthropic']}/v1/messages", flush=True)
    print(f"  Auto-Wake on call  : {st['auto_wake']}", flush=True)
    print(f"  Default Thinking   : {st['default_reasoning_effort']} (force={st['force_reasoning_effort']})", flush=True)
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        mgr.stop()


if __name__ == "__main__":
    run_standalone()
