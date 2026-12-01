# Chuẩn bị bản source

Source dùng Python 3.12 64-bit trên Windows, Tkinter, Pillow, pywin32,
websockets, PyAV và Node.js 22 trở lên. Repo giữ mã nguồn, kiểm thử,
script build, SDK source, tài nguyên SDK và giấy phép. Bộ codec
`bytevc2_runtime` được giữ đầy đủ cùng mã nguồn tương ứng.

Dữ liệu cá nhân, `.env`, bản build/phát hành, Node executable và SDK helper
đã đóng gói được loại khỏi Git. `.gitattributes` giữ nguyên byte của các file
vì manifest runtime kiểm tra SHA256.

## Python và Node

Chạy trong thư mục repo bằng Python 3.12:

```powershell
python -m pip install Pillow pywin32 websockets av pyinstaller
```

Cài Node.js 22 trở lên. Khi chạy source, ứng dụng có thể dùng `node` từ PATH.
Các script kiểm thử và đóng gói cần thêm bản sao tại đường dẫn sau:

```powershell
Copy-Item -LiteralPath (Get-Command node.exe -ErrorAction Stop).Source -Destination .\hongguo_runtime\node.exe
```

## Tạo lại SDK helper

`build_sdk_playback.ps1` cần dependency đúng các phiên bản trong
`sdk-build-requirements.txt` và gói CPython 3.12.10 embedded 64-bit nguyên bản.
Các đầu vào này không được lưu trong Git. Chuẩn bị tại đường dẫn mặc định:

```powershell
python -m pip install --target .\build\sdk-deps -r .\sdk-build-requirements.txt
New-Item -ItemType Directory -Force -Path .\build\sdk-python | Out-Null
Invoke-WebRequest -Uri 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip' -OutFile .\build\sdk-python\python-3.12.10-embed-amd64.zip
.\build_sdk_playback.ps1
```

Hoặc truyền đường dẫn đến bộ đầu vào đã chuẩn bị:

```powershell
.\build_sdk_playback.ps1 -SdkDependencies 'C:\path\to\sdk-deps' -PythonArchive 'C:\path\to\python-3.12.10-embed-amd64.zip'
```

Script kiểm tra phiên bản dependency, SHA256 của gói Python, chữ ký
executable và kiểm thử SDK ngoại tuyến; sau đó tạo
`hongguo_runtime/sdk_helper` và cập nhật `source-manifest.json`.
Việc cài toàn bộ phiên bản đã cố định trên máy mới chưa được kiểm chứng
trong lần đưa source lên GitHub này; nếu kho pip không có phiên bản cần dùng,
cần cung cấp đúng bộ dependency đã xác minh.

## Chạy và đóng gói

Sau khi chuẩn bị runtime:

```powershell
python main.py
```

Tạo bản Full riêng trong `release`:

```powershell
.\build_full.ps1
```

Xem thêm [README.md](README.md), [HONGGUO.md](HONGGUO.md) và tài liệu trong
hai thư mục runtime.
