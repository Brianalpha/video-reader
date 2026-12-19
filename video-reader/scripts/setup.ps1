#Requires -Version 7.0
# Extract the skill folder to D:\CodexVideoReader\video-reader before running.
$ErrorActionPreference = 'Stop'
$root = 'D:\CodexVideoReader'
$target = Join-Path $root 'video-reader'
$entry = Join-Path $env:USERPROFILE '.agents\skills\video-reader'
if (!(Test-Path -LiteralPath "$target\scripts\read.py")) {throw "请先将 video-reader 文件夹解压到 $root"}
$python = Join-Path $root 'venv\Scripts\python.exe'
$previous = @{}
foreach ($key in 'TEMP','TMP','UV_CACHE_DIR','PYTHONDONTWRITEBYTECODE') {
    $previous[$key] = [Environment]::GetEnvironmentVariable($key,'Process')
}
try {
    foreach ($folder in 'tmp','jobs','cache','exports') {
        New-Item -ItemType Directory -Path (Join-Path $root $folder) -Force | Out-Null
    }
    $env:TEMP = $env:TMP = "$root\tmp"
    $env:UV_CACHE_DIR = "$root\tmp\uv"
    $env:PYTHONDONTWRITEBYTECODE = '1'
    if (!(Test-Path -LiteralPath "$root\config.json")) {
        '{"ttl_hours":24,"max_cache_mib":2048}' | Set-Content -LiteralPath "$root\config.json"
    }
    if (!(Test-Path -LiteralPath $python)) {
        uv venv --python 3.12 "$root\venv"
        if ($LASTEXITCODE) {throw '创建运行环境失败'}
    }
    # silero-vad supplies an ONNX file. No torch runtime is needed.
    uv pip install --python $python --link-mode copy --no-deps -r "$target\scripts\requirements.txt"
    if ($LASTEXITCODE) {throw '安装依赖失败'}
    Push-Location -LiteralPath "$target\scripts"
    try {
        & $python -B -X utf8 -c "from speech import prepare;prepare();import sherpa_onnx,rapidocr_onnxruntime,playwright,yt_dlp"
        if ($LASTEXITCODE) {throw '检查依赖或模型失败'}
        & $python -B -X utf8 test_reader.py
        if ($LASTEXITCODE) {throw '自检失败'}
    } finally {Pop-Location}
    if (Test-Path -LiteralPath $entry) {
        $item=Get-Item -LiteralPath $entry
        if ($item.LinkType -ne 'Junction' -or $item.LinkTarget -ne $target) {throw "已有技能入口，未覆盖 $entry"}
    } else {
        New-Item -ItemType Directory -Path (Split-Path $entry) -Force | Out-Null
        New-Item -ItemType Junction -Path $entry -Target $target | Out-Null
    }
    Write-Output "视频速读已就绪 $target"
} finally {
    foreach ($key in $previous.Keys) {
        [Environment]::SetEnvironmentVariable($key,$previous[$key],'Process')
    }
}
