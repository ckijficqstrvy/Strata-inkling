# Strata Inkling-2-Mini 本機部署專案（Strata v0.2.25 / v0.2.28 · 引擎 0.1.73 · 控制層 0.1.75.2 · GUI 控制台 · Open Agent Gateway）

針對 **macOS Apple Silicon（MacBook Pro M5 24 GB · Metal 4 MPP）** 與 **Windows（AMD RX 6700 XT 12 GB RDNA2 `gfx1031` / RX 7000–9000 / NVIDIA CUDA）** 雙平台深度實測與多輪極限調校的 **Thinking Machines Inkling-2-Mini（26.4B-A3.4B MoE）** 本機部署方案，基於上游最新 **Strata 引擎 `0.1.73`（`v0.2.25`）與控制層 `0.1.75.2`（`v0.2.28`）**。

### 核心特色
- **一鍵安裝、自動升級與密碼學驗簽**：Windows `Install.cmd`／macOS `./install-mac.sh` 自動偵測硬體、選擇最佳量化包（`SQ-10` / `SQ-15` / `SQ-20 v2`），下載後驗證 **Ed25519 簽章＋全檔 SHA-256**，並支援單次掃描 32 MiB HTTP-Range 分塊自修復與版本自動就地升級。
- **無黑框現代化圖形控制台**：Windows `Inkling-2-Mini 控制台.lnk`／macOS `Inkling-2-Mini 控制台.app`（預設以輕量 Safari 開啟，避開 Chrome 佔用 4 GB 統一記憶體），內建量化包即時切換、效能遙測、即時串流測速、DNS Rebinding / CSRF / CSP 本機安全防護。
- **完整 7 級原生思考深度控制**：全面支援 `none / minimal / low / medium / high / xhigh / max`（對應模型原生 `0 / 0.1 / 0.2 / 0.7 / 0.9 / 0.99`）。於 Strata `0.1.72+`（現行 `0.1.73` / 控制層 `0.1.75.2`）透過原生 `STRATA_INKLING_EFFORT=none` 運作（並保留 `scripts/patch_inkling_thinking.py` v3 自動偵測相容舊版 `0.2.20`），未指定時預設 `none` 避免短 `max_tokens` Agent 耗盡額度，支援跨協定參數解析與 Magpie `/v1/models` 推理解碼能力宣告。
- **微秒級 Open Agent API 閘道（預設埠口 `11435`）**：單一埠口同時相容 **OpenAI / Ollama / LM Studio / Anthropic** 四大協定；內建常駐 `ThreadPoolExecutor`、HTTP/1.1 Keep-Alive 連線池、預序列化目錄快取、零重序列 `stream_options` 拼接、零配置 SSE 轉發、JIT 自動喚醒、閒置自動釋放記憶體與視覺輸入 SSRF 防護。
- **內建跨機 Tailscale 路由 Skill**：隨附 [`.agents/skills/local-llm-routing/`](.agents/skills/local-llm-routing/SKILL.md)，讓外部 Mac / Linux / WSL 裝置可經 Tailscale 在 Windows 12 GB GPU 上安全互斥切換 **Scenario 1（LM Studio Bonsai 2.5 27B）** 與 **Scenario 2（Strata Inkling-2-Mini Gateway）**。

---

## 一、一鍵安裝與升級（Windows + macOS Apple Silicon）

### macOS Apple Silicon（M1–M5 · Metal 4 MPP 原生加速）
```bash
git clone https://github.com/ckijficqstrvy/Strata-inkling.git
cd Strata-inkling
./install-mac.sh
```
- **自動升級與驗簽**：若已安裝舊版（如 `0.1.66` / `0.1.72`），重新執行 `./install-mac.sh --skip-model --no-launch` 即可自動下載並升級至最新 **Strata 引擎 `0.1.73`（`v0.2.25`）＋ 控制層 `0.1.75.2`（`v0.2.28`）**，通過 SHA-256 與 Ed25519 簽章驗證後才移除 Gatekeeper 隔離屬性。
- **依記憶體自動匹配量化包**：16 GB → `SQ-10`（10.47 GB）；24 GB → `SQ-15`（14.35 GB，日常亦可在 GUI 切換至最速 `SQ-10`）；32 GB+ → 無損 `SQ-20 v2`（19.37 GB，16 KiB 對齊版 `Inkling-2-Mini-SQv2-20.strata`）。
- **Apple Silicon `0.1.72+ / 0.1.73` 極速預設參數**：基礎版 M1–M5 預設採用 **`--kv fp16 --draft off --chunk 1024 --max-context 32768`**，搭配 `STRATA_METAL_SPIN=1`、`STRATA_INK_KEEP_MAPPED_PAGES=1`、`STRATA_INKLING_EFFORT=none`、`STRATA_METAL_KEEPALIVE_WINDOW_S=600` 與 `caffeinate` 防休眠；SQ-10 日常全場景達 **32.1–32.9 tok/s**、9.6K 長文 Prefill 達 **477.9 p/s**、多輪 Agent 前綴複用加速 **24.6×**。
- **進階參數**：`./install-mac.sh --pack SQ-10 --vision --lan --no-launch`。

