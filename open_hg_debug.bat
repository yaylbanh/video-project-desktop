@echo off
rem Open the HG app with WebView2 remote debugging on 127.0.0.1:9333 so the
rem "Phim moi theo ngay" tab can read the lists HG shows. Close HG fully first.
set WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--remote-debugging-port=9333 --remote-allow-origins=http://127.0.0.1:9333
for %%f in ("D:\Download\HG*.exe") do (
    start "" "%%f"
    goto :done
)
echo Khong tim thay app HG trong D:\Download
pause
:done
