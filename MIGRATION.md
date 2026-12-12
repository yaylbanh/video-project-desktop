# Chuyển VideoProjectManager sang máy Windows khác

Source: <https://github.com/yaylbanh/video-project-desktop> (`main`).

DB và bản Full có sẵn runtime được lưu trong Releases của repo **riêng tư**:
<https://github.com/yaylbanh/video-project-desktop-data/releases>.
Đăng nhập tài khoản GitHub có quyền truy cập repo này để tải.
DB không nằm trong Git của repo source công khai.

## Dùng ngay bản Full

1. Tải file `VideoProjectManager-Full-*.zip` và `VideoProjectManager-Data-*.zip`
   trong cùng release chuyển máy. Đối chiếu SHA256 với thông tin release.
2. Giải nén bản Full vào thư mục mới. Giữ nguyên toàn bộ thư mục và runtime
   đi cùng `VideoProjectManager.exe`.
3. Khi ứng dụng chưa chạy, giải nén gói DB ra thư mục tạm và đọc hướng dẫn
   TXT cùng manifest trong gói. Đặt thư mục `data` cạnh EXE.
   Nếu nơi đích đã có dữ liệu, sao lưu toàn bộ dữ liệu đích trước khi khôi phục;
   không trộn DB cũ/mới và không ghi đè khi app đang chạy.
4. Mở EXE, kiểm tra danh sách phim, theo dõi, số thứ tự và lịch sử tải.
   Chọn lại thư mục thư viện và thư mục tải nếu ổ đĩa trên máy mới khác máy cũ.
   Chưa tiếp tục hàng đợi tải cho đến khi xác nhận các đường dẫn này.

## Checkout và chạy source

```powershell
git clone https://github.com/yaylbanh/video-project-desktop.git
Set-Location video-project-desktop
git switch main
git pull --ff-only
```

Đọc `SOURCE_SETUP.md` để chuẩn bị Python 3.12 64-bit, dependency và Node.js.
Để dùng runtime đã đóng gói, có thể lấy `node.exe` và toàn bộ `sdk_helper`
từ `_internal/hongguo_runtime` của bản Full tương ứng, đặt vào
`hongguo_runtime` của checkout; giữ nguyên byte các file runtime đã theo dõi
trong Git. Sau đó chạy `python main.py` hoặc `run_app.bat`.

Trong checkout mới không có bản portable trong `dist`, khôi phục DB vào
`<repo>/data`. Nếu `dist/VideoProjectManagerPortable` có cả
`VideoProjectManagerPortable.exe` và `data/hongguo/hongguo.sqlite3`, source
sẽ ưu tiên dữ liệu của bản portable đó; kiểm tra `app_paths.py` trước khi
khôi phục để tránh đặt dữ liệu vào nhầm chỗ.

Gói DB giữ dữ liệu ứng dụng, không kèm các video đã tải hay thư mục cache
tải dở ở bên ngoài app. Cần chép các thư mục media riêng nếu muốn tiếp tục
làm việc với file cũ. `.env`, cookie và phiên đăng nhập không được đưa vào
gói chuyển máy; thiết lập lại trên máy mới nếu tính năng đang dùng cần chúng.
