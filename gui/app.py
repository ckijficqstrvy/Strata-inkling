from __future__ import annotations

import datetime
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parent.parent
GUI_DIR = ROOT / "gui"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from gateway.gateway import (  # noqa: E402
    AgentGatewayManager,
    _BackendConnPool,
    _FastThreadingHTTPServer,
    load_gateway_config,
    save_gateway_config,
)
try:
    from scripts.patch_inkling_thinking import ensure_patched as ensure_inkling_thinking_patched  # noqa: E402
except Exception:
    ensure_inkling_thinking_patched = None

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"

CONTROL_DIR = ROOT / "control"
if IS_WIN:
    PYTHON_EXE = CONTROL_DIR / "python" / "python.exe"
    PYTHONW_EXE = CONTROL_DIR / "python" / "pythonw.exe"
    ENGINE_EXE = ROOT / "engine" / "strata-inkling.exe"
else:
    _mac_py = CONTROL_DIR / "python" / "bin" / "python3"
    PYTHON_EXE = _mac_py if _mac_py.is_file() else Path(sys.executable)
    PYTHONW_EXE = PYTHON_EXE
    ENGINE_EXE = ROOT / "engine" / "strata-inkling"

SERVER_SCRIPT = CONTROL_DIR / "serve" / "server.py"
MODELS_DIR = ROOT / "models" / "Inkling-2-Mini-Strata"
LOGS_DIR = ROOT / "logs"
STATE_FILE = LOGS_DIR / "server-process.json"
GUI_STATE_FILE = LOGS_DIR / "gui-process.json"
GW_CFG_FILE = ROOT / "gateway-config.json"

GUI_HOST = "127.0.0.1"
GUI_PORT = 8088
CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0
GUI_MAX_BODY_BYTES = 2 * 1024 * 1024
ALLOWED_GUI_HOSTS = frozenset({
    f"127.0.0.1:{GUI_PORT}",
    f"localhost:{GUI_PORT}",
    "127.0.0.1",
    "localhost",
})
ALLOWED_GUI_ORIGINS = frozenset({
    f"http://127.0.0.1:{GUI_PORT}",
    f"http://localhost:{GUI_PORT}",
})

PACK_CATALOG = {
    "SQ-20": {
        "file": "Inkling-2-Mini-SQv2-20.strata",
        "legacy_file": "Inkling-2-Mini-SQ-20.strata",
        "bytes": 19_374_768_128,
        "legacy_bytes": 19_346_685_952,
        "sha": "429671f8eb5b50e593856e6eb82ebb7da9d1f07e99b553438b196f72cc86a6d6",
        "key": "inkling-2-mini-sq-20",
        "match_pct": "100.00%",
    },
    "SQ-15": {
        "file": "Inkling-2-Mini-SQ-15.strata",
        "bytes": 14_348_316_672,
        "sha": "2ea32eed533afba257e2cbee7b073dc2c3da80fe55d1d2d794779b5498e30737",
        "key": "inkling-2-mini-sq-15",
        "match_pct": "96.68%",
    },
    "SQ-10": {
        "file": "Inkling-2-Mini-SQ-10.strata",
        "bytes": 10_471_526_400,
        "sha": "ac4d452ad03e4930abd9d46f9c5eec22b2f75a1da45a1e49bd24ccd58b065934",
        "key": "inkling-2-mini-sq-10",
        "match_pct": "92.35%",
    },
}

_LOCK = threading.Lock()
_CONFLICT_CACHE: dict = {"ts": 0.0, "data": [], "refreshing": False}
_PACKS_CACHE: dict = {"ts": 0.0, "data": None}
_CFG_DEFAULTS_CACHE: dict = {"sig": None, "data": None}
_GW_PACK_CACHE: dict = {"mtime": -1, "pack": ""}
_MODELS_CACHE: dict = {"key": None, "models": []}
_STATE_FILE_CACHE: dict = {"mtime": -1, "data": None}
_DISK_CACHE: dict = {"ts": 0.0, "free_gb": 0.0}
_STATUS_TTL_CACHE: dict = {"ts": 0.0, "data": None}
_STATIC_FILE_CACHE: dict[str, tuple[int, bytes]] = {}
_ENGINE_VER_CACHE: dict = {"mtime": -1, "ver": "0.1.73"}
_CONTROL_VER_CACHE: dict = {"mtime": -1, "ver": "0.1.75.2"}
_GUI_POOL = _BackendConnPool(maxsize=4)
_HW_CACHE: dict | None = None
_HTTPD_REF: list[ThreadingHTTPServer] = []
_GATEWAY_REF: list[AgentGatewayManager] = []


def _read_engine_version() -> str:
    build_json = ROOT / "engine" / "BUILD.json"
    try:
        mt = build_json.stat().st_mtime_ns
        if mt != _ENGINE_VER_CACHE["mtime"]:
            bj = json.loads(build_json.read_text(encoding="utf-8-sig"))
            ver = str(bj.get("version") or "0.1.73").strip()
            _ENGINE_VER_CACHE["mtime"] = mt
            _ENGINE_VER_CACHE["ver"] = ver
    except Exception:
        pass
    return _ENGINE_VER_CACHE["ver"]


def _read_control_version() -> str:
    ver_file = CONTROL_DIR / "VERSION"
    try:
        mt = ver_file.stat().st_mtime_ns
        if mt != _CONTROL_VER_CACHE["mtime"]:
            ver = ver_file.read_text(encoding="utf-8-sig").strip() or "0.1.75.2"
            _CONTROL_VER_CACHE["mtime"] = mt
            _CONTROL_VER_CACHE["ver"] = ver
    except Exception:
        pass
    return _CONTROL_VER_CACHE["ver"]


