param([string]$SdkDependencies = '', [string]$PythonArchive = '')

$ErrorActionPreference = 'Stop'
$sdkTaskRoot = $PSScriptRoot
if (-not $SdkDependencies) { $SdkDependencies = Join-Path $sdkTaskRoot 'build\sdk-deps' }
if (-not $PythonArchive) { $PythonArchive = Join-Path $sdkTaskRoot 'build\sdk-python\python-3.12.10-embed-amd64.zip' }
if (-not (Test-Path -LiteralPath $SdkDependencies -PathType Container)) { throw 'Missing pinned SDK dependencies in build/sdk-deps.' }
if (-not (Test-Path -LiteralPath $PythonArchive -PathType Leaf)) { throw 'Missing verified official CPython 3.12.10 embeddable archive.' }
$sdkStage = Join-Path $sdkTaskRoot 'build\sdk-helper\portable'
$sdkOutput = Join-Path $sdkTaskRoot 'hongguo_runtime\sdk_helper'
foreach ($sdkTarget in @($sdkStage, $sdkOutput)) {
    $sdkResolvedTarget = [IO.Path]::GetFullPath($sdkTarget)
    if (-not $sdkResolvedTarget.StartsWith([IO.Path]::GetFullPath($sdkTaskRoot) + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe SDK bundle output path.' }
}
if (Test-Path -LiteralPath $sdkStage) { Remove-Item -LiteralPath $sdkStage -Recurse -Force }
& python (Join-Path $sdkTaskRoot 'prepare_sdk_bundle.py') $SdkDependencies $PythonArchive $sdkStage
if ($LASTEXITCODE -ne 0) { throw 'SDK portable bundle preparation failed.' }
foreach ($sdkBinary in @('python.exe', 'python312.dll')) {
    $sdkSignature = Get-AuthenticodeSignature -LiteralPath (Join-Path $sdkStage $sdkBinary)
    if ($sdkSignature.Status -ne 'Valid' -or $sdkSignature.SignerCertificate.Subject -notmatch 'Python Software Foundation') {
        throw ('Official Python signature verification failed: ' + $sdkBinary)
    }
}
# Keep the signed CPython binaries and their default mitigations unchanged.
# Isolated ._pth and -I/-B exclude user site, environment Python paths and pyc writes.
& (Join-Path $sdkStage 'python.exe') -I -B (Join-Path $sdkStage 'sdk_playback_helper.py') --offline-test
if ($LASTEXITCODE -ne 0) { throw 'Packaged SDK offline validation failed; keep the current application.' }
if (Test-Path -LiteralPath $sdkOutput) { Remove-Item -LiteralPath $sdkOutput -Recurse -Force }
Copy-Item -LiteralPath $sdkStage -Destination $sdkOutput -Recurse -Force
& python (Join-Path $sdkTaskRoot 'update_sdk_manifest.py')
if ($LASTEXITCODE -ne 0) { throw 'SDK source manifest update failed.' }
Write-Output ('SDK portable helper verified: ' + (Join-Path $sdkOutput 'python.exe'))
