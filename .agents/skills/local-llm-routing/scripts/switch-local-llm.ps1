param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('bonsai', 'inkling', 'status', 'stop')]
    [string]$Target,

    [ValidateSet('64k-q4', '32k-q8')]
    [string]$Profile = '64k-q4',

    [ValidateSet('fast', 'dspark')]
    [string]$InklingMode = 'fast',

    [int]$GatewayPort = 11435,
    [int]$InklingPort = 8081,
    [switch]$StopOllama,
    [switch]$Json
)

$ErrorActionPreference = 'Stop'

function Resolve-InklingRoot {
    if ($env:STRATA_INKLING_ROOT -and (Test-Path (Join-Path $env:STRATA_INKLING_ROOT 'gateway\gateway.py'))) {
        return $env:STRATA_INKLING_ROOT
    }
    # Walk up from script directory (works both in-repo and via junction)
    $cur = $PSScriptRoot
    for ($i = 0; $i -lt 6; $i++) {
        if ($cur -and (Test-Path (Join-Path $cur 'gateway\gateway.py'))) {
            return $cur
        }
        $cur = Split-Path $cur -Parent
    }
    if (Test-Path 'G:\AI\Strata-inkling\gateway\gateway.py') {
        return 'G:\AI\Strata-inkling'
    }
    return $null
}

$InklingRoot = Resolve-InklingRoot
$LmsExe = Join-Path $env:USERPROFILE '.lmstudio\bin\lms.exe'
$NodeScript = Join-Path $PSScriptRoot 'load-bonsai.mjs'

function Get-VramUsage {
    $result = @()
    try {
        $samples = (Get-Counter '\GPU Process Memory(*)\Dedicated Usage','\GPU Process Memory(*)\Shared Usage' -ErrorAction SilentlyContinue).CounterSamples |
            Where-Object { $_.CookedValue -gt 50MB }
        $byPid = @{}
        foreach ($s in $samples) {
            $m = [regex]::Match($s.InstanceName, 'pid_(\d+)_')
            if (-not $m.Success) { continue }
            $procId = [int]$m.Groups[1].Value
            if (-not $byPid.ContainsKey($procId)) {
                $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
                $byPid[$procId] = [ordered]@{
                    pid = $procId
                    name = if ($p) { $p.ProcessName } else { 'unknown' }
                    dedicatedGB = 0.0
                    sharedGB = 0.0
                }
            }
            if ($s.Path -like '*dedicated*') {
                $byPid[$procId].dedicatedGB = [math]::Round($s.CookedValue / 1GB, 2)
            } else {
                $byPid[$procId].sharedGB = [math]::Round($s.CookedValue / 1GB, 2)
            }
        }
        foreach ($v in $byPid.Values) {
            if ($v.name -match 'llama-server|strata-inkling|chrome') {
                $result += $v
            }
        }
    } catch {}
    return $result
}

function Get-OllamaLoaded {
    $models = @()
    $ollamaProc = Get-Process -Name 'ollama' -ErrorAction SilentlyContinue
    if (-not $ollamaProc) { return $models }
    try {
        $resp = Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/ps' -TimeoutSec 2
        if ($resp.models) {
            foreach ($m in $resp.models) {
                $models += [ordered]@{
                    name = $m.name
                    sizeVramGB = [math]::Round(($m.size_vram / 1GB), 2)
                }
            }
        }
    } catch {}
    return $models
}

function Stop-OllamaModels {
    $loaded = Get-OllamaLoaded
    foreach ($m in $loaded) {
        try { & ollama stop $m.name 2>$null | Out-Null } catch {}
    }
}

function Stop-StrataEngine {
    if (-not $InklingRoot) { return }
    $stopScript = Join-Path $InklingRoot 'scripts\Stop-Inkling.ps1'
    if (Test-Path $stopScript) {
        & $stopScript | Out-Null
    }
}

function Unload-LmStudio {
    $sdkDir = Join-Path $PSScriptRoot 'node_modules\@lmstudio\sdk'
    if (Test-Path $sdkDir) {
        try { & node $NodeScript --unload-only 2>$null | Out-Null; return } catch {}
    }
    if (Test-Path $LmsExe) {
        try { & $LmsExe unload --all 2>$null | Out-Null } catch {}
    }
}

