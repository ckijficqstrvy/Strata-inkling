param(
    [ValidateSet('auto', 'hip-rdna2', 'hip-rdna3', 'hip-rx9070', 'hip-strix', 'cuda-cuda12', 'cuda-cuda13')]
    [string]$EngineFlavor = 'auto',
    [ValidateSet('auto', 'SQ-10', 'SQ-15', 'SQ-20')]
    [string]$ModelPack = 'auto',
    [string]$StrataRelease = 'v0.2.25',
    [string]$EngineVersion = '0.1.73',
    [string]$ControlRelease = 'v0.2.28',
    [string]$ControlVersion = '0.1.75.2',
    [int]$BackendPort = 8081,
    [int]$GatewayPort = 11435,
    [switch]$WithVision,
    [switch]$LanAccess,
    [switch]$SkipModelDownload,
    [switch]$LaunchGui
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  Strata Inkling-2-Mini One-Click Installer & Tuner" -ForegroundColor Cyan
Write-Host "  Workspace: $root" -ForegroundColor DarkCyan
Write-Host "============================================================" -ForegroundColor Cyan

# 1. Auto-detect GPU & pick optimal Strata engine package + model pack
$gpuName = ""
try {
    $gpus = Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue | Where-Object { $_.Name -notmatch 'Microsoft Basic|Virtual|Parsec|Indirect' }
    $preferred = $gpus | Where-Object { $_.Name -match 'Radeon RX|Radeon AI|NVIDIA|RTX|GTX' } | Select-Object -First 1
    if (-not $preferred) { $preferred = $gpus | Select-Object -First 1 }
    if ($preferred) { $gpuName = [string]$preferred.Name }
} catch {}

if ($EngineFlavor -eq 'auto') {
    if ($gpuName -match 'RX 6[0-9]{3}|6700|6800|6900|6950|6600') {
        $EngineFlavor = 'hip-rdna2'
    } elseif ($gpuName -match 'RX 7[0-9]{3}|7900|7800|7700|7600') {
        $EngineFlavor = 'hip-rdna3'
    } elseif ($gpuName -match 'RX 90[0-9]{2}|R9700') {
        $EngineFlavor = 'hip-rx9070'
    } elseif ($gpuName -match '8060S|Strix Halo|AI Max') {
        $EngineFlavor = 'hip-strix'
    } elseif ($gpuName -match 'NVIDIA|RTX|GTX|Tesla') {
        $EngineFlavor = 'cuda-cuda12'
    } else {
        $EngineFlavor = 'hip-rdna2'
    }
}

if ($ModelPack -eq 'auto') {
    if ($gpuName -match '5090|4090|3090|7900 XTX|R9700|PRO 6000|PRO 5000') {
        $ModelPack = 'SQ-20'
    } elseif ($gpuName -match '5080|5070 Ti|4080|4070 Ti SUPER|7900 XT|7800 XT|9070|6800|6900|6950') {
        $ModelPack = 'SQ-15'
    } else {
        $ModelPack = 'SQ-10'
    }
}

$packMeta = @{
    'SQ-10' = @{ file = 'Inkling-2-Mini-SQ-10.strata'; bytes = 10471526400; sha = 'ac4d452ad03e4930abd9d46f9c5eec22b2f75a1da45a1e49bd24ccd58b065934'; needGb = 13 }
    'SQ-15' = @{ file = 'Inkling-2-Mini-SQ-15.strata'; bytes = 14348316672; sha = '2ea32eed533afba257e2cbee7b073dc2c3da80fe55d1d2d794779b5498e30737'; needGb = 17 }
    'SQ-20' = @{ file = 'Inkling-2-Mini-SQv2-20.strata'; bytes = 19374768128; sha = '429671f8eb5b50e593856e6eb82ebb7da9d1f07e99b553438b196f72cc86a6d6'; needGb = 22 }
}[$ModelPack]

$isRdna2 = ($EngineFlavor -eq 'hip-rdna2')
$backendName = if ($EngineFlavor.StartsWith('cuda')) { 'cuda' } else { 'hip' }
# Strata 0.1.72+ HIP backend supports fp8 / fp16 only (k8v8/k8v4 rejected on HIP); fp8 halves KV VRAM on 12 GB cards.
$defaultKv = 'fp8'
$defaultDraft = if ($isRdna2) { 'off' } else { 'dspark' }

Write-Host "  Detected GPU   : $(if ($gpuName) { $gpuName } else { 'Unknown (using default)' })"
Write-Host "  Engine Package : strata-inkling-$EngineVersion-windows-x86_64-$EngineFlavor"
Write-Host "  Model Pack     : $ModelPack ($($packMeta.file), $([math]::Round($packMeta.bytes / 1e9, 2)) GB)"
Write-Host "  Optimal Tuning : --kv $defaultKv --draft $defaultDraft --max-context 32768$(if ($isRdna2) { ' --vram-experts-gb 8.5' } else { '' })"
Write-Host ""

# 2. Check free disk space & tools
$driveRoot = [System.IO.Path]::GetPathRoot($root)
$driveInfo = New-Object System.IO.DriveInfo($driveRoot)
$freeGb = [math]::Round($driveInfo.AvailableFreeSpace / 1GB, 1)
if (-not $SkipModelDownload -and !(Test-Path (Join-Path $root "models\Inkling-2-Mini-Strata\$($packMeta.file)")) -and $freeGb -lt $packMeta.needGb) {
    throw "Not enough free disk space on $driveRoot ($freeGb GB free; need at least $($packMeta.needGb) GB)."
}
# Pin Windows System32 bsdtar so Git Bash's GNU /usr/bin/tar never intercepts Windows drive paths (e.g. G:\...).
$sysTar = Join-Path $env:SystemRoot 'System32\tar.exe'
$tarExe = if (Test-Path $sysTar) { $sysTar } else { 'tar.exe' }
foreach ($tool in @('curl.exe', $tarExe)) {
    if (!(Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "Required Windows tool '$tool' not found in PATH."
    }
}

$dirs = @(
    (Join-Path $root 'downloads'),
    (Join-Path $root 'engine'),
    (Join-Path $root 'control'),
    (Join-Path $root 'models\Inkling-2-Mini-Strata'),
    (Join-Path $root 'packs\inkling-2-mini-sq-10\tokenizer'),
    (Join-Path $root 'logs')
)
foreach ($d in $dirs) { New-Item -ItemType Directory -Force -Path $d | Out-Null }

# 3. Download & extract strata-inkling engine
$knownArchiveSha = @{
    'strata-inkling-0.1.73-windows-x86_64-hip-rdna2.tar.gz' = '35b2ff9298ebf48abb9c6f5b574cbc98493ebb6cd13486e38d3a99930c034244'
    'strata-inkling-0.1.73-windows-x86_64-hip-rdna3.tar.gz' = '63aba05804d6673db4f354c74005c1c830d20923fa2f688168c9c1e06604f834'
    'strata-inkling-0.1.73-windows-x86_64-hip-rx9070.tar.gz' = 'bd810d094f62df5ffbcb207dcb6f887bec81114b70d9e0ac4b909f40d15b6d66'
    'strata-inkling-0.1.73-windows-x86_64-hip-strix.tar.gz' = 'fa7482a6dc9f406b74198fe87c3ec656c46c7df33e612e8469fd8fe7f564376b'
    'strata-inkling-0.1.73-windows-x86_64-cuda-cuda12.tar.gz' = '239e74bf821e579799da8c64b2677fec7a8b88d6e2c41873e0e6de6ccfab59c7'
    'strata-inkling-0.1.73-windows-x86_64-cuda-cuda13.tar.gz' = 'e60431ab33d5bdb13f2380392cd8412097e3ba80a3aca1aaae61acb1e4db9b8e'
    'strata-control-0.1.75.2-windows-x86_64.zip'            = 'dbdf09a219a4bd9268a260120a38e49bd502fc1d3633a83bb60361e9c67c46f1'
    'strata-control-0.1.73-windows-x86_64.zip'              = '53f5d172b202265d6127663e75084bf1345ef8edebc89fd02cb2e73c1d0303aa'
    'strata-inkling-0.1.72-windows-x86_64-hip-rdna2.tar.gz' = '71f5c8d3a44f262a85895f111e2c4209fb572ff3e57dd42d3ea27ce0ccd4b55c'
    'strata-control-0.1.72-windows-x86_64.zip'              = 'fd3516d58f453055848348030e32d17ca063a93749c1b1eb8d252daa34c94af5'
    'strata-inkling-0.1.66-windows-x86_64-hip-rdna2.tar.gz' = 'a0b0c9a832aaa7f111ce5732cd2e965fabe921d2cea1efc770a27e16c6cf3df0'
    'strata-control-0.1.66-windows-x86_64.zip'              = '2130761067a1c83a6066027866d1dde087402a820859e4008b113a3e5f758122'
}
function Assert-FileSha256([string]$FilePath, [string]$ExpectedSha, [string]$Label) {
    if (-not $ExpectedSha) { return }
    $actual = (Get-FileHash -Path $FilePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $ExpectedSha.ToLowerInvariant()) {
        throw "SHA-256 verification failed for $Label ($FilePath): got $actual, expected $ExpectedSha"
    }
    Write-Host "  [OK] SHA-256 verified: $Label" -ForegroundColor DarkGreen
}

$engineExe = Join-Path $root 'engine\strata-inkling.exe'
$engineArchiveName = "strata-inkling-$EngineVersion-windows-x86_64-$EngineFlavor.tar.gz"
$engineArchive = Join-Path $root "downloads\$engineArchiveName"
$curEngVer = ''
$buildJsonPath = Join-Path $root 'engine\BUILD.json'
if (Test-Path $buildJsonPath) {
    try { $curEngVer = [string](Get-Content $buildJsonPath -Raw | ConvertFrom-Json).version } catch {}
}
if (!(Test-Path $engineExe) -or ($curEngVer -ne $EngineVersion)) {
    Write-Host "[1/6] Downloading strata-inkling $EngineVersion ($EngineFlavor)..." -ForegroundColor Yellow
    $url = "https://github.com/Niko1221/Strata/releases/download/$StrataRelease/$engineArchiveName"
    & curl.exe -fSL -C - --retry 5 --connect-timeout 30 $url -o $engineArchive
    if ($LASTEXITCODE -ne 0) { throw "Failed to download strata-inkling engine." }
    if ($knownArchiveSha.ContainsKey($engineArchiveName)) {
        Assert-FileSha256 $engineArchive $knownArchiveSha[$engineArchiveName] $engineArchiveName
    }
    & $tarExe -xzf $engineArchive -C (Join-Path $root 'engine')
    if ($LASTEXITCODE -ne 0) { throw "Failed to extract strata-inkling engine archive." }
} else {
    Write-Host "[1/6] strata-inkling.exe $EngineVersion already installed." -ForegroundColor Green
}

# 4. Download & extract strata-control (bundled Python 3.12 + serve/server.py)
$python = Join-Path $root 'control\python\python.exe'
$pythonw = Join-Path $root 'control\python\pythonw.exe'
$controlArchiveName = "strata-control-$ControlVersion-windows-x86_64.zip"
$controlArchive = Join-Path $root "downloads\$controlArchiveName"
$curCtrlVer = ''
$ctrlVerPath = Join-Path $root 'control\VERSION'
if (Test-Path $ctrlVerPath) {
    try { $curCtrlVer = (Get-Content $ctrlVerPath -Raw).Trim() } catch {}
}
if (!(Test-Path $python) -or ($curCtrlVer -ne $ControlVersion)) {
    Write-Host "[2/6] Downloading strata-control $ControlVersion (with bundled Python 3.12)..." -ForegroundColor Yellow
    $url = "https://github.com/Niko1221/Strata/releases/download/$ControlRelease/$controlArchiveName"
    & curl.exe -fSL -C - --retry 5 --connect-timeout 30 $url -o $controlArchive
    if ($LASTEXITCODE -ne 0) { throw "Failed to download strata-control." }
    if ($knownArchiveSha.ContainsKey($controlArchiveName)) {
        Assert-FileSha256 $controlArchive $knownArchiveSha[$controlArchiveName] $controlArchiveName
    }
    & $tarExe -xf $controlArchive -C (Join-Path $root 'control')
    if ($LASTEXITCODE -ne 0) {
        Remove-Item -Path $ctrlVerPath -Force -ErrorAction SilentlyContinue
        throw "Failed to extract strata-control archive. Please close any running Inkling GUI/Gateway first."
    }
} else {
    Write-Host "[2/6] strata-control $ControlVersion already installed." -ForegroundColor Green
}

# Cryptographically verify extracted engine Ed25519 signature & full SHA-256 manifest (covers all GPU flavors)
$engManifest = Join-Path $root 'engine\engine-component.json'
if ((Test-Path $python) -and (Test-Path $engManifest)) {
    Write-Host "  Verifying engine Ed25519 signature & file SHA-256 manifest..." -ForegroundColor DarkCyan
    & $python -c "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from strata_control import engine_component as ec; c = ec.read_manifest(Path(sys.argv[2]), component_id='strata-inkling'); ec.verify_signature(c, environ={'STRATA_REQUIRE_SIGNED_COMPONENTS': '1'}); ec.verify(c, full=True); print('  [OK] Engine Ed25519 signature + full SHA-256 verified (' + str(len(c.files)) + ' files)')" (Join-Path $root 'control') (Join-Path $root 'engine')
    if ($LASTEXITCODE -ne 0) { throw "Engine Ed25519 signature or SHA-256 manifest verification failed!" }
}

# 5. Download tokenizer + model pack + verify/self-repair SHA-256
$modelDir = Join-Path $root 'models\Inkling-2-Mini-Strata'
$modelFile = Join-Path $modelDir $packMeta.file
$modelUrl = "https://huggingface.co/strata-engine/Inkling-2-Mini-Strata/resolve/main/$($packMeta.file)"

$tokFileSha = @{
    'chat_template.jinja'     = '53a9035f3255945704b5857657cfb00c1165090c0641c4f782a0cbf268cc16dc'
    'config.json'             = 'a7a349601f0984c4abf999c480ef775d8567d21f5f84b4e8a3e035b44f288dc2'
    'special_tokens_map.json' = 'c16f44b3594563d82743ddb0417a2be1bfe3e2000dfad2da4b8f32554593e1a0'
    'tokenizer.json'          = '7f332727f9a3f093dd452a39cc978e6757627e5dad1b0673aa4e75174f236dd6'
    'tokenizer_config.json'   = 'bf09342d285139fd37ce10c70878af1d52cb390e9901e10248654293a80ee636'
}
Write-Host "[3/6] Downloading & verifying tokenizer & config files..." -ForegroundColor Yellow
foreach ($f in @('SHA256SUMS.txt', 'chat_template.jinja', 'config.json', 'special_tokens_map.json', 'tokenizer.json', 'tokenizer_config.json')) {
    $dst = Join-Path $modelDir $f
    if (!(Test-Path $dst)) {
        & curl.exe -fSL --retry 3 "https://huggingface.co/strata-engine/Inkling-2-Mini-Strata/resolve/main/$f" -o $dst
    }
    if ($tokFileSha.ContainsKey($f)) {
        Assert-FileSha256 $dst $tokFileSha[$f] $f
    }
}

if (-not $SkipModelDownload) {
    $needDl = $true
    if ((Test-Path $modelFile) -and ((Get-Item $modelFile).Length -eq $packMeta.bytes)) {
        $needDl = $false
        Write-Host "[4/6] Model file already downloaded ($($packMeta.file)); verifying integrity..." -ForegroundColor Yellow
    } else {
        Write-Host "[4/6] Downloading $($packMeta.file) ($([math]::Round($packMeta.bytes / 1e9, 2)) GB, resumable)..." -ForegroundColor Yellow
        & curl.exe --http1.1 -fSL -C - --retry 5 --connect-timeout 30 $modelUrl -o $modelFile
        if ($LASTEXITCODE -ne 0) { throw "Model download interrupted; re-run Install.cmd to resume." }
    }
    & $python (Join-Path $root 'scripts\Verify-Download.py') $modelFile $modelUrl $packMeta.sha "$($packMeta.bytes)"
    if ($LASTEXITCODE -ne 0) { throw "Model SHA-256 verification/repair failed." }

    if ($WithVision) {
        $visFile = Join-Path $modelDir 'Inkling-2-Mini-Vision.strata'
        $visUrl = 'https://huggingface.co/strata-engine/Inkling-2-Mini-Strata/resolve/main/Inkling-2-Mini-Vision.strata'
        if (!(Test-Path $visFile) -or ((Get-Item $visFile).Length -ne 636526592)) {
            Write-Host "Downloading optional Vision shard (0.64 GB)..." -ForegroundColor Yellow
            & curl.exe --http1.1 -fSL -C - --retry 5 $visUrl -o $visFile
        }
        & $python (Join-Path $root 'scripts\Verify-Download.py') $visFile $visUrl '6589eff47f9c20bc3a032faa3d449f10bf4f04a84cc6b2ee8a44d51d2b6fc677' '636526592'
    }
} else {
    Write-Host "[4/6] Skipped model download (-SkipModelDownload)." -ForegroundColor DarkGray
}

# 6. Build tokenizer pack, icons, tuned configs, gateway config, and zero-console shortcut
Write-Host "[5/6] Building tokenizer pack, icons & tuned configs..." -ForegroundColor Yellow
$tokOut = Join-Path $root 'packs\inkling-2-mini-sq-10\tokenizer'
& $python -c "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import inkling_tokenizer; inkling_tokenizer.convert_files(Path(sys.argv[2]) / 'tokenizer.json', Path(sys.argv[2]) / 'chat_template.jinja', Path(sys.argv[3]))" (Join-Path $root 'control\tools') $modelDir $tokOut
if (Test-Path (Join-Path $root 'gui\make_icon.py')) {
    & $python (Join-Path $root 'gui\make_icon.py')
}

$fastArgs = @('--native', $modelFile, '--max-context', '32768', '--kv', $defaultKv, '--draft', $defaultDraft)
$dsparkArgs = @('--native', $modelFile, '--max-context', '32768', '--kv', $defaultKv, '--draft', 'dspark', '--draft-adapt')
if ($isRdna2) {
    $fastArgs += @('--vram-experts-gb', '8.5')
    $dsparkArgs += @('--vram-experts-gb', '8.5')
}
if ($WithVision -and (Test-Path (Join-Path $modelDir 'Inkling-2-Mini-Vision.strata'))) {
    $visPath = Join-Path $modelDir 'Inkling-2-Mini-Vision.strata'
    $fastArgs += @('--vision', $visPath)
    $dsparkArgs += @('--vision', $visPath)
}

$baseCfg = @{
    exe = $engineExe
    args = $fastArgs
    cwd = (Join-Path $root 'control')
    tokenizer = $tokOut
    model_name = 'inkling-2-mini-sq-10'
    aliases = @('inkling-2-mini', 'inkling', 'strata')
    arch = 'inkling2_loop'
    backend = $backendName
    log = (Join-Path $root 'logs\strata-inkling-sq10.log')
    lib_dirs = @((Join-Path $root 'engine'))
    port = $BackendPort
    drafting = $defaultDraft
    parallel = 1
    sampling = @{ temperature = 1.0 }
    fit_max_tokens = $true
    open_browser = $true
    env = @{ STRATA_INKLING_EFFORT = 'none' }
}
$baseCfg | ConvertTo-Json -Depth 5 | Set-Content (Join-Path $root 'strata-inkling-sq10.json') -Encoding utf8

$dsparkCfg = $baseCfg.Clone()
$dsparkCfg.args = $dsparkArgs
$dsparkCfg.log = (Join-Path $root 'logs\strata-inkling-sq10-dspark.log')
$dsparkCfg.drafting = 'dspark'
$dsparkCfg.sampling = @{ temperature = 0.2 }
$dsparkCfg | ConvertTo-Json -Depth 5 | Set-Content (Join-Path $root 'strata-inkling-sq10-dspark.json') -Encoding utf8

$gwCfgPath = Join-Path $root 'gateway-config.json'
if (!(Test-Path $gwCfgPath)) {
    @{
        enabled = $true
        host = if ($LanAccess) { '0.0.0.0' } else { '127.0.0.1' }
        port = $GatewayPort
        api_key = ''
        auto_wake = $true
        idle_unload_min = 0
        default_reasoning_effort = 'none'
        force_reasoning_effort = $false
        default_pack = $ModelPack
        default_mode = 'fast'
        default_context = 32768
        default_kv = $defaultKv
        default_chunk = 512
        backend_port = $BackendPort
    } | ConvertTo-Json -Depth 3 | Set-Content $gwCfgPath -Encoding utf8
}

$control = Join-Path $root 'control'
$patchScript = Join-Path $root 'scripts\patch_inkling_thinking.py'
if (Test-Path $patchScript) {
    try {
        & $python $patchScript --control-dir $control | Out-Null
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "Inkling thinking patch exited with code $LASTEXITCODE"
        }
    } catch {
        Write-Warning "Inkling thinking patch skipped: $_"
    }
}

Write-Host "[6/6] Running GPU selfcheck & creating desktop GUI shortcut..." -ForegroundColor Yellow
if (Test-Path $modelFile) {
    & $engineExe --selfcheck --native $modelFile --kv $defaultKv
}

$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut((Join-Path $root 'Inkling-2-Mini 控制台.lnk'))
$lnk.TargetPath = $pythonw
$lnk.Arguments = '"' + (Join-Path $root 'gui\app.py') + '" --launch'
$lnk.WorkingDirectory = $root
$lnk.IconLocation = (Join-Path $root 'gui\inkling.ico') + ',0'
$lnk.Description = 'Strata Inkling-2-Mini 圖形控制台 & Open Agent Gateway'
$lnk.Save()

Write-Host ""
Write-Host "============================================================" -ForegroundColor Green
Write-Host "  安裝與調校全部完成！" -ForegroundColor Green
Write-Host "  1. 雙擊「Inkling-2-Mini 控制台.lnk」即可開啟無黑框 GUI" -ForegroundColor White
Write-Host "  2. 開放 Agent 閘道（相容 OpenAI / Ollama / LM Studio / Anthropic）：" -ForegroundColor White
Write-Host "     - OpenAI / LM Studio : http://127.0.0.1:$GatewayPort/v1" -ForegroundColor Cyan
Write-Host "     - Ollama 相容端點    : http://127.0.0.1:$GatewayPort" -ForegroundColor Cyan
Write-Host "     - Anthropic API      : http://127.0.0.1:$GatewayPort/v1/messages" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Green

if ($LaunchGui) {
    Start-Process -FilePath $pythonw -ArgumentList ('"' + (Join-Path $root 'gui\app.py') + '" --launch') -WorkingDirectory $root
}
