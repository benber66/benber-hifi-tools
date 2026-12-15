# Pinned full build: essentials does NOT include libsoxr.
$ErrorActionPreference = 'Stop'
$dependencyTarget = Join-Path $PSScriptRoot 'ffmpeg'
if (Test-Path -LiteralPath $dependencyTarget) { throw 'ffmpeg directory already exists; remove or rename it intentionally before reinstalling.' }
$dependencyTemp = Join-Path ([IO.Path]::GetTempPath()) ([IO.Path]::GetRandomFileName())
New-Item -ItemType Directory -Path $dependencyTemp | Out-Null
try {
    $dependencyArchive = Join-Path $dependencyTemp 'full.zip'
    Invoke-WebRequest -Uri 'https://github.com/GyanD/codexffmpeg/releases/download/9.0.2/ffmpeg-9.0.2-full_build.zip' -OutFile $dependencyArchive
    $dependencyHash = (Get-FileHash -LiteralPath $dependencyArchive -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($dependencyHash -ne '759d0a9831c436a0eb331ad36f236c06cb04aaa0005da46571f0e9d3d9206f6b') { throw 'FFmpeg SHA256 verification failed.' }
    Expand-Archive -LiteralPath $dependencyArchive -DestinationPath $dependencyTemp
    $dependencyRoot = Join-Path $dependencyTemp 'ffmpeg-9.0.2-full_build'
    New-Item -ItemType Directory -Path $dependencyTarget | Out-Null
    foreach ($dependencyName in @('ffmpeg.exe','ffprobe.exe')) {
        Copy-Item -LiteralPath (Join-Path $dependencyRoot ('bin\' + $dependencyName)) -Destination $dependencyTarget
    }
    Copy-Item -LiteralPath (Join-Path $dependencyRoot 'LICENSE') -Destination $dependencyTarget
    Copy-Item -LiteralPath (Join-Path $dependencyRoot 'README.txt') -Destination $dependencyTarget
    Write-Output 'Verified FFmpeg 9.0.2 full build installed. Original download/source: https://www.gyan.dev/ffmpeg/builds/'
}
finally {
    $resolvedDependencyTemp = [IO.Path]::GetFullPath($dependencyTemp)
    $resolvedSystemTemp = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
    if (-not $resolvedDependencyTemp.StartsWith($resolvedSystemTemp,[StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe temporary directory cleanup target.' }
    Remove-Item -LiteralPath $resolvedDependencyTemp -Recurse -Force
}