def _query_metal_workset_gib() -> float | None:
    if not IS_MAC:
        return None
    try:
        import ctypes
        objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        metal = ctypes.CDLL("/System/Library/Frameworks/Metal.framework/Metal")
        metal.MTLCreateSystemDefaultDevice.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        dev = metal.MTLCreateSystemDefaultDevice()
        if not dev:
            return None
        msg_u64 = ctypes.CFUNCTYPE(ctypes.c_uint64, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        ws = msg_u64(dev, objc.sel_registerName(b"recommendedMaxWorkingSetSize"))
        return round(ws / (1024 ** 3), 2) if ws else None
    except Exception:
        return None


def _get_gateway() -> AgentGatewayManager:
    if not _GATEWAY_REF:
        _GATEWAY_REF.append(AgentGatewayManager(get_status, start_model, stop_model))
    return _GATEWAY_REF[0]


ALLOWED_CONTEXTS = (8192, 16384, 32768, 65536, 131072, 184320, 262144, 524288, 1048576)

_PACK_METAL_BASE_GIB = {
    # Empirically measured on Strata 0.1.72 Metal 4 MPP (TotalAlloc - GlobalKV):
    # SQ-10 @ 128K fp16 = 15.09 GiB -> base 11.09 GiB; SQ-15 @ 64K fp16 = 16.70 GiB -> base 14.70 GiB
    "SQ-10": 11.09,
    "SQ-15": 14.70,
    "SQ-20": 19.40,
}

_PACK_VRAM_WEIGHT_GIB = {
    "SQ-10": 9.75,
    "SQ-15": 13.36,
    "SQ-20": 18.04,
}


def _infer_discrete_vram_gb(gpu_name: str) -> int:
    u = (gpu_name or "").upper()
    if any(k in u for k in ("5090", "PRO 6000", "R9700")):
        return 32
    if any(k in u for k in ("4090", "3090", "7900 XTX", "PRO 5000")):
        return 24
    if "7900 XT" in u:
        return 20
    if any(k in u for k in ("5080", "5070 TI", "4080", "4070 TI SUPER", "7800 XT", "9070", "6800", "6900", "6950")):
        return 16
    return 12


def _compute_hardware_capabilities(hw: dict) -> dict:
    """Compute machine-specific unlocked/locked tuning limits shared by GUI and backend."""
    is_mac = bool(hw.get("is_mac"))
    backend = str(hw.get("backend") or "hip").lower()
    vram_gb = int(hw.get("gpu_vram_gb") or 12)
    workset_gib = float(hw.get("metal_workset_gib") or round(vram_gb * 0.74, 2)) if is_mac else float(vram_gb)

    if backend == "metal":
        allowed_kv = ["fp16", "fp8"]
        locked_kv = {"k8v8": "Metal 後端不支援", "k8v4": "Metal 後端不支援"}
    elif backend == "hip":
        allowed_kv = ["fp8", "fp16"]
        locked_kv = {"k8v8": "HIP 0.1.72+ 不支援", "k8v4": "HIP 0.1.72+ 不支援"}
    else:
        allowed_kv = ["fp8", "fp16", "k8v8", "k8v4"]
        locked_kv = {}

    if not is_mac and vram_gb <= 12:
        allowed_chunks = [256, 512]
        locked_chunks = {"1024": "12 GB 顯卡鎖定（避免額外 340 MiB 緩衝）"}
    else:
        allowed_chunks = [256, 512, 1024]
        locked_chunks = {}

    pack_limits: dict[str, dict] = {}
    for pack_name in ("SQ-10", "SQ-15", "SQ-20"):
        if is_mac:
            base_gib = _PACK_METAL_BASE_GIB[pack_name]
            # Strata 0.1.72 Metal budgets KV against recommendedMaxWorkingSetSize at ~1.0 GiB / 32K
            # with ~0.85 GiB internal reserve (verified: 24 GB M5 17.76 GiB -> SQ-10 max ~188K, SQ-15 max ~70K).
            avail_kv = workset_gib - base_gib - 0.85
            if avail_kv < 0.25:
                pack_limits[pack_name] = {
                    "supported": False,
                    "max_context": 0,
                    "reason": f"需 ≥{round(base_gib + 1.1, 1)} GiB Metal 上限（本機 {workset_gib:.1f} GiB）",
                }
            else:
                raw_max = int(avail_kv * 32768)
                valid = [c for c in ALLOWED_CONTEXTS if c <= raw_max]
                max_ctx = valid[-1] if valid else 8192
                pack_limits[pack_name] = {
                    "supported": True,
                    "max_context": max_ctx,
                    "reason": "",
                }
        else:
            w_gib = _PACK_VRAM_WEIGHT_GIB[pack_name]
            if vram_gb <= 12:
                if pack_name == "SQ-10":
                    pack_limits[pack_name] = {"supported": True, "max_context": 65536, "reason": ""}
                else:
                    pack_limits[pack_name] = {
                        "supported": False,
                        "max_context": 0,
                        "reason": f"超出本機 {vram_gb} GB VRAM 上限",
                    }
            else:
                avail_kv = float(vram_gb) - w_gib - 1.1
                if avail_kv < 0.25:
                    pack_limits[pack_name] = {
                        "supported": False,
                        "max_context": 0,
                        "reason": f"超出本機 {vram_gb} GB VRAM 上限",
                    }
                else:
                    # fp8 KV = 0.5 GiB per 32K tokens
                    raw_max = int((avail_kv / 0.5) * 32768)
                    valid = [c for c in ALLOWED_CONTEXTS if c <= raw_max]
                    max_ctx = valid[-1] if valid else 8192
                    pack_limits[pack_name] = {"supported": True, "max_context": max_ctx, "reason": ""}

    return {
        "allowed_kv": allowed_kv,
        "locked_kv": locked_kv,
        "allowed_chunks": allowed_chunks,
        "locked_chunks": locked_chunks,
        "context_options": list(ALLOWED_CONTEXTS),
        "pack_limits": pack_limits,
        "vram_limit_label": f"Metal {workset_gib:.1f} GiB 上限" if is_mac else f"{vram_gb} GB VRAM 上限",
    }


def _detect_hardware_static() -> dict:
    global _HW_CACHE
    if _HW_CACHE is not None:
        return _HW_CACHE
    vm = psutil.virtual_memory()
    ram_gb = round(vm.total / (1024**3), 1)
    if IS_MAC:
        chip = "Apple Silicon"
        try:
            r = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=2)
            if r.returncode == 0 and r.stdout.strip():
                chip = r.stdout.strip()
        except Exception:
            pass
        is_high_bw = any(tier in chip for tier in ("Max", "Ultra"))
        workset_gib = _query_metal_workset_gib()
        # Empirically tuned on Apple M5 24 GB (Strata 0.1.72 Metal 4 MPP):
        # - Native FP16 KV beats software FP8 KV by +41% decode (32.1-32.9 vs 22.8 tok/s) and +47% 9.6K prefill (477.9 vs 324.9 p/s).
        # - Base M1-M5 chips get faster everyday CJK & 8K decode with draft=off; Max/Ultra high-BW chips default to dspark/dflash2.
        _HW_CACHE = {
            "os": "macOS",
            "is_mac": True,
            "is_win": False,
            "backend": "metal",
            "gpu_name": chip,
            "gpu_arch": "Apple Silicon Metal 4 MPP" if "M5" in chip else "Apple Silicon Metal (Unified)",
            "gpu_vram_gb": int(round(ram_gb)),
            "metal_workset_gib": workset_gib,
            "is_high_bw_mac": is_high_bw,
            "unified_memory": True,
            "memory_label": f"{int(round(ram_gb))} GB 統一記憶體" + (f" · Metal 上限 {workset_gib} GiB" if workset_gib else ""),
            "recommended_mode": "dspark" if is_high_bw else "fast",
            "default_kv": "fp16",
            "default_chunk": 1024,
        }
    else:
        gpu_name = "AMD Radeon RX 6700 XT"
        gpu_arch = "RDNA2 (gfx1031)"
        backend = "hip"
        vram_gb = 12
        try:
            build_json = ROOT / "engine" / "BUILD.json"
            if build_json.is_file():
                bj = json.loads(build_json.read_text(encoding="utf-8-sig"))
                if bj.get("variant"):
                    gpu_arch = f"HIP ({bj['variant']} · {bj.get('archs', '')})"
                if bj.get("backend") == "cuda":
                    backend = "cuda"
        except Exception:
            pass
        if IS_WIN:
            try:
                r = subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     "(Get-CimInstance Win32_VideoController | Where-Object { $_.Name -match 'Radeon RX|Radeon AI|NVIDIA|RTX|GTX' } | Select-Object -First 1).Name"],
                    capture_output=True, text=True, errors="ignore", timeout=3, creationflags=CREATE_NO_WINDOW,
                )
                if r.returncode == 0 and r.stdout.strip():
                    gpu_name = r.stdout.strip()
                    vram_gb = _infer_discrete_vram_gb(gpu_name)
                    if any(k in gpu_name.upper() for k in ("NVIDIA", "RTX", "GTX")):
                        backend = "cuda"
                        gpu_arch = "NVIDIA CUDA"
            except Exception:
                pass
        is_rdna2 = backend == "hip" and ("rdna2" in gpu_arch.lower() or "6700" in gpu_name or "6800" in gpu_name or "6900" in gpu_name)
        _HW_CACHE = {
            "os": "Windows" if IS_WIN else platform.system(),
            "is_mac": False,
            "is_win": IS_WIN,
            "backend": backend,
            "is_rdna2": is_rdna2,
            "gpu_name": gpu_name,
            "gpu_arch": gpu_arch,
            "gpu_vram_gb": vram_gb,
            "unified_memory": False,
            "memory_label": f"{vram_gb} GB VRAM",
            "recommended_mode": "fast" if is_rdna2 else "dspark",
            "default_kv": "fp8",
            "default_chunk": 512,
        }
    _HW_CACHE["capabilities"] = _compute_hardware_capabilities(_HW_CACHE)
    return _HW_CACHE


