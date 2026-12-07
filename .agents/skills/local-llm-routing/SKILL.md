---
name: local-llm-routing
description: >-
  Connect external machines (macOS, Linux, WSL) back to the Windows GPU workstation
  over Tailscale to use its two optimized local LLM backends: Scenario 1 (LM Studio
  ternary-bonsai-2.5-27b on port 1234 for Traditional Chinese, vision/screenshots,
  and general Q&A/coding) and Scenario 2 (Strata Inkling-2-Mini Open Agent Gateway on
  port 11435 for long-context prefill, English coding, Claude Code, and multi-protocol
  OpenAI/Anthropic/Ollama agents). Use when a remote or WSL agent needs to call the
  Windows host's GPU models or switch between Scenario 1 and Scenario 2 safely on a
  12 GB VRAM GPU.
---

# Remote Windows Local LLM Routing over Tailscale

This skill is meant to be installed on **external / client machines** (MacBook Pro, Linux boxes, WSL) so their Agents can call back to the **Windows RX 6700 XT (12 GB) workstation** over Tailscale.

## 0. Required Environment Variables (on Client Machine)

Set these in the client machine's shell profile (or pass per command):

```bash
# Windows workstation Tailscale MagicDNS name or Tailscale IP (100.x.y.z)
export WIN_LLM_HOST="<WIN_TAILSCALE_IP_OR_HOSTNAME>"

# SSH target on the Windows workstation (only needed when switching scenarios)
export WIN_LLM_SSH="<WIN_USER>@<WIN_TAILSCALE_IP_OR_HOSTNAME>"

# Path to switch-local-llm.ps1 on the Windows workstation
export WIN_LLM_SWITCH_PS1='G:\AI\Strata-inkling\.agents\skills\local-llm-routing\scripts\switch-local-llm.ps1'

# Optional: Strata Gateway API key (if configured in Windows gateway-config.json)
export WIN_INKLING_API_KEY="local"
```

## 1. Routing Matrix (Which Scenario to Use)

| Scenario / Task | Target Backend on Windows | Model ID | Tailscale Endpoint | When to Pick |
| :--- | :--- | :--- | :--- | :--- |
| **Scenario 1**: 繁體中文對話/寫作、翻譯、看圖/截圖 OCR、單題演算法與一般問答 | **LM Studio** (`llama.cpp` Vulkan) | `ternary-bonsai-2.5-27b` | `http://$WIN_LLM_HOST:1234` | Qwen3.8-27B 原生繁中與看圖強；12 GB 顯卡上單題邏輯與演算法準確度高於 SQ-10 |
| **Scenario 2**: Claude Code / Cline / Cursor / 自動化 Agent、貼入長程式碼（3K+ tokens）、英文重度編程 | **Strata Open Agent Gateway** (原生 HIP `gfx1031`) | `inkling-2-mini` | `http://$WIN_LLM_HOST:11435` | 單埠相容 OpenAI/Anthropic/Ollama/LM Studio、長文 Prefill 快 2×+、預設不亂燒思考 token |

## 2. Golden Rule: 12 GB VRAM Mutual Exclusion

The Windows host has **12 GB VRAM**, and each model uses ~10.5–11.5 GB. **Never load Scenario 1 and Scenario 2 at the same time.**

Before sending inference requests, use the bundled client helper [scripts/win-llm.sh](./scripts/win-llm.sh) (works on macOS, Linux, and WSL):

```bash
# 1. Check status over Tailscale HTTP (no SSH needed)
./scripts/win-llm.sh status

# 2. Ensure Scenario 1 (Bonsai 2.5) is loaded with optimized KV quant & MTP
#    (Skips SSH if already loaded cleanly; otherwise stops Inkling and loads Bonsai via SSH)
./scripts/win-llm.sh bonsai 64k-q4   # 64K + Q4_0 KV + Vision (default)
./scripts/win-llm.sh bonsai 32k-q8   # 32K + Q8_0 KV + Vision (faster prefill & higher KV fidelity)

# 3. Ensure Scenario 2 (Inkling-2-Mini) is ready on :11435
#    - If Inkling is already ready (or Gateway auto_wake=true and Bonsai is unloaded), no SSH is needed!
#    - If Bonsai is currently loaded, automatically unloads LM Studio and starts Inkling via SSH.
./scripts/win-llm.sh inkling fast    # Recommended default (Strata 0.1.73: --draft off, --kv fp8, --vram-experts-gb 8.5, 32K + Elastic K/V)
./scripts/win-llm.sh inkling dspark  # Optional: deterministic (t<=0.2) English math/code burst
#    - Note: Strata 0.1.72+ HIP backend dropped k8v8/k8v4 (fp8 or fp16 only); gui/app.py automatically
#      normalizes legacy k8v8/k8v4 configs to fp8 and injects --vram-experts-gb 8.5 on 12 GB RDNA2.

# 4. Release 100% GPU VRAM on Windows host when done
./scripts/win-llm.sh stop
```

---

## 3. Scenario 1: Calling `ternary-bonsai-2.5-27b` over Tailscale (`:1234`)

* **LM Studio Native Chat API (Recommended for thinking control)**: `POST http://$WIN_LLM_HOST:1234/api/v1/chat`
* **OpenAI-Compatible API**: `http://$WIN_LLM_HOST:1234/v1` (`/v1/chat/completions`, `/v1/models`)
* **Model ID**: `ternary-bonsai-2.5-27b`