### Windows（AMD RX 6000/7000/9000 HIP / NVIDIA CUDA）
```bat
git clone https://github.com/ckijficqstrvy/Strata-inkling.git
cd Strata-inkling
Install.cmd
```
- **自動偵測顯卡與升級**：自動匹配 `hip-rdna2`（RX 6000）、`hip-rdna3`（RX 7000）、`hip-rx9070`（RX 9000 / R9700）、`hip-strix`（Strix Halo）或 `cuda-cuda12`/`cuda-cuda13`（NVIDIA），安裝或就地升級至 **Strata 引擎 `0.1.73`（`v0.2.25`）＋ 控制層 `0.1.75.2`（`v0.2.28`）** 並執行 Ed25519 簽章＋檔案清單 SHA-256 驗證。
- **顯卡專屬預設**：RX 6700 XT 12 GB（RDNA2）預設 **`--kv fp8 --vram-experts-gb 8.5 --draft off --max-context 32768`**（`0.1.72+` HIP 僅支援 `fp8`/`fp16`，並於 `0.1.73` 原生啟用單槽位 **Elastic K/V Cache + VRAM Guard** 防止 32K/64K 溢寫崩潰）；RDNA3/R9700/NVIDIA 則依顯存自動啟用 FP8 KV 與自適應草稿（`--draft-adapt`）。
- **進階參數（PowerShell）**：
  - 加裝 Vision 看圖模組：`.\scripts\Setup-Inkling.ps1 -WithVision -LaunchGui`
  - 指定量化包：`.\scripts\Setup-Inkling.ps1 -ModelPack SQ-15 -LaunchGui`
  - 預先開放區網／Tailscale：`.\scripts\Setup-Inkling.ps1 -LanAccess -LaunchGui`

---

## 二、日常操作與 Open Agent API 閘道

### 啟動方式
- **圖形控制台（推薦）**：雙擊 Windows `Inkling-2-Mini 控制台.lnk` 或 macOS `Inkling-2-Mini 控制台.app`（或執行 `./start-mac.command`），管理介面預設監聽 `http://127.0.0.1:8088`。
- **無頭獨立閘道**：執行 `Start-Gateway.cmd`（Windows）或 `./start-gateway-mac.command`（macOS），平時可 0 顯存待機、收到外部 Agent 請求自動 JIT 喚醒載入。
- **端對端健康與測速檢查**：`control/python/bin/python3 scripts/Check-Inkling.py [backend_port] [gateway_port]`（直連 loopback，不受系統 `HTTP_PROXY` 干擾）。

### 多協定 API 端點（單埠預設 `11435`，避開 Ollama `11434` 與 LM Studio `1234`）

| 協定 / 用戶端 | Base URL | 支援端點 | 推薦 Model ID |
|---|---|---|---|
| **OpenAI / LM Studio**（Cline、Roo Code、Cursor、Continue、Cherry Studio、Open WebUI、Magpie、LangChain） | `http://127.0.0.1:11435/v1` | `/v1/models`, `/v1/chat/completions`, `/v1/completions`, `/v1/responses`, `/api/v0/models`, `/props` | `inkling-2-mini-sq-10` / `inkling-2-mini` |
| **Ollama 相容**（Open WebUI、Continue、`ChatOllama`） | `http://127.0.0.1:11435` | `/`, `/api/version`, `/api/tags`, `/api/ps`, `/api/show`, `/api/chat`, `/api/generate` | `inkling-2-mini:latest` |
| **Anthropic**（Claude Code、Anthropic SDK） | `http://127.0.0.1:11435` | `/v1/messages`, `/v1/messages/count_tokens` | `inkling-2-mini-sq-10` / `inkling-2-mini` |
| **Strata 原生網頁聊天室** | `http://127.0.0.1:8081` | 瀏覽器直接開聊（內建多段思考切換與歷史紀錄） | — |

### 思考深度與跨協定呼叫範例
Gateway 支援在 GUI「🌐 開放 Agent 接口」設定全域預設思考深度或強制覆蓋，也接受外部請求以 `reasoning_effort`、`thinking_level`、`enable_thinking`、Ollama `think`、Anthropic `thinking` / `output_config.effort` 或 HTTP Header `X-Thinking-Level` 即時指定：

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:11435/v1", api_key="local")

# 預設快速直答（reasoning_effort="none"）
fast = client.chat.completions.create(
    model="inkling-2-mini",
    messages=[{"role": "user", "content": "請用繁體中文一句話說明 KV Cache。"}],
    max_tokens=256,
)

