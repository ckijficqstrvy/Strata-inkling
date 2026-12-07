#!/usr/bin/env python3
"""End-to-end health, speed, and multi-protocol verification script for Strata Inkling-2-Mini."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import socket
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
PORT = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 8081
GW_PORT = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 11435


def _load_gw_api_key() -> str:
    cfg_path = ROOT / "gateway-config.json"
    if not cfg_path.is_file():
        return ""
    try:
        return str(json.loads(cfg_path.read_text(encoding="utf-8-sig")).get("api_key") or "").strip()
    except Exception:
        return ""


def _conn(port: int, timeout: float = 10.0) -> http.client.HTTPConnection:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    c.connect()
    if c.sock is not None:
        try:
            c.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
    return c


def _get_json(port: int, path: str, timeout: float = 5.0) -> dict:
    c = _conn(port, timeout=timeout)
    try:
        c.request("GET", path, headers={"Connection": "close"})
        r = c.getresponse()
        return json.loads(r.read())
    finally:
        c.close()


def _post_json(port: int, path: str, payload: dict, headers: dict | None = None, timeout: float = 60.0) -> dict:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    hdrs = {"Content-Type": "application/json", "Connection": "close", **(headers or {})}
    c = _conn(port, timeout=timeout)
    try:
        c.request("POST", path, body=body, headers=hdrs)
        r = c.getresponse()
        return json.loads(r.read())
    finally:
        c.close()


def check() -> None:
    health = _get_json(PORT, "/health")
    print("Health:", health)

    models_obj = _get_json(PORT, "/v1/models")
    model_ids = [m["id"] for m in models_obj.get("data", [])]
    model_id = model_ids[0] if model_ids else "inkling-2-mini-sq-10"
    print("Models:", model_ids)

    cases = [
        ("zh_tw", "請用繁體中文簡要介紹 Mixture of Experts（MoE）模型在本機運作的三大優勢（約 80 字）。", 160, 1.0),
        ("code", "Write a concise Python binary search function with type hints.", 160, 0.2),
    ]
    for name, prompt, max_tok, temp in cases:
        body = json.dumps({
            "model": model_id,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tok,
            "temperature": temp,
            "stream": True,
            "stream_options": {"include_usage": True},
        }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        c = _conn(PORT, timeout=120.0)
        t0 = time.perf_counter()
        t_first = None
        chunks = []
        usage = timings = None
        try:
            c.request("POST", "/v1/chat/completions", body=body, headers={"Content-Type": "application/json", "Connection": "close"})
            resp = c.getresponse()
            while True:
                raw = resp.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="ignore").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                ev = json.loads(payload)
                if ev.get("usage"):
                    usage = ev["usage"]
                if ev.get("timings"):
                    timings = ev["timings"]
                ch = ev.get("choices") or []
                if ch:
                    piece = (ch[0].get("delta") or {}).get("content") or ""
                    if piece:
                        if t_first is None:
                            t_first = time.perf_counter()
                        chunks.append(piece)
        finally:
            c.close()
        t1 = time.perf_counter()
        text = "".join(chunks)
        tps = (timings or {}).get("predicted_per_second") or 0
        pps = (timings or {}).get("prompt_per_second") or 0
        ctok = (usage or {}).get("completion_tokens") or 0
        print(f"\n[{name}] gen={ctok} tok | prefill={pps:.1f} tok/s | decode={tps:.1f} tok/s | ttft={(t_first - t0) if t_first else (t1 - t0):.2f}s")
        print(text[:240].replace("\n", " "))

    # Optional Open Agent Gateway verification if listening
    try:
        gw_h = _get_json(GW_PORT, "/health", timeout=2.0)
    except Exception:
        return

    print(f"\n--- Open Agent Gateway (http://127.0.0.1:{GW_PORT}) ---")
    print("Gateway Health:", gw_h)
    lats = []
    kc = _conn(GW_PORT, timeout=2.0)
    try:
        for _ in range(20):
            ts = time.perf_counter()
            kc.request("GET", "/health", headers={"Connection": "keep-alive"})
            kr = kc.getresponse()
            kr.read()
            lats.append((time.perf_counter() - ts) * 1000.0)
    finally:
        kc.close()
    print(f"Gateway /health latency (Keep-Alive): median={statistics.median(lats):.3f} ms | max={max(lats):.3f} ms")

    # Verify Ollama /api/chat
    gw_key = _load_gw_api_key()
    auth_hdrs = {"Authorization": f"Bearer {gw_key}"} if gw_key else {}
    ol_resp = _post_json(
        GW_PORT,
        "/api/chat",
        {
            "model": "inkling-2-mini:latest",
            "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
            "stream": False,
            "options": {"num_predict": 16, "temperature": 0.0},
        },
        headers=auth_hdrs,
    )
    print("Ollama /api/chat:", (ol_resp.get("message") or {}).get("content", "").strip()[:80])

    # Verify Anthropic /v1/messages
    an_hdrs = {"anthropic-version": "2023-06-01"}
    if gw_key:
        an_hdrs["x-api-key"] = gw_key
    an_resp = _post_json(
        GW_PORT,
        "/v1/messages",
        {
            "model": model_id,
            "max_tokens": 24,
            "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
        },
        headers=an_hdrs,
    )
    content_blocks = an_resp.get("content") or []
    an_txt = "".join(b.get("text", "") for b in content_blocks if isinstance(b, dict)).strip()
    print("Anthropic /v1/messages:", an_txt[:80])


if __name__ == "__main__":
    check()