function Get-StatusReport {
    # 1. LM Studio / Bonsai
    $lmUp = $false
    $bonsaiLoaded = $false
    $bonsaiCtx = $null
    $bonsaiParallel = $null
    $bonsaiKv = $null
    $bonsaiWarning = @()

    try {
        $models = Invoke-RestMethod -Uri 'http://127.0.0.1:1234/api/v1/models' -TimeoutSec 2
        $lmUp = $true
        $b = $models.models | Where-Object { $_.key -eq 'ternary-bonsai-2.5-27b' } | Select-Object -First 1
        if ($b -and $b.loaded_instances.Count -gt 0) {
            $bonsaiLoaded = $true
            $cfg = $b.loaded_instances[0].config
            $bonsaiCtx = $cfg.context_length
            $bonsaiParallel = $cfg.parallel
        }
    } catch {}

    $lmProc = Get-CimInstance Win32_Process -Filter "Name = 'llama-server.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like '*Ternary-Bonsai-2.5*' } | Select-Object -First 1
    if ($lmProc) {
        $cmd = $lmProc.CommandLine
        $mk = [regex]::Match($cmd, '--cache-type-k\s+(\S+)')
        $mv = [regex]::Match($cmd, '--cache-type-v\s+(\S+)')
        if ($mk.Success -and $mv.Success) { $bonsaiKv = "$($mk.Groups[1].Value)/$($mv.Groups[1].Value)" }
        if ($bonsaiCtx -gt 65536) { $bonsaiWarning += "context=$bonsaiCtx (>65536 causes VRAM spill on 12GB GPU)" }
        if ($bonsaiParallel -gt 1) { $bonsaiWarning += "parallel=$bonsaiParallel (should be 1)" }
        if ($bonsaiKv -eq 'f16/f16') { $bonsaiWarning += "kv=f16/f16 (reverted from q4_0/q8_0; reload via switch-local-llm.ps1)" }
    }

    # 2. Strata Inkling Gateway & Engine
    $gwUp = $false
    $engineUp = $false
    try {
        $gh = Invoke-RestMethod -Uri "http://127.0.0.1:$GatewayPort/health" -TimeoutSec 2
        $gwUp = $true
        if ($gh.engine_running -or $gh.backend_ready -or $gh.status -eq 'ok') {
            try {
                $eh = Invoke-RestMethod -Uri "http://127.0.0.1:$InklingPort/health" -TimeoutSec 2
                if ($eh.status -eq 'ok') { $engineUp = $true }
            } catch {}
        }
    } catch {
        try {
            $eh = Invoke-RestMethod -Uri "http://127.0.0.1:$InklingPort/health" -TimeoutSec 2
            if ($eh.status -eq 'ok') { $engineUp = $true }
        } catch {}
    }

    $ollamaModels = @(Get-OllamaLoaded)
    $vram = @(Get-VramUsage)

    $activeScenario = if ($bonsaiLoaded -and $engineUp) {
        'CONFLICT_BOTH_LOADED'
    } elseif ($bonsaiLoaded) {
        'scenario-1-bonsai'
    } elseif ($engineUp) {
        'scenario-2-inkling'
    } else {
        'idle'
    }

    return [ordered]@{
        activeScenario = $activeScenario
        scenario1_bonsai = [ordered]@{
            serverUp = $lmUp
            loaded = $bonsaiLoaded
            model = 'ternary-bonsai-2.5-27b'
            contextLength = $bonsaiCtx
            parallel = $bonsaiParallel
            kvCache = $bonsaiKv
            warnings = @($bonsaiWarning)
            endpoints = [ordered]@{
                nativeChat = 'http://127.0.0.1:1234/api/v1/chat'
                openaiBase = 'http://127.0.0.1:1234/v1'
            }
        }
        scenario2_inkling = [ordered]@{
            gatewayUp = $gwUp
            engineReady = $engineUp
            model = 'inkling-2-mini'
            root = $InklingRoot
            endpoints = [ordered]@{
                openaiBase = "http://127.0.0.1:$GatewayPort/v1"
                anthropicBase = "http://127.0.0.1:$GatewayPort"
                ollamaBase = "http://127.0.0.1:$GatewayPort"
            }
        }
        ollamaGpuModels = @($ollamaModels)
        gpuMemory = @($vram)
    }
}

if ($StopOllama) {
    Stop-OllamaModels
}

