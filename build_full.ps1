param([switch]$SkipTests)

# Clean standalone Full release; never installs, starts the app, or copies data.
$ErrorActionPreference = 'Stop'
$taskRoot = [System.IO.Path]::GetFullPath($PSScriptRoot)
$stamp = (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0, 6)
$stageRoot = Join-Path $taskRoot ('build\full\' + $stamp)
$releaseRoot = Join-Path $taskRoot 'release'
$appName = 'VideoProjectManager'
$runtimeStage = Join-Path $stageRoot 'runtime\hongguo_runtime'
$codecStage = Join-Path $stageRoot 'runtime\bytevc2_runtime'
$builtApp = Join-Path $stageRoot ('dist\' + $appName)
$zip = Join-Path $releaseRoot ($appName + '-Full-' + $stamp + '.zip')
$report = Join-Path $releaseRoot ($appName + '-Full-' + $stamp + '.audit.json')

# Fresh paths only: no recursive deletion and no writes under the installed dist.
if (-not $stageRoot.StartsWith((Join-Path $taskRoot 'build\full\'), [System.StringComparison]::OrdinalIgnoreCase)) {
    throw 'Thu muc build nam ngoai build\full.'
}
if (Test-Path -LiteralPath $stageRoot) { throw 'Thu muc build da ton tai; khong ghi de.' }
if (-not (Test-Path -LiteralPath (Join-Path $taskRoot 'main_full.py'))) { throw 'Chua co main_full.py; dung build.' }

Push-Location -LiteralPath $taskRoot
try {
    if (-not $SkipTests) {
        & python -m unittest test_tk_gc test_sell_release test_full_entry test_hongguo_download_limit test_hongguo_download_integration test_hongguo_daily_following test_hongguo_season_tracking
        if ($LASTEXITCODE -ne 0) { throw 'Kiem thu Full that bai; dung build.' }
        # Edition fixtures create Tk roots directly; isolate their finalizers
        # from download workers in other test modules, as in the app process.
        & python -m unittest test_main_modes
        if ($LASTEXITCODE -ne 0) { throw 'Kiem thu giao dien Full that bai; dung build.' }
    }
    & python sell_release.py prepare-runtime (Join-Path $taskRoot 'hongguo_runtime') $runtimeStage
    if ($LASTEXITCODE -ne 0) { throw 'Kiem tra runtime that bai.' }
    & (Join-Path $runtimeStage 'sdk_helper\python.exe') -I -B (Join-Path $runtimeStage 'sdk_helper\sdk_playback_helper.py') --offline-test
    if ($LASTEXITCODE -ne 0) { throw 'SDK di kem khong chay duoc; dung build.' }
    & python sell_release.py prepare-codec (Join-Path $taskRoot 'bytevc2_runtime') $codecStage
    if ($LASTEXITCODE -ne 0) { throw 'Kiem tra bo chuyen video that bai.' }
    & python -m PyInstaller --noconfirm --windowed --onedir --name $appName --collect-all PIL --collect-all av `
        --add-data "$runtimeStage;hongguo_runtime" --add-data "$codecStage;bytevc2_runtime" `
        --distpath (Join-Path $stageRoot 'dist') `
        --workpath (Join-Path $stageRoot 'work') --specpath $stageRoot main_full.py
    if ($LASTEXITCODE -ne 0) { throw 'Build Full that bai; ban dang dung khong thay doi.' }
    # collect-all can include an interpreter cache beside third-party licenses.
    # Remove only .pyc files in verified cache directories of this fresh build.
    $builtPrefix = [System.IO.Path]::GetFullPath($builtApp) + [System.IO.Path]::DirectorySeparatorChar
    $cacheFolders = @(Get-ChildItem -LiteralPath $builtApp -Directory -Recurse -Force -Filter '__pycache__')
    foreach ($cacheFolder in $cacheFolders) {
        $cachePath = (Resolve-Path -LiteralPath $cacheFolder.FullName).ProviderPath
        if (-not $cachePath.StartsWith($builtPrefix, [System.StringComparison]::OrdinalIgnoreCase) -or
            ($cacheFolder.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
            throw 'Cache nam ngoai thu muc build hoac la lien ket; dung dong goi.'
        }
        $cacheFiles = @(Get-ChildItem -LiteralPath $cachePath -Force)
        foreach ($cacheFile in $cacheFiles) {
            if ($cacheFile.PSIsContainer -or $cacheFile.Extension -ne '.pyc' -or
                ($cacheFile.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
                throw 'Thu muc cache co tep khong mong doi; dung dong goi.'
            }
        }
        foreach ($cacheFile in $cacheFiles) { Remove-Item -LiteralPath $cacheFile.FullName }
        Remove-Item -LiteralPath $cachePath
    }
    & python sell_release.py package $builtApp $zip $report --edition full
    if ($LASTEXITCODE -ne 0) { throw 'Kiem tra/nen Full that bai; chua co goi phat hanh duoc xac nhan.' }
    Write-Output ('EXE: ' + (Join-Path $builtApp ($appName + '.exe')))
    Write-Output ('ZIP: ' + $zip)
    Write-Output ('AUDIT: ' + $report)
}
finally {
    Pop-Location
}