def _resolve_tokenizer_dir(model_key: str) -> Path:
    tok_dir = ROOT / "packs" / model_key / "tokenizer"
    if tok_dir.is_dir():
        return tok_dir
    for fallback_key in ("inkling-2-mini-sq-10", "inkling-2-mini-sq-15", "inkling-2-mini-sq-20"):
        cand = ROOT / "packs" / fallback_key / "tokenizer"
        if cand.is_dir():
            return cand
    return tok_dir


def _resolve_pack_file(meta: dict) -> tuple[Path, int, bool]:
    fpath = MODELS_DIR / meta["file"]
    try:
        if fpath.stat().st_size == meta["bytes"]:
            return fpath, meta["bytes"], True
    except OSError:
        pass
    leg_name = meta.get("legacy_file")
    leg_bytes = meta.get("legacy_bytes")
    if leg_name and leg_bytes:
        lpath = MODELS_DIR / leg_name
        try:
            if lpath.stat().st_size == leg_bytes:
                return lpath, leg_bytes, True
        except OSError:
            pass
    return fpath, meta["bytes"], False


def list_installed_packs(max_age_s: float = 10.0) -> list[dict]:
    """Return status of all Inkling-2-Mini quant packs in PACK_CATALOG (10s TTL cache)."""
    now = time.monotonic()
    if _PACKS_CACHE["data"] is not None and (now - _PACKS_CACHE["ts"]) < max_age_s:
        return _PACKS_CACHE["data"]
    out: list[dict] = []
    for pack_name in ("SQ-10", "SQ-15", "SQ-20"):
        meta = PACK_CATALOG[pack_name]
        _, nbytes, installed = _resolve_pack_file(meta)
        out.append({
            "pack": pack_name,
            "model_key": meta["key"],
            "size_gb": round(nbytes / 1e9, 2),
            "match_pct": meta["match_pct"],
            "installed": installed,
        })
    _PACKS_CACHE["ts"] = now
    _PACKS_CACHE["data"] = out
    return out


def _cached_gateway_default_pack() -> str:
    if _GATEWAY_REF:
        return str(_GATEWAY_REF[0].config.get("default_pack") or "").upper()
    try:
        mt = GW_CFG_FILE.stat().st_mtime_ns
    except OSError:
        return ""
    if mt != _GW_PACK_CACHE["mtime"]:
        _GW_PACK_CACHE["mtime"] = mt
        _GW_PACK_CACHE["pack"] = str(load_gateway_config().get("default_pack") or "").upper()
    return _GW_PACK_CACHE["pack"]


def detect_installed_model(preferred_pack: str | None = None) -> dict:
    """Detect installed Inkling-2-Mini pack (SQ-10 / SQ-15 / SQ-20) and tokenizer directory."""
    gw_pack = _cached_gateway_default_pack()
    installed_map = {p["pack"]: p["installed"] for p in list_installed_packs()}

    order: list[str] = []
    for cand in (str(preferred_pack or "").upper(), gw_pack, "SQ-10", "SQ-15", "SQ-20"):
        if cand in PACK_CATALOG and cand not in order:
            order.append(cand)

    for pack_name in order:
        if installed_map.get(pack_name):
            meta = PACK_CATALOG[pack_name]
            fpath, nbytes, _ = _resolve_pack_file(meta)
            return {
                "pack": pack_name,
                "model_key": meta["key"],
                "file": fpath,
                "bytes": nbytes,
                "sha": meta["sha"],
                "match_pct": meta["match_pct"],
                "tokenizer_dir": _resolve_tokenizer_dir(meta["key"]),
                "ok": True,
            }
    fallback = "SQ-10"
    meta = PACK_CATALOG[fallback]
    return {
        "pack": fallback,
        "model_key": meta["key"],
        "file": MODELS_DIR / meta["file"],
        "bytes": meta["bytes"],
        "sha": meta["sha"],
        "match_pct": meta["match_pct"],
        "tokenizer_dir": _resolve_tokenizer_dir(meta["key"]),
        "ok": False,
    }


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.25):
            return True
    except OSError:
        return False


def _read_state() -> dict | None:
    try:
        mt = STATE_FILE.stat().st_mtime_ns
    except OSError:
        _STATE_FILE_CACHE["mtime"] = -1
        _STATE_FILE_CACHE["data"] = None
        return None
    if mt == _STATE_FILE_CACHE["mtime"] and _STATE_FILE_CACHE["data"] is not None:
        return _STATE_FILE_CACHE["data"]
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
        _STATE_FILE_CACHE["mtime"] = mt
        _STATE_FILE_CACHE["data"] = data
        return data
    except Exception:
        return None


def _write_state(data: dict) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    _STATE_FILE_CACHE["mtime"] = -1
    _STATUS_TTL_CACHE["ts"] = 0.0


def _find_alive_server() -> tuple[dict | None, psutil.Process | None]:
    st = _read_state()
    if st and st.get("pid"):
        try:
            p = psutil.Process(int(st["pid"]))
            if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                return st, p
        except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
            pass
    return st, None


def _fetch_json(url: str, timeout: float = 1.2) -> dict | None:
    """Direct loopback HTTP fetch (immune to HTTP_PROXY) with urllib fallback for non-loopback URLs."""
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.hostname in ("127.0.0.1", "localhost") and parsed.port:
            return _fetch_backend_json(parsed.port, parsed.path or "/", timeout=timeout)
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:
        return None


def _fetch_backend_json(port: int, path: str, timeout: float = 1.0) -> dict | None:
    """Fast Keep-Alive loopback JSON fetch to avoid ephemeral TCP socket churn on polling."""
    conn = None
    reusable = False
    try:
        conn, resp = _GUI_POOL.request(int(port), "GET", path, timeout=timeout)
        data = resp.read()
        reusable = not resp.will_close
        if resp.status == 200:
            return json.loads(data.decode("utf-8", errors="ignore"))
    except Exception:
        pass
    finally:
        if conn is not None:
            if reusable:
                _GUI_POOL.release(int(port), conn)
            else:
                _GUI_POOL.discard(conn)
    return None