switch ($Target) {
    'status' {
        $rep = Get-StatusReport
        if ($Json) {
            $rep | ConvertTo-Json -Depth 6
        } else {
            Write-Host "Active Scenario : $($rep.activeScenario)" -ForegroundColor Cyan
            Write-Host "Scenario 1 (Bonsai 2.5): serverUp=$($rep.scenario1_bonsai.serverUp) loaded=$($rep.scenario1_bonsai.loaded) ctx=$($rep.scenario1_bonsai.contextLength) parallel=$($rep.scenario1_bonsai.parallel) kv=$($rep.scenario1_bonsai.kvCache)"
            if ($rep.scenario1_bonsai.warnings.Count -gt 0) {
                Write-Warning ("Bonsai config drift: " + ($rep.scenario1_bonsai.warnings -join '; '))
            }
            Write-Host "Scenario 2 (Inkling)   : gatewayUp=$($rep.scenario2_inkling.gatewayUp) engineReady=$($rep.scenario2_inkling.engineReady) url=http://127.0.0.1:$GatewayPort"
            if ($rep.ollamaGpuModels.Count -gt 0) {
                Write-Warning ("Ollama holding VRAM: " + (($rep.ollamaGpuModels | ForEach-Object { "$($_.name) ($($_.sizeVramGB)GB)" }) -join ', '))
            }
            foreach ($g in $rep.gpuMemory) {
                Write-Host ("  GPU {0,-16} PID={1,-6} Dedicated={2,5:N2} GB  Shared={3,5:N2} GB" -f $g.name, $g.pid, $g.dedicatedGB, $g.sharedGB)
            }
        }
    }

    'stop' {
        Stop-StrataEngine
        Unload-LmStudio
        Write-Host "Released VRAM from both Strata Inkling and LM Studio."
    }

    'bonsai' {
        Write-Host "[1/3] Stopping Strata Inkling engine to free VRAM..."
        Stop-StrataEngine

        # Ensure LM Studio local API server is listening on 1234
        $lmReady = $false
        try { Invoke-RestMethod -Uri 'http://127.0.0.1:1234/api/v0/models' -TimeoutSec 2 | Out-Null; $lmReady = $true } catch {}
        if (-not $lmReady -and (Test-Path $LmsExe)) {
            Write-Host "[1.5/3] Starting LM Studio server..."
            & $LmsExe server start | Out-Null
            Start-Sleep -Seconds 2
        }

        # Ensure @lmstudio/sdk is installed next to load-bonsai.mjs
        $sdkDir = Join-Path $PSScriptRoot 'node_modules\@lmstudio\sdk'
        if (-not (Test-Path $sdkDir)) {
            Write-Host "[2/3] Installing @lmstudio/sdk in $PSScriptRoot..."
            Push-Location $PSScriptRoot
            try { & npm.cmd install --no-audit --no-fund | Out-Null } finally { Pop-Location }
        }

        Write-Host "[3/3] Loading ternary-bonsai-2.5-27b (profile=$Profile)..."
        & node $NodeScript --profile $Profile
        if ($LASTEXITCODE -ne 0) { throw "load-bonsai.mjs failed with exit code $LASTEXITCODE" }

        $rep = Get-StatusReport
        if ($Json) { $rep | ConvertTo-Json -Depth 6 }
    }

    'inkling' {
        if (-not $InklingRoot) {
            throw "Strata-inkling directory not found. Set env var STRATA_INKLING_ROOT."
        }
        Write-Host "[1/3] Unloading LM Studio models to free VRAM..."
        Unload-LmStudio

        # Ensure Strata engine (:8081) is running
        Write-Host "[2/3] Starting Strata Inkling-2-Mini (mode=$InklingMode)..."
        $startScript = Join-Path $InklingRoot 'scripts\Start-Inkling.ps1'
        & $startScript -Mode $InklingMode -Port $InklingPort

        # Ensure Open Agent Gateway (:11435) is listening
        $gwUp = $false
        try { Invoke-RestMethod -Uri "http://127.0.0.1:$GatewayPort/health" -TimeoutSec 2 | Out-Null; $gwUp = $true } catch {}
        if (-not $gwUp) {
            Write-Host "[3/3] Starting Strata Open Agent Gateway on port $GatewayPort..."
            $py = Join-Path $InklingRoot 'control\python\python.exe'
            $gw = Join-Path $InklingRoot 'gateway\gateway.py'
            Start-Process -FilePath $py -ArgumentList @('-u', $gw) -WorkingDirectory $InklingRoot -WindowStyle Hidden
            $deadline = (Get-Date).AddSeconds(15)
            while ((Get-Date) -lt $deadline) {
                try { Invoke-RestMethod -Uri "http://127.0.0.1:$GatewayPort/health" -TimeoutSec 1 | Out-Null; $gwUp = $true; break } catch {}
                Start-Sleep -Milliseconds 300
            }
            if (-not $gwUp) { Write-Warning "Gateway did not respond on :$GatewayPort within 15s (engine is still directly reachable on :$InklingPort)." }
        } else {
            Write-Host "[3/3] Strata Open Agent Gateway already listening on :$GatewayPort."
        }

        $rep = Get-StatusReport
        if ($Json) {
            $rep | ConvertTo-Json -Depth 6
        } else {
            Write-Host "READY: Inkling-2-Mini active on http://127.0.0.1:$GatewayPort (OpenAI / Anthropic / Ollama)." -ForegroundColor Green
        }
    }
}