### Critical Rules for Remote Agents
1. **Prevent empty replies from `<think>` starvation**:
   * OpenAI `/v1/chat/completions` defaults to thinking **ON** and can burn 500–1200+ reasoning tokens before outputting content. Always set `max_tokens >= 2048` on `/v1/chat/completions`.
   * For short or fast direct responses, call `POST http://$WIN_LLM_HOST:1234/api/v1/chat` with `"reasoning": "off"` (or `"on"` when deep reasoning is needed).
2. **Watch long-prompt prefill latency**: Under `64k-q4`, prompts >4K tokens prefill slowly on RDNA2 (`<50 p/s`). Switch to `bonsai 32k-q8` or route heavy prompts to Scenario 2.
3. **Never rely on LM Studio GUI defaults**: GUI reloads can reset parameters to `128K / F16 KV / parallel=4` (18.5 GB spill). If `./scripts/win-llm.sh status` shows `context_length > 65536` or `parallel > 1`, re-run `./scripts/win-llm.sh bonsai 64k-q4 --force`.
4. **Vision**: `mmproj-BF16.gguf` is loaded by default. Send standard OpenAI `image_url` base64 data URIs to `/v1/chat/completions`.

---

## 4. Scenario 2: Calling `Inkling-2-Mini` over Tailscale (`:11435`)

Single port `11435` exposes all four protocols simultaneously:

* **OpenAI-Compatible**: `http://$WIN_LLM_HOST:11435/v1` (`/v1/chat/completions`, `/v1/completions`, `/v1/responses`, `/v1/models`)
* **Anthropic Messages (Claude Code / Anthropic SDK)**: `http://$WIN_LLM_HOST:11435` (`/v1/messages`)
* **Ollama-Compatible**: `http://$WIN_LLM_HOST:11435` (`/api/chat`, `/api/generate`, `/api/tags`, `/api/ps`)
* **Health Check**: `GET http://$WIN_LLM_HOST:11435/health`
* **Model ID**: `inkling-2-mini` (also accepts `inkling-2-mini-sq-10`, `inkling-2-mini:latest`)

### Critical Rules for Remote Agents
1. **Thinking depth (`reasoning_effort`)**: External API calls default to `none` (safe for short `max_tokens` agents; native on Strata `0.1.72+` — currently engine `0.1.73` / control `0.1.75.2` — via `STRATA_INKLING_EFFORT=none`). Pass `"reasoning_effort": "minimal" | "low" | "medium" | "high" | "xhigh" | "max"` (or `X-Thinking-Level` header) when deeper reasoning is required.
2. **Zero-SSH Auto-Wake & Strata `0.1.73` HIP Tuning (`fp8` KV + `--vram-experts-gb 8.5` + Elastic K/V)**: Windows Strata Gateway listens on `0.0.0.0:11435` (or dedicated Tailscale IP `100.x.y.z`) with `auto_wake: true`. When Scenario 1 (Bonsai) is NOT loaded, any Tailscale client can call `http://$WIN_LLM_HOST:11435` directly—the first request wakes Inkling in ~8.6–13s. On Strata `0.1.72+` HIP, `k8v8`/`k8v4` are no longer supported (`fp8` or `fp16` only); `gui/app.py` automatically normalizes `k8v8`/`k8v4` to `fp8` and passes `--vram-experts-gb 8.5` on 12 GB RDNA2 so all 16/16 S_K expert layers stay in VRAM, while `0.1.73` adds Elastic K/V Cache + VRAM Guard to prevent OOM under desktop memory pressure.
3. **Vision Security Policy**: The external Gateway only accepts inline base64 `data:image/...` URIs (local file paths and remote URLs are blocked with HTTP 400).
4. **Background Embedding & VRAM Spill Prevention (Ollama, LM Studio, & `dwm.exe`)**:
   * Never let background embedding models occupy GPU VRAM on the 12 GB Windows host. Lock both **Ollama `qwen3-embedding:0.6b`** (`num_gpu 0`, `num_ctx 8192` -> `0 MB` VRAM, ~735 ms on CPU) and **LM Studio `text-embedding-qwen3-embedding-0.6b`** (`offloadRatio: "off"`, `contextLength: 8192` -> drops LM Studio Dedicated VRAM from `2,104 MB` to `~421 MB`, ~211 ms) to CPU-only so they safely coexist with Scenario 1 & 2 (freeing ~5.8 GB VRAM total).
   * Gateway `:11435` + Tailscale overhead is negligible (`~9–39 ms`). If remote speed drops below ~20 tok/s (e.g. ~6 tok/s), check Windows `Dedicated` vs `Shared` VRAM spill — including `dwm.exe` VRAM bloat (reset GPU driver with `Win+Ctrl+Shift+B` if `dwm.exe` > 1 GB) — and **restart Strata** after freeing VRAM (commands in [references/client-configs.md](./references/client-configs.md)).

---

## 5. Verification & Client Snippets

* Verify connectivity from any external Tailscale machine:
  ```bash
  curl -sf "http://$WIN_LLM_HOST:1234/api/v0/models" | head -c 200
  curl -sf "http://$WIN_LLM_HOST:11435/health"
  ```
* Ready-to-copy client recipes (Claude Code, Python OpenAI/Anthropic SDK, Node `fetch`, `curl`, Vision, Cline/Roo/Cursor, Ollama API, Windows host Tailscale setup): read [references/client-configs.md](./references/client-configs.md).
