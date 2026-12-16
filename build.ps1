param([switch]$Test)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = ''
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (!(Test-Path -LiteralPath $python)) {
    py -3.10 -m venv .venv
    if ($LASTEXITCODE) { throw 'Python 3.10 x64 is required' }
}
& $python -m pip install --disable-pip-version-check --only-binary=:all: -r requirements-build.txt
if ($LASTEXITCODE) { throw 'Dependency installation failed' }
if (!(Test-Path -LiteralPath 'ffmpeg\ffmpeg.exe') -or !(Test-Path -LiteralPath 'ffmpeg\ffprobe.exe')) {
    throw 'Run .\download_ffmpeg.ps1 first, or supply ffmpeg and ffprobe in .\ffmpeg'
}
$dist = Join-Path $PSScriptRoot 'dist\Benber HiFi Tools'
$distFfmpeg = Join-Path $dist 'ffmpeg'
# 构建前安全移除 dist 中旧的 ffmpeg 目录联接，避免 PyInstaller 清理输出目录时误处理链接目标
if (Test-Path -LiteralPath $distFfmpeg) {
    $old = Get-Item -LiteralPath $distFfmpeg -Force
    if ($old.Attributes -band [IO.FileAttributes]::ReparsePoint) { $old.Delete() } else { Remove-Item -LiteralPath $distFfmpeg -Recurse -Force }
}
& $python -m PyInstaller --noconfirm hifi.spec
if ($LASTEXITCODE) { throw 'Build failed' }
# ffmpeg 全工程只保留一份:dist 内用目录联接引用源码 ffmpeg,避免每次构建重复复制约 434 MB
New-Item -ItemType Junction -Path $distFfmpeg -Target (Join-Path $PSScriptRoot 'ffmpeg') | Out-Null
if ($Test) {
    $report = Join-Path $PSScriptRoot 'build\packaged-tests.json'
    $proc = Start-Process -FilePath "$dist\Benber HiFi Tools.exe" -WorkingDirectory $dist -WindowStyle Hidden -PassThru -Wait -ArgumentList @('--optimizer-tests', ('"' + $report + '"'))
    if ($proc.ExitCode -ne 0 -or !(Get-Content -LiteralPath $report -Raw -Encoding utf8 | ConvertFrom-Json).passed) { throw "Tests failed, see $report" }
    Write-Output "Test report: $report"
}
Write-Output "Local app: $dist\Benber HiFi Tools.exe"
