param([switch]$SkipTests, [switch]$BuildOnly)

$ErrorActionPreference = 'Stop'
$taskRoot = $PSScriptRoot
$stageRoot = Join-Path $taskRoot 'build\hongguo-release'
$installRoot = Join-Path $taskRoot 'dist\VideoProjectManagerPortable'
$stageDist = Join-Path $stageRoot 'dist'
$builtApp = Join-Path $stageDist 'VideoProjectManagerPortable'
$runtimeRoot = Join-Path $taskRoot 'hongguo_runtime'
$codecRoot = Join-Path $taskRoot 'bytevc2_runtime'

Push-Location -LiteralPath $taskRoot
try {
    & (Join-Path $taskRoot 'build_sdk_playback.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'Build SDK that bai; ban hien tai chua bi thay doi.' }
    if (-not $SkipTests) {
        & (Join-Path $runtimeRoot 'sdk_helper\python.exe') -I -B -c "import sys,unittest;sys.path.insert(0,sys.argv[1]);result=unittest.TextTestRunner().run(unittest.defaultTestLoader.discover(sys.argv[1],pattern='sdk_playback_helper_test.py'));raise SystemExit(not result.wasSuccessful())" $runtimeRoot
        if ($LASTEXITCODE -ne 0) { throw 'Kiem thu SDK helper that bai; dung build.' }
        & python -m unittest test_tk_gc test_release_backup test_app_paths test_local_covers test_watch_covers test_watch_delete_ui test_watch_cleanup test_main_notifications test_folder_delete test_main_folders test_hongguo_monitor test_hongguo_windows test_hongguo_watch test_hongguo_ui test_hongguo_search test_hongguo_agent test_hongguo_rank test_hongguo_daily test_hongguo_daily_updates test_hongguo_daily_ui test_hongguo_recommendations test_hongguo_recommendations_ui test_hongguo_discovery_tracking test_hongguo_season_tracking test_hongguo_daily_tracking test_hongguo_daily_following test_hongguo_app_discovery test_hongguo_scan_filters test_hongguo_source_update test_hongguo_source_update_ui test_hongguo_download_source test_hongguo_download_catalogue test_hongguo_catalogue_transport test_hongguo_download_transfer test_hongguo_download_media test_hongguo_bytevc2 test_hongguo_download_ui test_hongguo_download_integration test_hongguo_download_search test_hongguo_download_assets test_hongguo_download_queue test_hongguo_download_library test_hongguo_library_migration test_hongguo_download_state test_hongguo_download_pending test_hongguo_missing
        if ($LASTEXITCODE -ne 0) { throw 'Kiem thu that bai; dung build.' }
        & python -m unittest test_main_instance
        if ($LASTEXITCODE -ne 0) { throw 'Kiem thu khoa ung dung that bai; dung build.' }
        & (Join-Path $runtimeRoot 'node.exe') --test (Join-Path $runtimeRoot 'worker.test.cjs') (Join-Path $runtimeRoot 'app-source.test.cjs') (Join-Path $runtimeRoot 'playback-device.test.cjs') (Join-Path $runtimeRoot 'playback-signature.test.cjs') (Join-Path $runtimeRoot 'playback-signature-v5.test.cjs') (Join-Path $runtimeRoot 'mobile-playback-v5.test.cjs') (Join-Path $runtimeRoot 'hgm-playback.test.cjs') (Join-Path $runtimeRoot 'hgm-native-worker.test.cjs') (Join-Path $runtimeRoot 'sdk-playback.test.cjs')
        if ($LASTEXITCODE -ne 0) { throw 'Kiem thu runtime that bai; dung build.' }
        & (Join-Path $runtimeRoot 'node.exe') --test (Join-Path $runtimeRoot 'current-playback.test.cjs')
        if ($LASTEXITCODE -ne 0) { throw 'Kiem thu giao thuc phat hien tai that bai; dung build.' }
    }
    & python -m PyInstaller --noconfirm --windowed --onedir --name VideoProjectManagerPortable --collect-all PIL --collect-all av --add-data "$runtimeRoot;hongguo_runtime" --add-data "$codecRoot;bytevc2_runtime" --distpath $stageDist --workpath (Join-Path $stageRoot 'work') --specpath $stageRoot main.py
    if ($LASTEXITCODE -ne 0) { throw 'Build that bai; ban hien tai chua bi thay doi.' }
    if (-not (Test-Path -LiteralPath (Join-Path $builtApp 'VideoProjectManagerPortable.exe'))) { throw 'Khong tim thay file EXE sau build.' }
    if ($BuildOnly) {
        Write-Output ('Da build, chua thay doi ban dang dung: ' + $builtApp)
        return
    }

    if (Test-Path -LiteralPath $installRoot) {
        $backupRoot = Join-Path $taskRoot ('backups\VideoProjectManagerPortable-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
        & python release_backup.py $installRoot $backupRoot
        if ($LASTEXITCODE -ne 0) { throw 'Sao luu that bai; chua thay doi ban hien tai.' }
        Write-Output ('Da sao luu ban cu: ' + $backupRoot)
    }
    New-Item -ItemType Directory -Path $installRoot -Force | Out-Null
    Get-ChildItem -LiteralPath $builtApp -Force | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $installRoot -Recurse -Force
    }
    $installedData = Join-Path $installRoot 'data'
    New-Item -ItemType Directory -Path $installedData -Force | Out-Null
    $existingSettings = Join-Path $installedData 'settings.json'
    $sourceSettings = Join-Path $taskRoot 'data\settings.json'
    if ((-not (Test-Path -LiteralPath $existingSettings)) -and (Test-Path -LiteralPath $sourceSettings)) {
        Copy-Item -LiteralPath $sourceSettings -Destination $existingSettings
    }
    $sourceMonitor = Join-Path $taskRoot 'data\hongguo\hongguo.sqlite3'
    $targetMonitor = Join-Path $installedData 'hongguo\hongguo.sqlite3'
    if ((Test-Path -LiteralPath $sourceMonitor) -and (-not (Test-Path -LiteralPath $targetMonitor))) {
        New-Item -ItemType Directory -Path (Split-Path -Parent $targetMonitor) -Force | Out-Null
        @'
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as source, sqlite3.connect(sys.argv[2]) as target:
    source.backup(target)
'@ | & python - $sourceMonitor $targetMonitor
        if ($LASTEXITCODE -ne 0) { throw 'Khong sao chep duoc danh sach Hongguo ban dau.' }
    }
    Write-Output ('Hoan tat: ' + (Join-Path $installRoot 'VideoProjectManagerPortable.exe'))
}
finally {
    Pop-Location
}
