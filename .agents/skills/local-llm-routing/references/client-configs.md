# Remote Tailscale Client Configurations (Calling Back to Windows PC)

Replace `<WIN_TAILSCALE_IP>` with your Windows workstation's Tailscale IP (e.g. `100.x.y.z`) or MagicDNS hostname (e.g. `win-workstation`).

---

## 0. Windows Host Network Status & Security Notes

Both services on the Windows GPU workstation are configured for Tailscale inbound access:

1. **Scenario 1 (LM Studio `:1234`)**:
   * Listening on `0.0.0.0:1234` with Windows Firewall inbound allow (`lm studio.exe`).
2. **Scenario 2 (Strata Open Agent Gateway `:11435`)**:
   * Configured in `G:\AI\Strata-inkling\gateway-config.json`:
     ```json
     {
       "host": "0.0.0.0",
       "port": 11435,
       "api_key": "",
       "auto_wake": true,
       "idle_unload_min": 15
     }
     ```
   * Live-reloaded via `POST http://127.0.0.1:8088/api/gateway/config` with header `X-Inkling-GUI: 1` (required by GUI CSRF protection), or via the GUI console / restarting the gateway.
   * *Context & KV profile (Strata `0.1.73` HIP)*: Use `"default_context": 32768, "default_kv": "fp8"` (plus automatic `--vram-experts-gb 8.5` on 12 GB RDNA2) for peak speed (`~37–39 tok/s` on clean VRAM), or `"default_context": 65536, "default_kv": "fp8"` (`~10.83 GiB` total with `0.1.73` Elastic K/V Cache + VRAM Guard) for 64K Agents. Legacy `k8v8`/`k8v4` values are automatically normalized to `fp8` by `gui/app.py` since `0.1.72+` HIP only supports `fp8`/`fp16`.
   * *Hardening tip*: If this workstation connects to untrusted LAN/Wi-Fi, either set `"api_key"` in `gateway-config.json` (protected by constant-time compare + brute-force rate limiting) or restrict `"host"` to the Windows Tailscale IP (`100.x.y.z`) instead of `0.0.0.0`.
3. **Remote Switching via SSH (`:22`)**:
   * Windows OpenSSH Server (`sshd`) listens on Tailscale port `22` with ED25519 key auth so external machines can invoke `switch-local-llm.ps1` automatically whenever switching between Scenario 1 and Scenario 2.

### 0.1 Background Embedding CPU Isolation & VRAM Spill Diagnostics (Windows 12 GB)

1. **Lock Ollama `qwen3-embedding:0.6b` to CPU (`0 MB` VRAM, `num_ctx 8192`)**:
   ```powershell
   ollama cp qwen3-embedding:0.6b qwen3-embedding:0.6b-gpu
   @"
   FROM qwen3-embedding:0.6b-gpu
   PARAMETER num_gpu 0
   PARAMETER num_ctx 8192
   "@ | Set-Content -Encoding utf8 Modelfile.qwen3-embed
   ollama create qwen3-embedding:0.6b -f Modelfile.qwen3-embed
   ollama stop qwen3-embedding:0.6b
   # Restore GPU default anytime:
   # ollama cp qwen3-embedding:0.6b-gpu qwen3-embedding:0.6b
   ```

2. **Lock LM Studio `text-embedding-qwen3-embedding-0.6b` to CPU (`contextLength 8192`)**:
   Write UTF-8 (without BOM) to `%USERPROFILE%\.lmstudio\.internal\user-concrete-model-default-config\Qwen\Qwen3-Embedding-0.6B-GGUF\Qwen3-Embedding-0.6B-Q8_0.gguf.json`:
   ```json
   {
     "preset": "",
     "operation": { "fields": [] },
     "load": {
       "fields": [
         { "key": "embedding.load.contextLength", "value": 8192 },
         { "key": "embedding.load.llama.acceleration.offloadRatio", "value": "off" }
       ]
     }
   }
   ```
   Then reload via CLI (omitting `--gpu`/`-c` so the saved default is applied):
   ```powershell
   lms unload text-embedding-qwen3-embedding-0.6b
   lms load text-embedding-qwen3-embedding-0.6b --identifier text-embedding-qwen3-embedding-0.6b -y
   ```

3. **Check Per-Process Dedicated vs Shared VRAM (and Restart Strata After Freeing VRAM)**:
   ```powershell
   Get-Counter '\GPU Process Memory(*)\Dedicated Usage','\GPU Process Memory(*)\Shared Usage' |
     ForEach-Object { $_.CounterSamples } |
     Where-Object { $_.CookedValue -gt 50MB } |
     Select-Object @{N='Proc';E={ if ($_.InstanceName -match 'pid_(\d+)_') { $p=[int]$Matches[1]; "$p " + ((Get-Process -Id $p -EA 0).ProcessName) } else { $_.InstanceName } }},
                   @{N='Type';E={ if ($_.Path -like '*Dedicated*') {'Dedicated'} else {'Shared'} }},
                   @{N='MB';E={[math]::Round($_.CookedValue/1MB,1)}} |
     Sort-Object MB -Descending | Format-Table -AutoSize
   ```
   > **Important**: Always restart Strata (`Stop-Inkling` -> `Start-Inkling`, or via `http://127.0.0.1:8088`) after unloading background GPU consumers so `strata-inkling` reallocates back into Dedicated VRAM.

