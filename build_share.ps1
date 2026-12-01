param([switch]$SkipTests)

# Builds a clean copy of the app to send to other people:
# release\share\VideoProjectManager-<date>.zip
# The zip holds only the program (no data folder, settings, logs, databases or backups),
# and does not touch the copy installed in dist\.

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$stamp = Get-Date -Format 'yyyyMMdd-HHmm'
$shareRoot = Join-Path $root 'release\share'
$work = Join-Path $root 'build\share'
$appName = 'VideoProjectManager'
$built = Join-Path $work "dist\$appName"
$zip = Join-Path $shareRoot "$appName-$stamp.zip"

Push-Location -LiteralPath $root
try {
    if (-not $SkipTests) {
        Write-Output 'Dang chay kiem thu...'
        & python -m unittest test_release_backup test_app_paths test_local_covers test_watch_covers test_watch_delete_ui test_watch_cleanup test_main_notifications test_folder_delete test_main_folders test_hongguo_monitor test_hongguo_windows test_hongguo_watch test_hongguo_ui test_hongguo_search test_hongguo_agent test_hongguo_rank test_hongguo_daily
        if ($LASTEXITCODE -ne 0) { throw 'Kiem thu that bai; dung build.' }
    }
    if (Test-Path -LiteralPath $work) { Remove-Item -LiteralPath $work -Recurse -Force }
    Write-Output 'Dang dong goi bang PyInstaller...'
    & python -m PyInstaller --noconfirm --windowed --onedir --name $appName --collect-all PIL `
        --distpath (Join-Path $work 'dist') --workpath (Join-Path $work 'work') --specpath $work main.py
    if ($LASTEXITCODE -ne 0) { throw 'Build that bai.' }
    if (-not (Test-Path -LiteralPath (Join-Path $built "$appName.exe"))) { throw 'Khong tim thay file EXE sau build.' }

    # Never ship personal data, even if something created it during the build.
    foreach ($name in @('data', 'backups', 'logs')) {
        $path = Join-Path $built $name
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force }
    }

    $readme = @'
VIDEO PROJECT MANAGER - HUONG DAN NHANH
=====================================

1. Giai nen ca thu muc ra mot cho co quyen ghi (vi du D:\VideoProjectManager).
   Khong chay truc tiep trong file zip.
2. Mo VideoProjectManager.exe.
3. Tab "Folder tren may": bam nut chon folder goc de tro toi thu muc phim cua ban.
4. Tab "Phim moi theo ngay" (doc ke tu app HG):
   - Can app HG短剧助手 da dang nhap va con han ban quyen tren may nay.
   - Tat han app HG truoc (ca bieu tuong duoi khay dong ho).
   - Bam "Chon file app HG..." de chon file .exe cua HG (chi can lan dau).
   - Bam "Mo app HG (doc ke)". Khi den xanh, tab tu quet.
   - Moi lan sau, mo HG bang nut nay thi tab moi doc ke duoc.
5. Du lieu cua app nam trong thu muc "data" ben canh file exe (tu tao khi chay).
   Khi cap nhat ban moi: giai nen de len thu muc cu, thu muc "data" duoc giu nguyen.

Yeu cau: Windows 10/11 64-bit.
'@
    Set-Content -LiteralPath (Join-Path $built 'HUONG_DAN.txt') -Value $readme -Encoding UTF8

    New-Item -ItemType Directory -Path $shareRoot -Force | Out-Null
    Write-Output 'Dang nen zip...'
    # Python's zipfile writes standard "/" paths; PowerShell 5 / .NET Framework write "\",
    # which some unzip tools turn into odd file names.
    if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip -Force }
    @'
import os, sys, zipfile
src, dst = sys.argv[1], sys.argv[2]
base = os.path.dirname(src)
with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
    for folder, _, files in os.walk(src):
        for name in files:
            path = os.path.join(folder, name)
            archive.write(path, os.path.relpath(path, base).replace(os.sep, "/"))
'@ | & python - $built $zip
    if ($LASTEXITCODE -ne 0) { throw 'Nen zip that bai.' }
    $size = [math]::Round((Get-Item -LiteralPath $zip).Length / 1MB, 1)
    Write-Output ("Hoan tat: $zip ($size MB)")
}
finally {
    Pop-Location
}