def _scan_conflicts_sync(active_port: int) -> list[dict]:
    warnings: list[dict] = []
    if not IS_MAC and active_port != 8080 and _port_open(8080):
        warnings.append({
            "kind": "qwen_8080",
            "level": "warn",
            "title": "偵測到 Port 8080 服務正在運作（可能是另一個 Strata 模型）",
            "detail": "建議錯開使用以確保 100% 顯存獨佔、跑出最高速度。",
        })
    ollama = shutil.which("ollama")
    if ollama:
        try:
            kwargs = {"creationflags": CREATE_NO_WINDOW} if IS_WIN else {}
            r = subprocess.run([ollama, "ps"], capture_output=True, text=True, errors="ignore", timeout=2.0, **kwargs)
            lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
            if len(lines) > 1:
                loaded_names = [ln.split()[0] for ln in lines[1:]]
                warnings.append({
                    "kind": "ollama_vram",
                    "level": "warn",
                    "title": f"偵測到 Ollama 正載入模型：{', '.join(loaded_names)}",
                    "detail": "Ollama 會佔用 GPU 顯存 / 統一記憶體；若要讓 Inkling-2-Mini 全速運作，建議先卸載 Ollama 模型。",
                })
        except Exception:
            pass
    if IS_MAC:
        try:
            # Check macOS swap usage and high-memory background apps on unified memory Macs
            swap_out = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True, timeout=1.5).stdout
            import re as _re
            m_used = _re.search(r"used\s*=\s*([\d.]+)M", swap_out or "")
            swap_gb = float(m_used.group(1)) / 1024.0 if m_used else 0.0
            vm = psutil.virtual_memory()
            ram_total_gb = vm.total / (1024 ** 3)
            if ram_total_gb <= 26.0 and (swap_gb >= 2.5 or vm.percent >= 85.0):
                # Aggregate top memory-hungry GUI apps so the user knows exactly what to close
                app_rss: dict[str, int] = {}
                for p in psutil.process_iter(["exe", "name", "memory_info"]):
                    try:
                        mi = p.info.get("memory_info")
                        if not mi or mi.rss < 80 * 1024 * 1024:
                            continue
                        exe = p.info.get("exe") or p.info.get("name") or ""
                        if "strata-inkling" in exe or "WindowServer" in exe:
                            continue
                        if ".app/" in exe:
                            label = exe.split(".app/")[0].rsplit("/", 1)[-1]
                        else:
                            continue
                        if label in ("Antigravity", "Finder", "Dock"):
                            continue
                        app_rss[label] = app_rss.get(label, 0) + mi.rss
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue
                heavy = [
                    f"{k} ({v / (1024**3):.1f} GB)"
                    for k, v in sorted(app_rss.items(), key=lambda kv: -kv[1])[:4]
                    if v >= 500 * 1024 * 1024
                ]
                if heavy or swap_gb >= 3.5:
                    detail = f"目前 macOS Swap 已用 {swap_gb:.1f} GB。"
                    if heavy:
                        detail += f" 建議先關閉高耗記憶體背景 App：{', '.join(heavy)}，可大幅降低統一記憶體換頁延遲。"
                    warnings.append({
                        "kind": "mac_memory_pressure",
                        "level": "warn",
                        "title": "偵測到 24 GB 統一記憶體壓力偏高",
                        "detail": detail,
                    })
        except Exception:
            pass
    if _GATEWAY_REF:
        gw = _GATEWAY_REF[0]
        gw_port = int(gw.config.get("port") or 11435)
        if gw.config.get("enabled", True) and not gw.running and _port_open(gw_port):
            warnings.append({
                "kind": "gateway_port_busy",
                "level": "warn",
                "title": f"開放 Agent 閘道埠口 {gw_port} 已被其他程式佔用（如 SSH 隧道）",
                "detail": f"請至「🌐 開放 Agent 接口」將連接埠改為 {gw_port + 1}（例如 11436），或釋放 {gw_port} 後重新開啟閘道。",
            })
    return warnings


def _check_conflicts(active_port: int) -> list[dict]:
    """Non-blocking cached conflict & memory check (15s TTL; never stalls /api/status or Gateway)."""
    now = time.monotonic()
    if now - _CONFLICT_CACHE["ts"] < 15.0:
        return _CONFLICT_CACHE["data"]
    if not _CONFLICT_CACHE["refreshing"]:
        _CONFLICT_CACHE["refreshing"] = True
        def _worker() -> None:
            try:
                data = _scan_conflicts_sync(active_port)
                _CONFLICT_CACHE["data"] = data
                _CONFLICT_CACHE["ts"] = time.monotonic()
            finally:
                _CONFLICT_CACHE["refreshing"] = False
        threading.Thread(target=_worker, name="ConflictScanner", daemon=True).start()
    return _CONFLICT_CACHE["data"]


def _read_active_config_defaults() -> dict:
    hw = _detect_hardware_static()
    mdl = detect_installed_model()
    cands = (
        ROOT / f"strata-{mdl['model_key']}.json",
        ROOT / "strata-inkling-sq10.json",
    )
    target: Path | None = None
    mtime = -1
    for cand in cands:
        try:
            mt = cand.stat().st_mtime_ns
            target = cand
            mtime = mt
            break
        except OSError:
            continue
    sig = (str(target) if target else "", mtime, mdl["model_key"])
    if _CFG_DEFAULTS_CACHE["sig"] == sig and _CFG_DEFAULTS_CACHE["data"] is not None:
        return dict(_CFG_DEFAULTS_CACHE["data"])

    out = {
        "mode": hw["recommended_mode"],
        "context": 32768,
        "kv": hw["default_kv"],
        "chunk": hw.get("default_chunk", 512),
        "port": 8081,
    }
    if target is not None:
        try:
            cfg = json.loads(target.read_text(encoding="utf-8-sig"))
            args = cfg.get("args") or []
            if "--max-context" in args:
                out["context"] = int(args[args.index("--max-context") + 1])
            if "--kv" in args:
                out["kv"] = str(args[args.index("--kv") + 1])
            if "--chunk" in args:
                out["chunk"] = int(args[args.index("--chunk") + 1])
            if "--draft" in args:
                out["mode"] = "dspark" if str(args[args.index("--draft") + 1]) == "dspark" else "fast"
            if cfg.get("port"):
                out["port"] = int(cfg["port"])
        except Exception:
            pass
    _CFG_DEFAULTS_CACHE["sig"] = sig
    _CFG_DEFAULTS_CACHE["data"] = dict(out)
    return out


def _get_cached_models(pid: int | None, port: int) -> list[str]:
    key = (pid or 0, port)
    if _MODELS_CACHE["key"] == key and _MODELS_CACHE["models"]:
        return list(_MODELS_CACHE["models"])
    mdata = _fetch_backend_json(port, "/v1/models", timeout=1.0)
    if mdata and isinstance(mdata.get("data"), list):
        models = [m.get("id", "") for m in mdata["data"] if m.get("id")]
        if models:
            _MODELS_CACHE["key"] = key
            _MODELS_CACHE["models"] = models
        return models
    return []