# 按需開啟思考深度：none | minimal | low | medium | high | xhigh | max
deep = client.chat.completions.create(
    model="inkling-2-mini",
    messages=[{"role": "user", "content": "找出這段 async 程式的死鎖原因。"}],
    extra_body={"reasoning_effort": "medium"},
    max_tokens=2048,
)
```

```bash
# Claude Code（Anthropic API）
export ANTHROPIC_BASE_URL="http://127.0.0.1:11435"
export ANTHROPIC_API_KEY="local"
export ANTHROPIC_MODEL="inkling-2-mini"
```

### 安全加固機制
- **引擎與模型完整性**：啟動前以 `strata_control.engine_component` 驗證引擎 Ed25519 簽章與檔案雜湊；模型與 tokenizer 檔皆有固定 SHA-256 校驗；`gateway-config.json` 於類 Unix 系統自動鎖定權限 `0600`。
- **本機控制台防禦**：嚴格檢查 `Host`（防 DNS Rebinding）、`Origin` / `Sec-Fetch-Site` + `X-Inkling-GUI: 1` 自訂標頭（防 CSRF），並附加完整 `Content-Security-Policy`、`X-Frame-Options: DENY` 與 XSS 跳脫。
- **對外閘道防護**：支援直接綁定單一 Tailscale IP（`100.x.y.z`）；API Key 採固定時間比對 `hmac.compare_digest` 並具暴力嘗試限流；請求體上限 32 MiB、並發上限 32；對 OpenAI / Anthropic / Ollama 圖片欄位強制僅允許 inline base64 `data:image/...`（含 `\u` 跳脫防禦），封鎖本機檔案路徑洩漏與 SSRF。

---

## 三、歷次優化演進紀錄與對比總表（Round 1 → Round 6）

本專案歷經六輪系統性實測、瓶頸剖析與升級重構，每一輪的具體優化內容與量化收益如下：

### 歷次優化迭代總覽

| 輪次 / 階段 | 對應版本與提交 | 核心瓶頸診斷 | 具體優化措施 | 關鍵量化成效 |
|---|---|---|---|---|
| **Round 1**<br>Windows RDNA2 基礎榨乾 | `f4aab81` → `d0240eb`<br>*(2026-11-24 · Strata 0.1.66)* | RX 6700 XT 無 WMMA 矩陣核心；未調校 `fp16 KV + DSpark` 驗證樹開銷達單 token 的 3.3–4×，且 KV 擠佔顯存 | 1. 改採原生 INT8 `--kv k8v8` 避開 RDNA2 軟體 FP8 轉換<br>2. 日常預設 `--draft off`、低溫英文才切 DSpark<br>3. 建立一鍵安裝、32 MiB Range 修復與四協定 Open Agent Gateway | 全場景平均 Decode **`14.4 → 24.95 tok/s (+73%)`**；5.2K 長文 Prefill `~60 → 110.4 p/s`、Decode `~11.5 → 22.7 tok/s`；冷啟動 `11.0s → 8.6s` |
| **Round 2**<br>Apple M5 移植、Metal 調校與 Gateway 第一輪重構 | `7e8114c` → `b13ca0c` → `b455bad`<br>*(2026-11-24–25 · Strata 0.1.66)* | 1. 基礎版 M5 開啟 DSpark 在繁中／8K 接受率僅 4–10%，速度暴跌至 8.9 tok/s<br>2. Chrome GUI 吃掉 4 GB RAM 觸發 Swap<br>3. 原版 Gateway 每次請求皆跑 `psutil`/`ollama ps` 與新建 TCP，`/health` P95 高達 1.9 秒 | 1. M5 改 `--draft off --chunk 1024`、`STRATA_METAL_SPIN=1`、`KEEPALIVE=600s` + `caffeinate`<br>2. 新增 `SQ-10` 預設與 GUI 量化包切換器，macOS 預設改用 Safari<br>3. Gateway 改寫為 HTTP/1.1 Keep-Alive 連線池、`TCP_NODELAY`、2 秒健康快取、背景非同步衝突掃描與直通 SSE | M5 繁中 **`8.9 → 25.1–26.2 tok/s (+194%)`**、8K 解碼 **`10.1 → 25.2 tok/s (+150%)`**；切 `SQ-10` 再提速 `+14.4%`（`28.08 tok/s`）並省 `3.61 GiB`；Gateway `/health` P95 **`1,911.5 → 0.32 ms`（快 5,973×）**，TTFT 開銷 `+38 → +6 ms` |
| **Round 3**<br>原生 7 級思考解鎖與多引擎橫評 | `636ea58` → `eb658c4` → `9f9c5e1` → `bcbea54`<br>*(2026-11-25–12-02)* | 1. 上游 `0.2.20` 鎖死 Inkling 思考模式；初期預設 `high` 會讓短 `max_tokens` Agent 燒光額度回傳空內容<br>2. 需驗證 Strata vs Unsloth `llama.cpp` / LM Studio 誰最快 | 1. 迭代 `patch_inkling_thinking.py` 至 v3，Gateway 與 GUI 全面支援 7 級思考與跨協定正規化，預設 `none`<br>2. `/v1/models` 補齊 Magpie 相容 `reasoning` / `supported_reasoning_levels` 欄位<br>3. 完成 Windows 6 套引擎同場實測，確認 Strata `.strata` 綜合勝出並精簡專案 | 兼顧 API 預設極速直答與隨選深度推理；確立 Windows 端 `Strata 0.1.66 HIP + SQ-10`（繁中 39.7 / 寫碼 40.5 tok/s）大幅領先 Vulkan/ROCm GGUF |
| **Round 4**<br>全面安全加固與系統開銷降載 | `94415ac`<br>*(2026-12-02)* | 1. 本機控制台與開放閘道需防禦瀏覽器 CSRF、DNS Rebinding、視覺 SSRF 與金鑰暴力破解<br>2. `Verify-Download.py` 修復時重複讀檔兩次；GUI 背景輪詢與大日誌檔耗 CPU | 1. 加入 Ed25519 簽章驗證、GUI Host/Origin/CSP 守門、Gateway Vision SSRF 過濾與認證限流<br>2. 單次掃描全檔＋分區 SHA-256、`O(1)` 日誌尾讀、分頁隱藏自動暫停輪詢、多項記憶體快取<br>3. 12 GB 顯卡 64K 自動切 `k8v4`；新增 Tailscale 雙場景路由 Skill | 修復校驗 I/O 減半、64K 避免 WDDM 掉速（維持 VRAM 駐留）、無感安全防護與閒置零輪詢耗電 |
| **Round 5**<br>Strata `0.1.72` 雙平台升級與 Metal / HIP / Gateway 極限壓榨 | `3f42451` → `d745dad`<br>*(2026-12-03 · Strata v0.2.24 / 0.1.72)* | 1. `0.1.72` Metal 軟體 FP8 KV 掉速 **-29%**；預設停用非 SQv2-20 的 DSpark<br>2. **`0.1.72` AMD HIP 後端停用 `k8v8/k8v4`**（傳入即報錯退出），且 RX 6700 XT 預設自動顯存上限（`7.86–8.10 GiB`）會讓 15/16 層 S_K 專家掉出 VRAM；Git Bash 下 `tar.exe` 會誤吃 `G:\` 路徑<br>3. Gateway 每連線新建執行緒、60 KB 重序列、`[DONE]` 斷開 Keep-Alive、GUI 受 `HTTP_PROXY` 影響 | 1. 雙平台升級 `engine/` + `control/` 至 `0.1.72`（修正 SWA 1024 長文 logits、多輪前綴複用、原生 `STRATA_INKLING_EFFORT=none`）<br>2. **macOS**：預設原生硬體 **`--kv fp16`** + `STRATA_INK_KEEP_MAPPED_PAGES=1`，爆發模式自動注入 `STRATA_INK_DRAFTER=dspark --draft-adapt`<br>3. **Windows RDNA2**：預設改採 **`--kv fp8` + `--vram-experts-gb 8.5`**（實測恢復全部 `16/16` S_K 專家駐留 VRAM，Prefill `+48%`），`gui/app.py` 自動將舊版 `k8v8/k8v4` 正規化為 `fp8`，安裝腳本鎖定 `System32\tar.exe`<br>4. **Gateway & GUI**：常駐 `ThreadPoolExecutor`、單次寫入 HTTP/1.1＋Date 快取、零重序列 `stream_options`、零配置 SSE 掃描、修復 Keep-Alive 排空、GUI 直連 `_GUI_POOL` | **Apple M5 SQ-10 六項平均 `25.75 → 32.10–32.25 tok/s (+25.2%)`**（較 `0.1.72 fp8` 快 **+41%**），9.6K Prefill **`477.9 p/s (+48%)`**、Decode **`29.2–29.5 tok/s (+45%)`**；**Windows RX 6700 XT** `0.1.72` 解除 `k8v8` 啟動錯誤並以 `--vram-experts-gb 8.5` 恢復全部 16/16 層 S_K 專家（Prefill `72.6 → 107.2 p/s`）；Gateway `/v1/models` 新連線 **`-47%`**、Ollama TTFT **`-31%`**、`get_status()` **`>1,500×`** |
| **Round 6**<br>升級 Strata 引擎 `0.1.73` 與控制層 `0.1.75.2` | `92c63b9`+<br>*(2026-12-07 · v0.2.25 / v0.2.28)* | 1. 上游 Strata 自 `v0.2.25` 起為 `strata-inkling` 引入單槽位 **Elastic K/V Cache（2 MiB 按需映射）**、**VRAM Guard**（壓力下自動彈性釋放冷專家至鎖定 RAM）與磁碟會話快取<br>2. `v0.2.26–v0.2.28` 將 `strata-control` 獨立推進至 `0.1.75.2`（而 `strata-inkling` 維持 `0.1.73`），舊腳本綁定單一版本變數無法解耦升級 | 1. 雙平台安裝腳本（`Setup-Inkling.ps1`、`install-mac.sh`）解耦 `EngineVersion` (`0.1.73` / `v0.2.25`) 與 `ControlVersion` (`0.1.75.2` / `v0.2.28`)，補齊全平台 SHA-256 鎖定與解壓失敗回滾保護<br>2. 升級本機 `engine/` 至 `0.1.73`（ROCm `10.2.0`）、`control/` 至 `0.1.75.2`，`gui/app.py` 與 `gui/index.html` 動態同步雙版本顯示，`Check-Inkling.py` 支援自動帶入 Gateway API Key<br>3. 通過 Ed25519 + 16 檔 SHA-256、RX 6700 XT `--selfcheck` 及完整 GUI → Control → Engine → Gateway（含 `reasoning_effort=low`）端對端實測 | 實機驗證 `16/16` 層 `S_K` 專家載入、**Elastic K/V Cache** 與 **VRAM Guard** 生效（高顯存壓力下改以彈性卸載冷專家取代 OOM/WDDM 崩潰）；Gateway Keep-Alive `/health` 中位延遲 **`0.218 ms`**；保留全部既有極速調校參數與原生 7 級思考支援 |

---

### 跨輪次核心效能比較總表

#### A. Apple M5（24 GB 統一記憶體）推論速度演進對比
| 優化階段 / 代表組態 | 記憶體 (`TotalAlloc`) | 繁中 (`t=1.0`) | 寫碼 (`t=0.2`) | 數學 (`t=0.0`) | 長文 Prefill | 長文 Decode | 綜合平均 Decode | 爆發上限 |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| 原始未調校（`0.1.66` SQ-15 + DSpark, `chunk=512`） | 15.40 GiB | 8.9 | 35.6 | 26.3 | 411.3 p/s *(7.9K)* | 10.1 *(7.9K)* | 21.40 tok/s | 35.6 tok/s |
| Round 2a（`0.1.66` SQ-15 + `draft=off`, `chunk=1024`） | 15.55 GiB | 25.1 | 25.1 | 24.2 | 437.2 p/s *(7.9K)* | 22.5 *(7.9K)* | 24.40 tok/s | 39.9 tok/s *(DSpark)* |
| Round 2b（`0.1.66` SQ-10 + `draft=off`, `chunk=1024` 同場基準） | 11.93 GiB | 29.6 | 30.0 | 22.8 | 323.2 p/s *(9.6K)* | 20.3 *(9.6K)* | 25.75 tok/s | 33.4 tok/s *(DSpark)* |
| Round 5 陷阱對照（`0.1.72` SQ-10 + 軟體 `--kv fp8`） | 11.43 GiB | 22.4 | 22.8 | 23.2 | 324.9 p/s *(9.6K)* | 21.2 *(9.6K)* | 22.78 tok/s *(-29%)* | 25.4 tok/s |
| 🏆 **Round 5 預設（`0.1.72` SQ-10 + 原生 `--kv fp16`, `chunk=1024`）** | 12.09 GiB | **32.7** | **32.8** | **32.3** | **477.9 p/s** *(9.6K)* | **29.2** *(9.6K)* | **32.10 tok/s** | **485.9 p/s** *(2.7K Agent)* |
| 🏆 **Round 5 省記憶體（`0.1.72` SQ-10 + 原生 `--kv fp16`, `chunk=512`）** | **11.68 GiB** | **32.9** | **32.9** | **32.5** | 441.2 p/s *(9.6K)* | **29.5** *(9.6K)* | **32.25 tok/s** | **24.6×** 多輪前綴複用 |
| 🚀 **Round 5 爆發（`0.1.72` SQ-10 + `--kv fp16` + `DSpark + adapt`）** | 12.28 GiB | 18.6 | **35.3** | **33.3** | 462.5 p/s *(9.6K)* | 17.5 *(9.6K)* | 29.13 tok/s | **39.4 JSON / 42.5 Agent** |
| 🏆 **Round 5 高精度（`0.1.72` SQ-15 + 原生 `--kv fp16`, `chunk=1024`）** | 15.70 GiB | **27.3** | **26.8** | 23.7 | 424.0 p/s *(9.6K)* | 20.3 *(9.6K)* | **24.67 tok/s** | 96.68% Top-1 一致率 |

#### B. Open Agent Gateway 與 GUI 控制層延遲演進對比
| 指標項目 | 原版未優化（Round 1） | 第一輪優化（Round 2–4） | 第二輪極限優化（Round 5） | 累計改善幅度 |
|---|---:|---:|---:|---:|
| Gateway `/health` P95（實機端對端） | 1,911.51 ms | 0.32 ms | **0.093 ms** *(Keep-Alive 中位)* | **快 >5,900×** |
| Gateway `/health` Keep-Alive P50 | 0.55 ms | 0.084 ms | **0.073 ms** | **7.5× 快** |
| Gateway `/v1/models` Keep-Alive P50 | 1.07 ms | 0.111 ms | **0.073 ms** | **14.7× 快** |
| Gateway `/v1/models` 新連線 NewTCP P50 | — | 0.208 ms | **0.111 ms** | **-47%（執行緒池）** |
| Gateway `/api/tags` 新連線 NewTCP P50 | — | 0.173 ms | **0.115 ms** | **-34%** |
| OpenAI 60 KB 串流補 `stream_options` 額外開銷 | +38.0 ms *(TTFT)* | 2.890 ms *(200 tok 總計)* | **2.724 ms** *(與零改寫透傳持平)* | **消除 60 KB 重序列** |
| Ollama `/api/chat` 20 KB 串流 TTFT | — | 0.455 ms *(會觸發連線重置)* | **0.315 ms（零連線重置）** | **-31%＋修復連線池複用** |
| GUI `get_status()` 狀態輪詢 P95 | — | 1.593 ms | **0.001 ms** | **快 >1,500×** |

---

## 四、雙平台詳細實測數據總覽

### 1. 雙平台橫向對比（最新調校成果）

| 指標項目 | macOS · Apple M5 (24 GB 統一記憶體 · `0.1.72+ / 0.1.73`) | Windows · AMD RX 6700 XT (12 GB VRAM · `0.1.73`) | 跨平台亮點對比 |
|---|---|---|---|
| **運算後端** | **Metal 4 MPP 神經加速器 (`mpp=1`)** | HIP RDNA2 (`gfx1031`, 無 WMMA) | M5 硬體矩陣加速 Prefill |
| **最佳日常預設參數** | `SQ-10` · `--kv fp16 --draft off --chunk 1024`（32K） | `SQ-10` · `--kv fp8 --vram-experts-gb 8.5 --draft off`（32K/64K） | `0.1.73` 雙平台依後端自動套用最優 KV 與顯存策略，AMD 支援 Elastic K/V + VRAM Guard |
| **高精度可選量化包** | `SQ-15`（14.35 GB · 96.68% Top-1，繁中 27.3 tok/s） | `SQ-10`（10.47 GB · 100% VRAM 駐留） | 24 GB Mac 可於 GUI 自由切換 |
| **冷啟動載入時間** | **0.61–0.78 s**（mmap 零拷貝 + `KEEP_MAPPED`） | 8.6 s（PCIe 拷貝進 VRAM） | **M5 冷啟動快 11×+** |
| **繁體中文日常 (`t=1.0`)** | **32.7–32.9 tok/s** *(SQ-10)* / 27.3 *(SQ-15)* | 25.4–39.7 tok/s *(依測試口徑)* | 雙平台皆具流暢打字機體感 |
| **長文 Prefill 讀取速度** | **477.9 p/s** *(9.6K)* · **485.9 p/s** *(2.7K Agent)* | 110.4 p/s *(5.2K)* · 66.1 p/s *(13.5K)* | **M5 長文閱讀快 4.3×～7×** |
| **長文 Decode 出字速度** | **29.2–29.5 tok/s** *(9.6K)* | 22.7 tok/s *(5.2K)* · 25.2 tok/s *(13.5K)* | M5 長上下文維持接近滿速 |
| **低溫草稿爆發上限** | **39.4 tok/s** *(JSON)* · **42.5 tok/s** *(Agent)* | 31.6–45.9 tok/s *(數學 `t=0.0`)* | 低溫高確定性輸出爆發優異 |
| **多輪 Agent 前綴複用** | **21.7×～24.6×**（6.21s → **0.25s** TTFT） | 原生 `0.1.72` 同步支援 | 多輪工具呼叫近乎零重複 Prefill |

### 2. Apple M5：`SQ-10` vs `SQ-15` 實戰準確度測驗（`temperature = 0.0` · 10 項自動化評測）

| 測驗面向 | `SQ-10` (10.47 GB) | `SQ-15` (14.35 GB) | 實測差異說明 |
|---|---:|---:|---|
| **官方無損基準 Top-1 一致率** | `92.35%` | **`96.68%`** | `SQ-15` 權重保留度更高 |
| **數學推理（應用題／機率／代數 × 3）** | **3 / 3 通過** | **3 / 3 通過** | 推導與最終精確答案全對 |
| **Python 演算法實作＋單元測試（× 4）** | **4 / 4 通過** | **4 / 4 通過** | 斷言全對；惟 `LRUCache` 題 `SQ-15` 採 `OrderedDict`（真 O(1)），`SQ-10` 偶用 `list`（O(n)） |
| **繁中 JSON 擷取 & 4K 大海撈針（× 2）** | **2 / 2 通過** | **2 / 2 通過** | 兩者輸出一字不差精準命中 |
| **繁中嚴格條列零簡體（× 1）** | **1 / 1 通過** | **1 / 1 通過** | 皆符合條列與零簡體要求，`SQ-15` 技術用語更精準 |
| **結論建議** | **10 / 10（極速主力預設）** | **10 / 10（高難度寫碼切換）** | 日常速度與多工選 `SQ-10`（32+ tok/s），高複雜演算法切 `SQ-15` |

### 3. Windows RX 6700 XT (12 GB)：參數調校與多引擎同場實測

#### RX 6700 XT 內部參數調校（`SQ-10` · 32K / 64K · 100% VRAM）
| 組態設定 | 溫度 | 載入 | 寫程式 | 數學推導 | 繁體中文 | 5.2K Prefill | 5.2K Decode | 平均 Decode |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 🏆 **`--kv k8v8 --draft off`（預設極速全能 · 32K）** | 1.0 | **8.6s** | **24.8** | **26.9** | **25.4** | **110.4 p/s** | **22.7** | **24.95 tok/s** |
| 🚀 **`--kv k8v4 --draft off`（64K Agent 專用）** | 1.0 | ~9–19s | — | — | **34.5** *(256 tok · 經 Gateway)* | **95.0 p/s** | — | **34.5 tok/s** *(含桌面 3.1 GB 佔用)* |
| `--kv k8v4 --draft off`（32K） | 1.0 | 8.5s | 24.4 | 25.5 | 23.9 | 110.0 p/s | 22.5 | 24.07 tok/s |
| `--kv fp8 --draft off` | 1.0 | 8.5s | 24.3 | 25.2 | 23.6 | 96.9 p/s | 22.5 | 23.90 tok/s |
| `--kv k8v8 --draft dspark`（低溫爆發） | 0.0 | 10.0s | 23.9 | **31.6** | 22.9 | — | — | 25.2 tok/s |
| `--kv fp16 --draft dspark`（未調校） | 0.0 | 11.0s | 14.6 | 18.0 | 13.6 | ~60 p/s | ~11.5 | 14.4 tok/s |

#### Windows 12 GB 多引擎同場實測（`-np 1` · 32K · Q8 / `k8v8` KV）
| 引擎與模型組合 | 繁中 (`t=1.0`) | 寫碼 (`t=0.2`) | 數學 (`t=0.0`) | 13.5K Decode | 13.5K Prefill | 離線 (`pp512`/`tg128`) | 結論 |
|---|---:|---:|---:|---:|---:|---:|---|
| 🏆 **Strata HIP + `SQ-10.strata` (`draft=off`)** | **39.7** | **40.5** | 42.9 | **25.2** | 66.1 p/s (`203.8s`) | `114.8` / `26.6` | **Windows 綜合首選** |
| Strata HIP + `SQ-10.strata` + DSpark | 26.5 | 34.2 | **45.9** | 23.0 | 85.2 p/s (`158.2s`) | — | 僅 `t=0` 數學小贏 |
| Strata HIP + raw `UD-Q2_K_XL.gguf` | 6.6 | 6.5 | 5.9 | 6.1 | 73.0 p/s (`184.6s`) | `78.3` / `5.9` | 未打包 `.strata` 掉速 ~6× |
| Unsloth `b12651-mix` Vulkan + `UD-Q2_K_XL` | 30.2 | 27.1 | 30.5 | 25.0 | 103.3 p/s (`130.5s`) | `395.3` / **`29.7`** | 穩定備援；開 DSpark 掉至 `7.8–12.4` |
| LM Studio `2.82.0` Vulkan + `UD-Q2_K_XL` | 29.3 | 26.4 | 29.8 | 23.5 | 124.6 p/s (`108.2s`) | — | 與 Unsloth Vulkan 相近 |
| Unsloth `b12651-mix` ROCm `gfx103X` + `UD-Q2_K_XL` | 17.8 | 26.6 | 30.1 | 8.1 | **286.0 p/s (`47.4s`)** | **`637.3`** / `21.6` | Prefill 最快但長文 Decode 慢 |
| 社群 AMD Vulkan Fused 分支 | 無法載入 | 無法載入 | 無法載入 | 無法載入 | — | — | 不支援新版 `inkling2_loop` schema |

---

## 五、專案架構與進階使用建議

### 專案目錄結構
- `install-mac.sh` / `Install.cmd` + `scripts/Setup-Inkling.ps1`：跨平台一鍵安裝與自動升級至 Strata 引擎 `0.1.73`（`v0.2.25`）與控制層 `0.1.75.2`（`v0.2.28`）。
- `gui/app.py` + `gui/index.html`：本機圖形控制台伺服器（`:8088`）、模型生命週期管理、衝突與記憶體壓力偵測、硬體最佳參數生成。
- `gateway/gateway.py`：低延遲四協定開放 Agent API 閘道（預設 `:11435`，範本見 `gateway-config.example.json`）。
- `scripts/Verify-Download.py`：單次掃描全檔＋分區 SHA-256 校驗與 32 MiB Range 並發自修復工具。
- `scripts/patch_inkling_thinking.py`：自動偵測 `0.1.72+` 原生思考支援（`native_upstream`），並在舊版 `0.2.20` 上提供 v3 補丁相容。
- `scripts/Check-Inkling.py`：直連 loopback 端對端健康、速度、思考模式與 OpenAI/Ollama/Anthropic 協定檢驗腳本。
- `.agents/skills/local-llm-routing/`：跨機 Tailscale 連線至 Windows GPU 工作站（Bonsai 2.5 vs Inkling-2-Mini 雙場景安全互斥切換）的 Agent Skill 與客戶端設定範本。

### Apple Silicon 24 GB 進階榨乾建議
1. **保持原生 `--kv fp16`**：在 Strata `0.1.72+ / 0.1.73` 上，`fp16` 比 `fp8` 快 **+41%** 且完全無損；僅在 16 GB 機型或多開大型 App 記憶體極度吃緊時，才手動切回 `fp8` 換取 672 MiB 空間（或改 `--chunk 512` 省 410 MiB 同時再微增 Decode 速度至 32.25 tok/s）。
2. **減少統一記憶體 Swap**：執行 `SQ-15`（`TotalAlloc 15.70 GiB`）前建議先關閉 Google Chrome、Docker Desktop 等高耗 RAM 軟體；日常邊開瀏覽器多工則強烈推薦預設 `SQ-10`（僅佔 `12.09 GiB` 且快 30%）。
3. **64K 超長上下文**：24 GB Mac 預設 Metal 工作集上限為 `17.76 GiB`；如需於 `SQ-15` 跑 64K，可暫時調整 `sudo sysctl iogpu.wired_limit_mb=19456`（重開機自動還原）。

### Windows 12 GB 顯卡：64K 長上下文 Agent 調校、Embedding CPU 隔離與遠端掉速排障

#### 1. 64K 上下文顯存計算與為何保留 `SQ-10`
Inkling-2-Mini 共 48 個虛擬訪問層（24 層雙迴圈），其中**僅 8 層為 Global Attention，其餘 40 層皆為固定 1024 窗長的 SWA**（不隨上下文線性膨脹），因此在 12 GB VRAM 上開 `64K` 的額外成本極低：

| 組態（`SQ-10` 權重 `9.75 GiB`） | KV + SWA Cache | 模型＋KV 合計 | 實測備註 |
|---|---:|---:|---|
| 🏆 **`0.1.73` HIP：`32K` + `--kv fp8 --vram-experts-gb 8.5`** | **`0.58 GiB`** *(Elastic 2 MiB 按需)* | **`~10.33 GiB`** | **Strata `0.1.73` 預設推薦**：HIP 僅支援 `fp8`/`fp16`，`--vram-experts-gb 8.5` 確保全部 `16/16` S_K 專家駐留 VRAM，並由 **Elastic K/V + VRAM Guard** 在顯存吃緊時自動釋放最冷專家防 OOM |
| 🚀 **`0.1.73` HIP：`64K` + `--kv fp8 --vram-experts-gb 8.5`** | `1.08 GiB` *(Elastic 2 MiB 按需)* | `~10.83 GiB` | 需桌面空餘 VRAM ≥ 11 GB 才能全駐留滿速；顯存不足時 `0.1.73` VRAM Guard 會彈性卸載冷專家保活 |
| 舊版 `0.1.66` 參考：`64K` + `k8v4`（`0.1.72+` HIP 已停用） | `0.83 GiB` | `~10.58 GiB` | `0.1.66` 開桌面可達 `34.5 tok/s`；升級 `0.1.72+` 後 `gui/app.py` 會自動轉為 `fp8` 避免啟動報錯 |

- 實測經由 Open Agent Gateway（`:11435`）＋ Tailscale 的額外開銷僅 **`~9–39 ms`**；若遠端掉到 `<20 tok/s`，元凶幾乎都是背景程式把顯存擠入 Windows Shared RAM（走 PCIe）。重度 64K–128K Prefill 工作流建議導向具備 Metal 4 MPP 的 **MacBook Pro M5 24 GB**（Prefill 快 4× 以上且 64K 零溢出）。

#### 2. 將背景 Embedding 模型永久鎖在 CPU（0 MB VRAM，免改外部 Agent）
- **Ollama（`qwen3-embedding:0.6b`）**：建立 CPU-only 覆寫模型（釋放 ~4.1–4.6 GB VRAM，熱執行 ~`735 ms`）：
  ```powershell
  ollama cp qwen3-embedding:0.6b qwen3-embedding:0.6b-gpu
  @"
  FROM qwen3-embedding:0.6b-gpu
  PARAMETER num_gpu 0
  PARAMETER num_ctx 8192
  "@ | Set-Content -Encoding utf8 Modelfile.qwen3-embed
  ollama create qwen3-embedding:0.6b -f Modelfile.qwen3-embed
  ollama stop qwen3-embedding:0.6b
  ```
- **LM Studio（`text-embedding-qwen3-embedding-0.6b`）**：於 `%USERPROFILE%\.lmstudio\.internal\user-concrete-model-default-config\Qwen\Qwen3-Embedding-0.6B-GGUF\Qwen3-Embedding-0.6B-Q8_0.gguf.json` 設定 `contextLength: 8192` 與 `offloadRatio: "off"` 後重新載入（Dedicated VRAM 由 `2,104 MB` 降至 `421 MB`，熱執行僅 `211 ms`）。

#### 3. Windows VRAM 溢出快速檢診與重啟要領
```powershell
Get-Counter '\GPU Process Memory(*)\Dedicated Usage','\GPU Process Memory(*)\Shared Usage' |
  ForEach-Object { $_.CounterSamples } |
  Where-Object { $_.CookedValue -gt 50MB } |
  Select-Object @{N='Proc';E={ if ($_.InstanceName -match 'pid_(\d+)_') { $p=[int]$Matches[1]; "$p " + ((Get-Process -Id $p -EA 0).ProcessName) } else { $_.InstanceName } }},
                @{N='Type';E={ if ($_.Path -like '*Dedicated*') {'Dedicated'} else {'Shared'} }},
                @{N='MB';E={[math]::Round($_.CookedValue/1MB,1)}} |
  Sort-Object MB -Descending | Format-Table -AutoSize
```
- **清出顯存後務必重啟 Strata**：已在運行中的 `strata-inkling` 不會自動把先前溢入 Shared 的緩衝搬回 VRAM，重啟後即可立刻恢復滿速。
- **留意 Windows `dwm.exe` 顯存洩漏**：長時間開機或多螢幕硬體加速瀏覽器可能導致 `dwm.exe` 單獨佔用 `3–4 GB` Dedicated VRAM，使 `strata-inkling` 被迫溢入 Shared RAM 掉速至 `~6 tok/s`。按 **`Win + Ctrl + Shift + B`**（重置 GPU 顯示驅動，不中斷工作視窗）或重開機即可釋放 `dwm.exe` 顯存，接著重啟 Strata 立即滿血。