---

## 1. Scenario 1: LM Studio `ternary-bonsai-2.5-27b` (`:1234`)

### 1.1 Fast Direct Answer (`reasoning: "off"`, Recommended for Short Outputs / Agents)

```bash
curl -s "http://${WIN_LLM_HOST}:1234/api/v1/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "ternary-bonsai-2.5-27b",
    "input": "請用繁體中文一句話說明什麼是 KV Cache。",
    "reasoning": "off",
    "max_output_tokens": 256,
    "temperature": 0.2
  }'
```

Set `"reasoning": "on"` and increase `max_output_tokens >= 2048` when deeper reasoning is needed.

### 1.2 OpenAI Python SDK

> Note: `/v1/chat/completions` defaults to thinking ON. Always set `max_tokens >= 2048` so reasoning does not exhaust the budget before returning content.

```python
import os
from openai import OpenAI

host = os.environ["WIN_LLM_HOST"]
client = OpenAI(base_url=f"http://{host}:1234/v1", api_key="lm-studio")
resp = client.chat.completions.create(
    model="ternary-bonsai-2.5-27b",
    messages=[{"role": "user", "content": "請用繁體中文解釋 Python decorator。"}],
    temperature=0.2,
    max_tokens=2048,
)
print(resp.choices[0].message.content)
```

### 1.3 Vision / Screenshot Input (OpenAI Format)

```python
import base64, os
from pathlib import Path
from openai import OpenAI

host = os.environ["WIN_LLM_HOST"]
b64 = base64.b64encode(Path("screenshot.png").read_bytes()).decode("ascii")
client = OpenAI(base_url=f"http://{host}:1234/v1", api_key="lm-studio")
resp = client.chat.completions.create(
    model="ternary-bonsai-2.5-27b",
    messages=[
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "請用繁體中文摘要這張截圖的錯誤訊息與解法。"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }
    ],
    max_tokens=2048,
)
print(resp.choices[0].message.content)
```

---

## 2. Scenario 2: Strata `Inkling-2-Mini` Open Agent Gateway (`:11435`)

### 2.1 Claude Code (from macOS / Linux / WSL back to Windows PC)

```bash
export ANTHROPIC_BASE_URL="http://${WIN_LLM_HOST}:11435"
export ANTHROPIC_API_KEY="${WIN_INKLING_API_KEY:-local}"
export ANTHROPIC_MODEL="inkling-2-mini"
claude
```

### 2.2 Anthropic Python SDK

```python
import os, anthropic

host = os.environ["WIN_LLM_HOST"]
client = anthropic.Anthropic(
    base_url=f"http://{host}:11435",
    api_key=os.environ.get("WIN_INKLING_API_KEY", "local"),
)
msg = client.messages.create(
    model="inkling-2-mini",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Refactor this loop for clarity and O(n) time."}],
)
print(msg.content[0].text)
```

### 2.3 OpenAI Python SDK with On-Demand `reasoning_effort`

```python
import os
from openai import OpenAI

host = os.environ["WIN_LLM_HOST"]
client = OpenAI(
    base_url=f"http://{host}:11435/v1",
    api_key=os.environ.get("WIN_INKLING_API_KEY", "local"),
)

# Fast direct answer (default reasoning_effort="none")
resp = client.chat.completions.create(
    model="inkling-2-mini",
    messages=[{"role": "user", "content": "Write pytest cases for an LRU cache."}],
    temperature=0.2,
    max_tokens=1024,
)

# Deep reasoning on demand: "none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max"
deep = client.chat.completions.create(
    model="inkling-2-mini",
    messages=[{"role": "user", "content": "Find the deadlock in this async lock."}],
    extra_body={"reasoning_effort": "medium"},
    max_tokens=2048,
)
```

### 2.4 Ollama-Compatible Clients (`Open WebUI`, `Continue`, `ChatOllama`, `curl`)

```bash
curl -s "http://${WIN_LLM_HOST}:11435/api/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "inkling-2-mini:latest",
    "messages": [{"role": "user", "content": "Summarize this git diff."}],
    "stream": false
  }'
```

### 2.5 IDE Extensions (`Cline`, `Roo Code`, `Cursor`, `Continue`) on Mac / Linux

* **Scenario 1 (繁中 / 看圖)**
  * Base URL: `http://<WIN_TAILSCALE_IP>:1234/v1`
  * Model: `ternary-bonsai-2.5-27b`
  * API Key: `lm-studio`
* **Scenario 2 (長文 / 英文寫碼 / Agent)**
  * Base URL: `http://<WIN_TAILSCALE_IP>:11435/v1` *(OpenAI)* or `http://<WIN_TAILSCALE_IP>:11435` *(Anthropic)*
  * Model: `inkling-2-mini`
  * API Key: `local` *(or your `gateway-config.json` `api_key`)*