def get_status(force: bool = False) -> dict:
    now_m = time.monotonic()
    if not force and _STATUS_TTL_CACHE["data"] is not None and (now_m - _STATUS_TTL_CACHE["ts"]) < 0.4:
        return _STATUS_TTL_CACHE["data"]
    hw = _detect_hardware_static()
    st, proc = _find_alive_server()
    mdl = detect_installed_model(preferred_pack=(st or {}).get("pack"))
    defaults = _read_active_config_defaults()
    port = int((st or {}).get("port") or defaults["port"])
    mode = (st or {}).get("mode") or defaults["mode"]
    context = int((st or {}).get("context") or defaults["context"])
    kv = (st or {}).get("kv") or defaults["kv"]
    chunk = int((st or {}).get("chunk") or defaults.get("chunk") or hw.get("default_chunk", 512))

    state_str = "stopped"
    health = None
    models: list[str] = []
    uptime_s = 0.0
    if proc is not None:
        try:
            uptime_s = max(0.0, time.time() - proc.create_time())
        except Exception:
            uptime_s = 0.0
        health = _fetch_backend_json(port, "/health", timeout=0.9)
        if health and health.get("status") == "ok" and health.get("loaded", True):
            state_str = "running"
            models = _get_cached_models(proc.pid, port)
        else:
            state_str = "starting"
    elif _port_open(port):
        health = _fetch_backend_json(port, "/health", timeout=0.9)
        if health and health.get("service") == "strata":
            state_str = "running" if health.get("loaded", True) else "starting"
            models = _get_cached_models(None, port)
    else:
        _MODELS_CACHE["key"] = None
        _MODELS_CACHE["models"] = []

    vm = psutil.virtual_memory()
    if (now_m - _DISK_CACHE["ts"]) >= 30.0 or _DISK_CACHE["ts"] == 0.0:
        _DISK_CACHE["free_gb"] = round(shutil.disk_usage(str(ROOT)).free / (1024**3), 1)
        _DISK_CACHE["ts"] = now_m
    cpu_pct = psutil.cpu_percent(interval=None)
    engine_ok = ENGINE_EXE.is_file()
    eng_ver = _read_engine_version()

    res = {
        "state": state_str,
        "pid": proc.pid if proc else None,
        "pack": mdl["pack"],
        "mode": mode,
        "port": port,
        "context": context,
        "kv": kv,
        "chunk": chunk,
        "uptime_s": round(uptime_s, 1),
        "health": health,
        "models": models,
        "platform": {
            "os": hw["os"],
            "is_mac": hw["is_mac"],
            "is_win": hw["is_win"],
            "backend": hw["backend"],
            "recommended_mode": hw["recommended_mode"],
            "default_kv": hw["default_kv"],
            "default_chunk": hw.get("default_chunk", 512),
            "is_high_bw_mac": hw.get("is_high_bw_mac", False),
            "metal_workset_gib": hw.get("metal_workset_gib"),
        },
        "capabilities": hw["capabilities"],
        "endpoints": {
            "chat_ui": f"http://127.0.0.1:{port}",
            "openai_base": f"http://127.0.0.1:{port}/v1",
            "anthropic_base": f"http://127.0.0.1:{port}",
            "anthropic_messages": f"http://127.0.0.1:{port}/v1/messages",
        },
        "hardware": {
            "gpu_name": hw["gpu_name"],
            "gpu_vram_gb": hw["gpu_vram_gb"],
            "gpu_arch": hw["gpu_arch"],
            "unified_memory": hw["unified_memory"],
            "memory_label": hw["memory_label"],
            "cpu_pct": round(cpu_pct, 1),
            "ram_used_gb": round((vm.total - vm.available) / (1024**3), 1),
            "ram_total_gb": round(vm.total / (1024**3), 1),
            "ram_pct": round(vm.percent, 1),
            "disk_free_gb": _DISK_CACHE["free_gb"],
        },
        "files": {
            "model_ok": mdl["ok"],
            "model_pack": mdl["pack"],
            "model_key": mdl["model_key"],
            "model_bytes": mdl["bytes"],
            "model_sha": mdl["sha"],
            "model_match_pct": mdl["match_pct"],
            "model_size_gb": round(mdl["bytes"] / 1e9, 2),
            "installed_packs": list_installed_packs(),
            "engine_ok": engine_ok,
            "engine_version": f"strata-inkling {eng_ver} ({hw['backend'].upper()})",
            "engine_semver": eng_ver,
            "control_semver": _read_control_version(),
        },
        "gateway": _GATEWAY_REF[0].status() if _GATEWAY_REF else None,
        "warnings": _check_conflicts(port),
    }
    _STATUS_TTL_CACHE["ts"] = now_m
    _STATUS_TTL_CACHE["data"] = res
    return res


def _verify_engine_integrity() -> str | None:
    """Verify Ed25519 signature and entrypoint SHA-256 of engine/engine-component.json before starting."""
    manifest = ROOT / "engine" / "engine-component.json"
    if not manifest.is_file():
        return None
    try:
        if str(CONTROL_DIR) not in sys.path:
            sys.path.insert(0, str(CONTROL_DIR))
        from strata_control import engine_component as ec
        comp = ec.read_manifest(ROOT / "engine", component_id="strata-inkling")
        ec.verify_signature(comp, environ={"STRATA_REQUIRE_SIGNED_COMPONENTS": "1"})
        ec.verify(comp, full=False)
        return None
    except Exception as exc:
        return f"引擎簽章或檔案完整性驗證失敗：{exc}"


def _prune_old_logs(keep: int = 16) -> None:
    """Keep only the newest `keep` server stdout/stderr log files to prevent unbounded disk growth."""
    for pat in ("server-*.out.log", "server-*.err.log"):
        try:
            files = sorted(LOGS_DIR.glob(pat), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in files[keep:]:
                try:
                    old.unlink()
                except OSError:
                    pass
        except OSError:
            pass


def start_model(params: dict) -> dict:
    with _LOCK:
        _, existing = _find_alive_server()
        if existing is not None:
            return {"ok": True, "already_running": True, "status": get_status()}

        hw = _detect_hardware_static()
        caps = hw["capabilities"]
        req_pack = str(params.get("pack") or "").upper().strip() or None
        mdl = detect_installed_model(preferred_pack=req_pack)
        pack_cap = caps["pack_limits"].get(mdl["pack"], {"supported": True, "max_context": 65536, "reason": ""})
        if not pack_cap.get("supported", True):
            return {"ok": False, "error": f"本機不支援 {mdl['pack']}（{pack_cap.get('reason') or '超出記憶體上限'}）"}

        mode = str(params.get("mode") or hw["recommended_mode"]).lower()
        if mode not in ("fast", "dspark"):
            mode = hw["recommended_mode"]
        try:
            context = int(params.get("context") or 32768)
        except (TypeError, ValueError):
            context = 32768
        if context not in ALLOWED_CONTEXTS:
            context = 32768
        kv = str(params.get("kv") or hw["default_kv"]).lower()
        if kv not in ("k8v8", "k8v4", "fp8", "fp16"):
            kv = hw["default_kv"]
        try:
            chunk = int(params.get("chunk") or hw.get("default_chunk", 512))
        except (TypeError, ValueError):
            chunk = int(hw.get("default_chunk", 512))
        if chunk not in (256, 512, 1024):
            chunk = int(hw.get("default_chunk", 512))
        tuning_notes: list[str] = []
        max_ctx = int(pack_cap.get("max_context") or 65536)
        if context > max_ctx:
            context = max_ctx
            tuning_notes.append(f"上下文已依本機 {caps['vram_limit_label']} 自動調整為 {max_ctx // 1024}K")
        if kv not in caps["allowed_kv"]:
            old_kv = kv
            kv = hw["default_kv"]
            reason = caps["locked_kv"].get(old_kv, "目前後端不支援")
            tuning_notes.append(f"KV 格式 {old_kv}（{reason}），已自動切換為 {kv}")
        if chunk not in caps["allowed_chunks"]:
            chunk = max(caps["allowed_chunks"])
            tuning_notes.append(f"chunk 已自動調整為 {chunk}（{caps['vram_limit_label']} 保護）")
        if not IS_MAC and int(hw.get("gpu_vram_gb") or 12) <= 12:
            if context >= 65536:
                if hw["backend"] == "hip" and kv == "fp16":
                    kv = "fp8"
                    tuning_notes.append("64K 上下文已自動改用 fp8（KV 顯存減半，維持 100% VRAM 駐留）")
                elif hw["backend"] != "hip" and kv in ("k8v8", "fp8", "fp16"):
                    kv = "k8v4"
                    tuning_notes.append("64K 上下文已自動改用 k8v4（V 快取減半，維持 100% VRAM 駐留）")
        try:
            port = int(params.get("port") or 8081)
        except (TypeError, ValueError):
            port = 8081
        if not (1024 <= port <= 65535) or port == GUI_PORT:
            return {"ok": False, "error": f"連接埠 {port} 無效或與控制台（{GUI_PORT}）重複"}

        if _port_open(port):
            return {"ok": False, "error": f"連接埠 {port} 已被其他程式佔用，請先停止該程式或更換埠號。"}
        if not mdl["ok"] or (req_pack and mdl["pack"] != req_pack) or not ENGINE_EXE.is_file():
            hint = f"./install-mac.sh --pack {req_pack or mdl['pack']}" if IS_MAC else "Install.cmd"
            return {"ok": False, "error": f"找不到模型檔（{req_pack or mdl['pack']}）或引擎執行檔，請先執行 {hint}。"}

        eng_err = _verify_engine_integrity()
        if eng_err:
            return {"ok": False, "error": eng_err}

        # Persist selected pack as default for GUI & Gateway auto-wake
        if _GATEWAY_REF:
            _GATEWAY_REF[0].update_config({"default_pack": mdl["pack"]}, restart_if_running=False)
        else:
            save_gateway_config({**load_gateway_config(), "default_pack": mdl["pack"]})

        if ensure_inkling_thinking_patched is not None:
            try:
                ensure_inkling_thinking_patched(CONTROL_DIR)
            except Exception as e:
                print(f"[gui] warning: could not apply Inkling thinking patch: {e}", file=sys.stderr)

        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        _prune_old_logs(keep=16)
        draft_arg = "dspark" if mode == "dspark" else "off"
        suffix = "-dspark" if mode == "dspark" else ""
        cfg_file = ROOT / f"strata-{mdl['model_key']}{suffix}.json"
        engine_log = LOGS_DIR / f"strata-{mdl['model_key']}{suffix}.log"

        args = [
            "--native", str(mdl["file"]),
            "--max-context", str(context),
            "--kv", kv,
            "--draft", draft_arg,
        ]
        if hw.get("is_rdna2") and int(hw.get("gpu_vram_gb") or 12) <= 12:
            # Strata 0.1.72 (v0.2.21+) auto-budget caps 12 GB RX 6700 XT at ~7.86-8.10 GiB (dropping 15/16 S_K layers);
            # explicit --vram-experts-gb 8.5 (official workaround) keeps all 16/16 S_K expert layers resident in VRAM.
            args += ["--vram-experts-gb", "8.5"]
        if mode == "dspark":
            # Strata 0.1.70+ adaptive drafting: turns off drafting for 40 steps when gain < 0.93
            # (lifts CJK 8.3 -> 18.6 tok/s while keeping JSON 39.4 / coding 35.3 / agent 42.5 tok/s).
            args.append("--draft-adapt")
        if IS_MAC or chunk != 512:
            args += ["--chunk", str(chunk)]
        for vis_name in ("Inkling-2-Mini-Vision-v2.strata", "Inkling-2-Mini-Vision.strata"):
            vis_file = MODELS_DIR / vis_name
            if vis_file.is_file() and (IS_MAC or params.get("vision")):
                args += ["--vision", str(vis_file)]
                break

        # Empirically optimal default temperature: 1.0 for pure decode / high-BW Mac; 0.2 for DSpark burst on base M5 & RDNA2
        default_temp = 1.0 if (mode != "dspark" or hw.get("is_high_bw_mac")) else 0.2
        engine_env: dict[str, str] = {
            # Native upstream Strata 0.1.72+ default thinking level = off ("none") for short-budget API compatibility
            "STRATA_INKLING_EFFORT": "none",
        }
        if IS_MAC:
            # Empirically validated on Apple M5 24 GB (Strata 0.1.72 Metal 4 MPP):
            # - Native FP16 KV + chunk 1024 + SPIN=1 delivers 32.1-32.9 tok/s decode & 478-486 p/s prefill
            # - KEEP_MAPPED_PAGES=1 keeps mmap weights resident across turns (faster boot & agent prefill)
            # - 600s GPU keep-alive window keeps weights hot across Agent pauses (auto-pauses on memory pressure)
            engine_env.update({
                "STRATA_METAL_SPIN": "1",
                "STRATA_METAL_KEEPALIVE_MS": "250",
                "STRATA_METAL_KEEPALIVE_WINDOW_S": "600",
                "STRATA_INK_KEEP_MAPPED_PAGES": "1",
            })
            # Strata 0.1.72 Metal defaults drafting to DFlash 2 (16 KiB SQv2-20 on M5 Max >=64 GiB only);
            # for SQ-10/SQ-15 or <=24 GiB Macs, explicitly select the embedded DSpark drafter when burst mode is requested.
            is_sq20_v2 = mdl["file"].name == "Inkling-2-Mini-SQv2-20.strata"
            if mode == "dspark" and not (is_sq20_v2 and hw.get("is_high_bw_mac") and int(hw.get("gpu_vram_gb") or 0) >= 64):
                engine_env["STRATA_INK_DRAFTER"] = "dspark"
        cfg = {
            "exe": str(ENGINE_EXE),
            "args": args,
            "cwd": str(CONTROL_DIR),
            "tokenizer": str(mdl["tokenizer_dir"]),
            "model_name": mdl["model_key"],
            "aliases": list(dict.fromkeys([mdl["model_key"], "inkling-2-mini-sq-10", "inkling-2-mini-sq-15", "inkling-2-mini-sq-20", "inkling-2-mini", "inkling", "strata"])),
            "arch": "inkling2_loop",
            "backend": hw["backend"],
            "log": str(engine_log),
            "lib_dirs": [] if IS_MAC else [str(ROOT / "engine")],
            "port": port,
            "drafting": draft_arg,
            "parallel": 1,
            "sampling": {"temperature": default_temp},
            "fit_max_tokens": True,
            "open_browser": False,
        }
        if engine_env:
            cfg["env"] = engine_env
        cfg_file.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")

        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        stdout_log = LOGS_DIR / f"server-{mode}-{stamp}.out.log"
        stderr_log = LOGS_DIR / f"server-{mode}-{stamp}.err.log"

        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        env["STRATA_INKLING_EFFORT"] = "none"

        out_f = open(stdout_log, "w", encoding="utf-8")
        err_f = open(stderr_log, "w", encoding="utf-8")
        try:
            popen_kwargs: dict = {
                "cwd": str(CONTROL_DIR),
                "env": env,
                "stdout": out_f,
                "stderr": err_f,
            }
            if IS_WIN:
                popen_kwargs["creationflags"] = CREATE_NO_WINDOW
            else:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(
                [
                    str(PYTHON_EXE),
                    "-u",
                    str(SERVER_SCRIPT),
                    "--engine", "strata",
                    "--config", str(cfg_file),
                    "--port", str(port),
                    "--offline",
                ],
                **popen_kwargs,
            )
        finally:
            out_f.close()
            err_f.close()

        # On macOS, attach caffeinate -i -w <pid> to prevent idle sleep / App Nap while model is loaded
        if IS_MAC and shutil.which("caffeinate"):
            try:
                subprocess.Popen(
                    ["caffeinate", "-i", "-w", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except Exception:
                pass

        _write_state({
            "pid": proc.pid,
            "mode": mode,
            "port": port,
            "context": context,
            "kv": kv,
            "chunk": chunk,
            "pack": mdl["pack"],
            "config": str(cfg_file),
            "engine_log": str(engine_log),
            "stdout": str(stdout_log),
            "stderr": str(stderr_log),
            "started_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        })
        if _GATEWAY_REF:
            _GATEWAY_REF[0].invalidate_cache()
        _MODELS_CACHE["key"] = None
        _CFG_DEFAULTS_CACHE["sig"] = None
        _STATUS_TTL_CACHE["ts"] = 0.0
        return {"ok": True, "pid": proc.pid, "notes": tuning_notes, "status": get_status(force=True)}


def stop_model() -> dict:
    with _LOCK:
        _, proc = _find_alive_server()
        killed: list[int] = []

        if proc is not None:
            try:
                children = proc.children(recursive=True)
            except Exception:
                children = []
            for ch in children:
                try:
                    ch.kill()
                    killed.append(ch.pid)
                except Exception:
                    pass
            try:
                proc.kill()
                killed.append(proc.pid)
            except Exception:
                pass
            psutil.wait_procs([proc] + children, timeout=6)

        root_low = str(ROOT).replace("\\", "/").lower()
        for p in psutil.process_iter(["pid", "name", "exe", "cmdline"]):
            try:
                name = (p.info.get("name") or "").lower()
                exe = (p.info.get("exe") or "").replace("\\", "/").lower()
                cmd = " ".join(p.info.get("cmdline") or []).replace("\\", "/").lower()
                is_our_engine = name in ("strata-inkling.exe", "strata-inkling") and exe.startswith(root_low)
                is_our_srv = "serve/server.py" in cmd and root_low in cmd
                if is_our_engine or is_our_srv:
                    p.kill()
                    killed.append(p.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        if STATE_FILE.is_file():
            try:
                STATE_FILE.unlink()
            except OSError:
                pass

        if _GATEWAY_REF:
            _GATEWAY_REF[0].invalidate_cache()
        _STATE_FILE_CACHE["mtime"] = -1
        _STATE_FILE_CACHE["data"] = None
        _STATUS_TTL_CACHE["ts"] = 0.0
        return {"ok": True, "killed": sorted(set(killed)), "status": get_status(force=True)}


def _tail_lines(path: Path, max_lines: int, max_bytes: int = 256 * 1024) -> list[str]:
    """Read only the last max_bytes of a log file (O(1) w.r.t. file size) and return its last lines."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            start = max(0, size - max_bytes)
            f.seek(start)
            data = f.read()
        if start > 0:
            nl = data.find(b"\n")
            data = data[nl + 1:] if nl != -1 else data
        return data.decode("utf-8", errors="ignore").splitlines()[-max_lines:]
    except OSError:
        return []


def _newest(pattern: str) -> Path | None:
    best: Path | None = None
    best_mt = -1.0
    for p in LOGS_DIR.glob(pattern):
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        if mt > best_mt:
            best, best_mt = p, mt
    return best


def read_logs(kind: str = "engine", max_lines: int = 120) -> dict:
    st = _read_state() or {}
    if kind == "server":
        out_cand = st.get("stdout")
        err_cand = st.get("stderr")
        out_p = Path(out_cand) if (out_cand and Path(out_cand).is_file()) else None
        err_p = Path(err_cand) if (err_cand and Path(err_cand).is_file()) else None
        if not out_p:
            out_p = _newest("server-*.out.log")
        if not err_p:
            err_p = _newest("server-*.err.log")
        lines: list[str] = []
        shown_file = str(out_p or err_p) if (out_p or err_p) else None
        if out_p and out_p.is_file():
            lines.extend(ln for ln in _tail_lines(out_p, max_lines))
        if err_p and err_p.is_file():
            err_lines = _tail_lines(err_p, max_lines)
            if any(ln.strip() for ln in err_lines):
                lines.append("--- STDERR ---")
                lines.extend(err_lines)
        if not any(ln.strip() for ln in lines):
            return {"ok": True, "file": shown_file, "content": "（目前尚無伺服器日誌紀錄，啟動模型後會自動顯示即時日誌）"}
        return {"ok": True, "file": shown_file, "content": "\n".join(lines[-max_lines:])}

    cand = st.get("engine_log")
    if cand and Path(cand).is_file():
        path: Path | None = Path(cand)
    else:
        path = _newest("strata-inkling-*.log")

    if not path or not path.is_file():
        return {"ok": True, "file": None, "content": "（目前尚無引擎日誌紀錄，啟動模型後會自動顯示即時日誌）"}
    try:
        return {"ok": True, "file": str(path), "content": "\n".join(_tail_lines(path, max_lines))}
    except Exception as e:
        return {"ok": False, "file": str(path), "content": f"讀取日誌失敗：{e}"}


class GuiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def log_message(self, format: str, *args) -> None:
        return

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")

    def _send_json(self, obj: dict, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str) -> None:
        try:
            mt = path.stat().st_mtime_ns
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        key = str(path)
        cached = _STATIC_FILE_CACHE.get(key)
        if cached and cached[0] == mt:
            data = cached[1]
        else:
            data = path.read_bytes()
            _STATIC_FILE_CACHE[key] = (mt, data)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        if content_type.startswith("text/html"):
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            )
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self) -> bool:
        """Defend against DNS rebinding: only accept requests addressed to the loopback console host."""
        host = (self.headers.get("Host") or "").strip().lower()
        return host in ALLOWED_GUI_HOSTS

    def _origin_ok(self) -> bool:
        """CSRF defense for state-changing requests: require same-origin + custom header + JSON content type.
        A custom header forces a CORS preflight, which this server never approves for foreign origins."""
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in ALLOWED_GUI_ORIGINS:
            return False
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in ("same-origin", "none"):
            return False
        if self.headers.get("X-Inkling-GUI") != "1":
            return False
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if self.command == "POST" and ctype and ctype != "application/json":
            return False
        return True

    def _read_body_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 0 or length > GUI_MAX_BODY_BYTES:
            self.close_connection = True
            return {}
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def do_OPTIONS(self) -> None:
        # Never approve cross-origin preflights.
        self.send_response(HTTPStatus.FORBIDDEN)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if not self._host_ok():
            return self._send_json({"ok": False, "error": "forbidden host"}, status=403)
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path
        if p in ("/", "/index.html"):
            return self._send_file(GUI_DIR / "index.html", "text/html; charset=utf-8")
        if p == "/inkling.png":
            return self._send_file(GUI_DIR / "inkling.png", "image/png")
        if p == "/favicon.ico":
            return self._send_file(GUI_DIR / "inkling.ico", "image/x-icon")
        if p == "/api/ping":
            return self._send_json({"ok": True, "app": "strata-inkling-gui", "pid": os.getpid()})
        # Sensitive read endpoints (API key, logs, request history) also require the GUI header.
        if p.startswith("/api/") and self.headers.get("X-Inkling-GUI") != "1":
            return self._send_json({"ok": False, "error": "forbidden"}, status=403)
        if p == "/api/status":
            return self._send_json(get_status())
        if p == "/api/gateway/status":
            return self._send_json({"ok": True, "gateway": _get_gateway().status()})
        if p == "/api/gateway/requests":
            return self._send_json({"ok": True, "requests": _get_gateway().recent_requests()})
        if p == "/api/logs":
            qs = urllib.parse.parse_qs(parsed.query)
            kind = (qs.get("kind") or ["engine"])[0]
            kind = kind if kind in ("engine", "server") else "engine"
            try:
                lines = int((qs.get("lines") or ["120"])[0])
            except ValueError:
                lines = 120
            return self._send_json(read_logs(kind, min(max(lines, 20), 500)))
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self._host_ok() or not self._origin_ok():
            self.close_connection = True
            return self._send_json({"ok": False, "error": "forbidden (cross-site request blocked)"}, status=403)
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path
        if p == "/api/start":
            return self._send_json(start_model(self._read_body_json()))
        if p == "/api/stop":
            return self._send_json(stop_model())
        if p == "/api/gateway/start":
            body = self._read_body_json()
            gw = _get_gateway()
            body["enabled"] = True
            return self._send_json(gw.start(body))
        if p == "/api/gateway/stop":
            gw = _get_gateway()
            gw.update_config({"enabled": False}, restart_if_running=False)
            return self._send_json(gw.stop())
        if p == "/api/gateway/config":
            return self._send_json(_get_gateway().update_config(self._read_body_json(), restart_if_running=True))
        if p == "/api/open_chat":
            st = get_status()
            url = st["endpoints"]["chat_ui"]
            opened = False
            if IS_MAC:
                try:
                    subprocess.Popen(["open", "-a", "Safari", url], start_new_session=True)
                    opened = True
                except Exception:
                    opened = bool(webbrowser.open(url))
            elif IS_WIN:
                try:
                    os.startfile(url)  # type: ignore[attr-defined]
                    opened = True
                except Exception:
                    try:
                        subprocess.Popen(["cmd", "/c", "start", "", url], creationflags=CREATE_NO_WINDOW)
                        opened = True
                    except Exception:
                        opened = bool(webbrowser.open(url))
            else:
                opened = bool(webbrowser.open(url))
            return self._send_json({"ok": True, "url": url, "opened": opened})
        if p == "/api/open_folder":
            body = self._read_body_json()
            target = LOGS_DIR if body.get("target") == "logs" else ROOT
            target.mkdir(parents=True, exist_ok=True)
            if IS_WIN:
                os.startfile(str(target))
            elif IS_MAC:
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
            return self._send_json({"ok": True, "path": str(target)})
        if p == "/api/shutdown_gui":
            body = self._read_body_json()
            if body.get("stop_model"):
                stop_model()
            self._send_json({"ok": True})
            threading.Thread(target=self._delayed_shutdown, daemon=True).start()
            return
        if p == "/api/chat_stream":
            return self._handle_chat_stream()
        self.send_error(HTTPStatus.NOT_FOUND)

    def _delayed_shutdown(self) -> None:
        time.sleep(0.25)
        if _HTTPD_REF:
            _HTTPD_REF[0].shutdown()

    def _handle_chat_stream(self) -> None:
        body = self._read_body_json()
        st = get_status()
        if st["state"] != "running":
            return self._send_json({"ok": False, "error": "模型尚未啟動完成，請先點擊「啟動模型服務」。"}, status=503)

        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return self._send_json({"ok": False, "error": "請輸入測試問題。"}, status=400)

        try:
            max_tokens = min(max(int(body.get("max_tokens") or 512), 16), 4096)
        except (TypeError, ValueError):
            max_tokens = 512
        try:
            temperature = float(body.get("temperature") if body.get("temperature") is not None else 1.0)
        except (TypeError, ValueError):
            temperature = 1.0
        temperature = min(max(temperature, 0.0), 2.0)
        prompt = prompt[:200_000]
        effort = str(body.get("reasoning_effort") or "none").strip().lower()
        if effort not in ("none", "minimal", "low", "medium", "high", "xhigh", "max"):
            effort = "none"
        port = st["port"]
        model_id = st["files"]["model_key"]

        payload = json.dumps({
            "model": model_id,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "reasoning_effort": effort,
            "stream": True,
            "stream_options": {"include_usage": True},
        }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        def _write_sse(data: bytes) -> None:
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            self.wfile.flush()

        t0 = time.perf_counter()
        t_first = None
        conn = None
        reusable = False
        try:
            conn, resp = _GUI_POOL.request(
                int(port),
                "POST",
                "/v1/chat/completions",
                body=payload,
                headers={"Content-Type": "application/json"},
                timeout=240.0,
            )
            read_fn = resp.read1 if hasattr(resp, "read1") else resp.read
            tail_buf = b""
            done_seen = False
            while True:
                raw_chunk = read_fn(16384)
                if not raw_chunk:
                    break
                if done_seen:
                    continue
                lines = (tail_buf + raw_chunk).split(b"\n")
                tail_buf = lines.pop()
                batch_out: list[bytes] = []
                for raw in lines:
                    if not raw.startswith(b"data:"):
                        continue
                    data_b = raw[5:].strip()
                    if not data_b:
                        continue
                    if data_b == b"[DONE]":
                        done_ev = {"done": True, "elapsed_s": round(time.perf_counter() - t0, 2)}
                        batch_out.append(b"data: " + json.dumps(done_ev, separators=(",", ":")).encode("utf-8") + b"\n\n")
                        done_seen = True
                        break
                    ev = json.loads(data_b)
                    out: dict = {}
                    ch = ev.get("choices") or []
                    if ch:
                        delta = ch[0].get("delta") or {}
                        reasoning_piece = delta.get("reasoning_content") or ""
                        content_piece = delta.get("content") or ""
                        if reasoning_piece or content_piece:
                            if t_first is None:
                                t_first = time.perf_counter()
                                out["ttft_s"] = round(t_first - t0, 2)
                            if reasoning_piece:
                                out["reasoning_delta"] = reasoning_piece
                            if content_piece:
                                out["delta"] = content_piece
                    if ev.get("usage"):
                        out["usage"] = ev["usage"]
                    if ev.get("timings"):
                        out["timings"] = ev["timings"]
                    if out:
                        batch_out.append(b"data: " + json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n\n")
                if batch_out:
                    _write_sse(b"".join(batch_out))
            reusable = (not resp.will_close) and resp.isclosed()
        except Exception as e:
            err_ev = {"error": str(e)}
            try:
                _write_sse(b"data: " + json.dumps(err_ev, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n\n")
            except Exception:
                self.close_connection = True
        finally:
            if conn is not None:
                if reusable:
                    _GUI_POOL.release(int(port), conn)
                else:
                    _GUI_POOL.discard(conn)
            if not self.close_connection:
                try:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except Exception:
                    self.close_connection = True


def open_app_window(url: str) -> None:
    profile_dir = GUI_DIR / ".app-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    if IS_WIN:
        candidates = [
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / r"Microsoft\Edge\Application\msedge.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / r"Microsoft\Edge\Application\msedge.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / r"Google\Chrome\Application\chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / r"Google\Chrome\Application\chrome.exe",
        ]
        for browser in candidates:
            if browser.is_file():
                subprocess.Popen(
                    [
                        str(browser),
                        f"--app={url}",
                        f"--user-data-dir={profile_dir}",
                        "--window-size=1260,860",
                        "--no-first-run",
                        "--no-default-browser-check",
                        # Lightweight console: render on CPU so Chromium's GPU process does not
                        # take 150-300 MB of dedicated VRAM away from the 12 GB model budget.
                        "--disable-gpu",
                        "--disable-gpu-compositing",
                        "--disable-extensions",
                        "--disable-background-networking",
                    ],
                    creationflags=CREATE_NO_WINDOW,
                )
                return
    elif IS_MAC:
        subprocess.Popen(["open", "-a", "Safari", url], start_new_session=True)
        return
    webbrowser.open(url)


def run_server() -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    psutil.cpu_percent(interval=None)
    gw = _get_gateway()
    if gw.config.get("enabled", True):
        gw.start()
    httpd = _FastThreadingHTTPServer((GUI_HOST, GUI_PORT), GuiHandler)
    _HTTPD_REF.append(httpd)
    GUI_STATE_FILE.write_text(json.dumps({"pid": os.getpid(), "port": GUI_PORT}), encoding="utf-8")
    try:
        httpd.serve_forever()
    finally:
        gw.stop()
        httpd.server_close()
        if GUI_STATE_FILE.is_file():
            try:
                GUI_STATE_FILE.unlink()
            except OSError:
                pass


def launch_gui() -> None:
    url = f"http://{GUI_HOST}:{GUI_PORT}"
    if not _fetch_json(f"{url}/api/ping", timeout=0.6):
        exe = str(PYTHONW_EXE if PYTHONW_EXE.is_file() else PYTHON_EXE)
        popen_kwargs: dict = {"cwd": str(ROOT)}
        if IS_WIN:
            popen_kwargs["creationflags"] = CREATE_NO_WINDOW
        else:
            popen_kwargs["start_new_session"] = True
            popen_kwargs["stdout"] = subprocess.DEVNULL
            popen_kwargs["stderr"] = subprocess.DEVNULL
        subprocess.Popen([exe, str(Path(__file__).resolve()), "--serve"], **popen_kwargs)
        deadline = time.time() + 12.0
        while time.time() < deadline:
            if _fetch_json(f"{url}/api/ping", timeout=0.5):
                break
            time.sleep(0.2)
    open_app_window(url)


if __name__ == "__main__":
    if "--serve" in sys.argv:
        run_server()
    else:
        launch_gui()
