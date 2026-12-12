"""Allowlisted runtime staging and audited clean Sell/Full ZIP packaging."""
from __future__ import annotations

import argparse
import dis
import hashlib
import json
import marshal
import os
from pathlib import Path
import re
import shutil
import zipfile

APP_NAME = "VideoProjectManager"
# Keep a separate reviewed inventory: the source manifest supplies hashes, but
# cannot authorize extra files (including private SDK state) for distribution.
SDK_FILES = tuple(json.loads(Path(__file__).with_name("sell_sdk_files.json").read_text(encoding="utf-8")))
CURRENT_SOURCE_FILES = tuple("current-source/" + name for name in (
    "DeviceRegister.kt", "LICENSE", "MobilePlayback.kt", "Signer.kt", "SIGNING_V5.md",
    "source-origin.json", "V5Constants.kt"))
RUNTIME_FILES = (
    "app-source.js", "playback-device.js", "playback-signature.js", "request-signal.js",
    "mobile-playback-v5.js", "playback-signature-v5.js", "current-playback.cjs",
    "signing-v5-current-envelope.json",
    "hgm-playback.cjs", "hgm-native-worker.cjs", "hgm-profile.js",
    "download-quality.js", "sm3.js", "worker.cjs", "source-manifest.json", "node.exe",
    "LICENSE", "NODE-LICENSE.txt", "NOTICE", "README.txt",
    "sdk-playback.cjs", "sdk_playback_helper.py",
) + SDK_FILES + CURRENT_SOURCE_FILES
EXCLUDED_MODULES = ()
REQUIRED_MODULES = (
    "main_sell", "main",
    "hongguo_daily", "hongguo_daily_ui", "hongguo_download_library",
    "hongguo_download_ui", "hongguo_download_queue", "hongguo_download_media",
    "hongguo_download_assets", "hongguo_bytevc2", "hongguo_missing", "av",
    "hongguo_source_update", "hongguo_source_runtime", "hongguo_source_update_ui",
)
CODEC_FILES = (
    "build-librempeg-source.sh", "capability-check.txt",
    "librempeg-cb1f8f3-x264-b35605a-win-x64-corresponding-source.tar.gz",
    "LIBREMPEG-COPYING.AGPLv3", "LIBREMPEG-COPYING.GPLv3", "LIBREMPEG-LICENSE.md",
    "LIBREMPEG-NOTICE.txt", "librempeg-videotoolbox-prototype.patch",
    "LIBREMPEG-X264-LICENSE.txt", "librempeg.exe", "NOTICE.txt",
    "NV-CODEC-HEADERS-LICENSE.txt", "prepare-nv-codec-headers.sh", "README.md",
    "RUNTIME-SHA256SUMS.txt", "tool-manifest.json", "UPSTREAM-SHA256SUMS.txt",
    "WINDOWS-GCC-LICENSE.txt", "WINDOWS-MINGW-LICENSE.txt",
)
MANIFEST_FILES = {"app-source.js", "playback-device.js", "playback-signature.js", "request-signal.js",
                  "mobile-playback-v5.js", "playback-signature-v5.js", "current-playback.cjs",
                  "signing-v5-current-envelope.json",
                  "hgm-playback.cjs", "hgm-native-worker.cjs", "hgm-profile.js",
                  "download-quality.js", "sm3.js", "LICENSE", "NOTICE", "worker.cjs",
                  "sdk-playback.cjs", "sdk_playback_helper.py", *SDK_FILES, *CURRENT_SOURCE_FILES}
PRIVATE_PARTS = {"data", "backups", "logs", "profiles", "profile", "browser-cache",
                 "search-browser-cache", "cookies", ".git", ".hongguo-cache", ".hongguo-state",
                 "source-updates", "__pycache__"}
PRIVATE_NAMES = {"settings.json", "config.json", "download-settings.json", "download-queue.json",
                 "download-library.marker", "login data", "local state", "preferences", "cookies", ".env"}

GUIDE = """VIDEO PROJECT MANAGER — HƯỚNG DẪN

Yêu cầu: Windows 10/11 64-bit. Chương trình gồm quản lý thư mục, tra cứu danh sách
phim và tab “Tải phim Hongguo”.

1. Giải nén toàn bộ thư mục VideoProjectManager vào nơi có quyền ghi,
   ví dụ D:\\VideoProjectManager. Giữ nguyên thư mục _internal bên cạnh EXE;
   không chỉ sao chép riêng EXE và không chạy EXE bên trong file ZIP.
2. Mở VideoProjectManager.exe. Tab “Folder trên máy”: chọn thư mục phim
   của chính bạn để xem danh sách, tìm tên, xem ảnh bìa, sao chép tên và mở folder.
3. Tab “Phim mới theo ngày”:
   • Chọn ngày / khoảng ngày, Hoạt hình hoặc Phim AI, thể loại và các bộ lọc
     cần dùng trước khi bấm “Quét từ ứng dụng Hongguo”. Chương trình ưu tiên
     phim mới, chỉ cập nhật chi tiết và chỉ số trong phạm vi bộ lọc đã chọn.
     Quét tiếp đến khi nguồn trả hết danh mục; kết quả hiện dần trong lúc quét.
     Nếu nguồn gặp lỗi hoặc chưa đọc hết, chương trình báo lượt quét chưa đầy đủ.
     Cần mạng; không cần mở app HG để dùng nguồn này. Với ngày cũ hơn 7 ngày,
     nguồn có thể không trả đủ các phim chưa từng được quét và lưu.
   • “Cập nhật bảng xếp hạng” quét riêng các bảng đã chọn. Bảng chưa hỗ trợ hoặc nguồn chưa
     đọc hết sẽ có thông báo; dữ liệu cũ được giữ để xem tiếp.
   • “Ẩn thể loại…” chọn các thể loại không muốn xem. Các bộ lọc được lưu.
   • Ô tìm tên / thể loại lọc danh sách đang xem. Bấm “Quét trên Hongguo” cạnh
     ô tìm hoặc nhấn Enter để tìm trực tiếp và mở popup kết quả Hongguo.
   • “Trên 80 tập” và “Lượt lưu trên 100” lọc theo số tập và số lượt lưu.
   • “Chỉ phim mới / có phần mới” giữ phim mới/phần 1 trong ngày/phạm vi đang
     xem và bộ theo dõi có thêm mùa/tập. Phim mới vẫn hiện sau khi tải hoặc
     cấp STT; phim tải có STT tự được theo dõi cho các mùa sau. Phần 2, 3, 10…
     chưa được nhận diện là cập nhật của bộ theo dõi sẽ được ẩn. Bỏ tick để
     xem lại toàn bộ danh sách.
   • Bảng “Phim mới theo ngày” có “Điểm đề xuất” và “Lưu/phút” cạnh tên phim,
     mặc định xếp điểm từ cao xuống thấp. Bấm tiêu đề cột để đổi thứ tự.
     Điểm đề xuất = tổng lượt lưu chia tuổi phim tính bằng phút tại lần đo.
     Ví dụ phim lên được 25 phút có 250 lượt lưu thì được 10 điểm. Có thể
     chấm điểm ngay từ lần đo đầu khi có giờ lên nguồn đã xác nhận, tuổi lúc
     đo lớn hơn 0 và số lượt lưu hợp lệ. Thiếu các số liệu này thì hiện “—”.
     Dấu ≈ cho biết số nguồn làm tròn. Điểm phản ánh trung bình lưu/phút từ
     lúc lên phim; chi tiết tách riêng mức tăng thực đo giữa các lần quét.
     Tìm kiếm, lọc thể loại, số tập hoặc lượt lưu chỉ lọc danh sách hiển thị,
     không thay đổi điểm. Tuổi phim dùng trong phép chia gắn với giờ đo;
     mở lại bảng không làm điểm tự giảm.
     “Δ Điểm” so với lần cập nhật chỉ số trước: số dương là tăng, số âm là giảm;
     bấm tiêu đề cột để xếp các bộ tăng nhiều nhất lên đầu. Cả hai mốc lấy từ
     lịch sử đo của chính phim, cùng nguồn và công thức. Chưa đủ hai mốc
     hợp lệ hoặc nguồn đặt lại số lượt lưu thì hiện “—”.
     Điểm hợp lệ được lưu trong DB. Khi chưa có điểm mới đủ dữ liệu, chương
     trình giữ điểm lần cuối, đánh dấu * và ghi giờ đo trong chi tiết; mở lại
     app hoặc quá 90 phút không làm mất điểm. Điểm cũ không phải số đo mới.
     Điểm theo công thức cũ được tách khỏi công thức lưu/phút hiện tại.
   • “Điểm Hongguo” và “Thích” hiển thị điểm đánh giá và lượt thích nguồn trả
     về, tách riêng với “Điểm đề xuất”. Bấm tiêu đề cột để sắp xếp. “Xem
     (nguồn app)” giữ số nguồn trả về, chưa xác minh là tổng lượt xem cả bộ.
     Khi nguồn thiếu chỉ số ở lần quét mới, app giữ số đã lưu; chưa từng có
     số thì hiện “—”, lượt thích bằng 0 vẫn hiện 0. Quét lại sau khi cập nhật
     để bổ sung các chỉ số trước đây chưa được lưu.
   • Ở “Xem”, chọn “Đề xuất nên làm” để xem toàn bộ phim cùng số liệu chi tiết.
     Theo dõi 48 giờ đầu và ghi rõ khi dùng điểm đã lưu hoặc dữ liệu đã cũ.
     Chỉ hiện phim của ngày / khoảng ngày chọn;
     danh sách không giới hạn 3 hay 20 phim. Lịch sử đo được giữ trong data.
     Chỉ số Hongguo giúp chọn phim để xem thử, không dự đoán lượt xem của kênh.
   • Chọn một phim rồi bấm “Theo dõi bộ này”, kể cả khi chưa tải phim,
     chưa gán kênh hoặc không có folder trên máy. Theo dõi được lưu cho cả bộ
     và các mùa sau. “Bỏ theo dõi bộ này” tắt cập nhật của cả bộ; chọn lại phim
     trong danh sách ngày rồi bấm “Theo dõi lại bộ này” để bật lại. Thao tác này
     giữ nguyên kênh, STT, thư mục và lịch sử tải.
   • “STT theo dõi…” ghi số tham chiếu riêng, ví dụ 908 hoặc 908.1; có thể để
     trống nếu không cần. Số này không cấp số thư mục tải. Cột STT ưu tiên số
     lượt tải đã có; nếu chưa có, hiện STT theo dõi của mùa đã chọn, còn mùa
     sau hiện “Bộ 908” khi nhận dạng được chắc chắn.
   • Mục “Phim theo dõi có cập nhật” đối chiếu mùa mới với bộ theo dõi thủ công,
     lịch sử tải và kênh đã gán, kể cả khi không còn folder trên máy.
     Thêm tập vẫn đối chiếu file thật.
     Mùa mới được tô vàng và báo kèm kênh khi quét; mỗi mùa chỉ báo một lần.
   • Giữ chương trình mở để “Tự quét mỗi 30 phút” hoạt động và nhận thông báo
     mùa mới. Quét tự động ưu tiên phim hôm nay theo bộ lọc đang chọn; đóng
     chương trình sẽ dừng các lượt quét tự động này. Muốn cập nhật chỉ số ngày
     cũ, chọn ngày đó rồi quét; không tự quét chỉ số toàn bộ kho phim cũ.
4. Nếu dùng riêng nút “Quét app HG”, người nhận cần tự cài app HG, tự đăng nhập
   và có quyền sử dụng hợp lệ. Chọn file EXE của HG rồi dùng nút mở HG trong
   chương trình. Đóng phiên HG cũ trước nếu chương trình báo chưa kết nối.
   Gói này không chứa app HG, tài khoản, phiên đăng nhập hay dữ liệu của người gửi.
5. Cột “Kênh” cho phép ghi nhận Truong, Cáo, Thùy, Phúc hoặc một tên tự nhập.
   Các mùa thuộc cùng họ phim dùng lại kênh đã lưu khi nhận dạng được chắc chắn.
6. Tab “Tải phim Hongguo”: tìm theo tên hoặc nhập link / mã phim, chọn phim
   trong popup rồi chọn thư mục lưu và phạm vi tập trên thẻ tải. Có thể tạm
   dừng, tiếp tục, xem chi tiết từng tập và thử tải lại tập lỗi / tập thiếu.
   Bản Sell chỉ cho phép tải các tập 1–3 của mỗi phim.
   Theo dõi trạng thái từng tập để biết kết quả tải; không đóng app khi đang tải.
   • “Luồng mỗi phim” cho phép chọn tối đa 10, tổng hàng đợi tối đa 20 lượt tải.
     Số luồng thực tế phụ thuộc số tập được phép tải, nguồn và bước kiểm tra video.
   • “Tự cập nhật mỗi 6 giờ” kiểm tra bộ lấy nguồn mới. Chỉ áp dụng bản tương thích
     đã vượt kiểm tra; các video đã có nguồn vẫn tải tiếp. Có thể bấm “Cập nhật
     nguồn” thủ công hoặc “Quay lại nguồn trước” khi đã có phiên bản trước đó.

Dữ liệu mới được tạo trong thư mục “data” bên cạnh EXE. Gói phát hành ban đầu
không chứa danh sách phim, cơ sở dữ liệu, cấu hình cá nhân, cookie hay lịch sử.
Khi cập nhật, đóng chương trình và sao lưu thư mục data trước; giữ data của bạn.
Nguồn bên ngoài có thể thay đổi hoặc tạm ngừng; xem thông báo trong chương trình.

Các giấy phép và thông báo của thành phần đi kèm nằm trong _internal,
trong đó hongguo_runtime giữ JavaScript, SDK, Python, LICENSE, NOTICE,
NODE-LICENSE.txt và thư mục sdk_licenses;
bytevc2_runtime giữ bộ chuyển video, mã nguồn tương ứng và các giấy phép đi kèm.
"""

FULL_GUIDE = GUIDE.replace("VIDEO PROJECT MANAGER — HƯỚNG DẪN",
                           "VIDEO PROJECT MANAGER FULL — HƯỚNG DẪN", 1).replace(
    "   Bản Sell chỉ cho phép tải các tập 1–3 của mỗi phim.\n",
    "   Bản Full cho phép tải toàn bộ phim hoặc phạm vi tập đã chọn.\n", 1)


def required_modules(edition="sell"):
    if edition not in ("sell", "full"):
        raise ValueError("Unsupported application edition")
    return tuple("main_full" if edition == "full" and name == "main_sell" else name
                 for name in REQUIRED_MODULES)


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _linked(path):
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _runtime_file(source, name):
    # Reject Windows aliases, absolute paths, traversal and linked ancestors.
    if (not isinstance(name, str) or not name or "\\" in name or ":" in name
            or any(part in ("", ".", "..") or part.endswith((".", " ")) for part in name.split("/"))):
        raise ValueError("Unsafe runtime file name")
    path = source / name
    if (not path.is_file() or any(_linked(part) for part in (path, *path.parents)
                                if part == source or source in part.parents)):
        raise ValueError("Missing or linked runtime file: " + name)
    return path


def runtime_fingerprints(source):
    source = Path(source)
    if _linked(source) or not source.is_dir():
        raise ValueError("Missing or linked runtime folder")
    if len(RUNTIME_FILES) != len(set(RUNTIME_FILES)):
        raise ValueError("Duplicate runtime inventory entry")
    manifest = json.loads(_runtime_file(source, "source-manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, list) or not manifest:
        raise ValueError("Invalid source manifest")
    seen = set()
    for entry in manifest:
        name = entry.get("file") if isinstance(entry, dict) else None
        if not isinstance(name, str) or name not in MANIFEST_FILES or name in seen:
            raise ValueError("Unexpected or duplicate runtime source manifest entry")
        seen.add(name)
    if seen != MANIFEST_FILES:
        raise ValueError("Source manifest does not cover every reviewed vendor module/license")
    for entry in manifest:
        name = entry["file"]
        path = _runtime_file(source, name)
        if sha256(path) != entry["sha256"].lower():
            raise ValueError("Runtime source hash mismatch: " + name)
        if path.stat().st_size != entry["bytes"]:
            raise ValueError("Runtime source size mismatch: " + name)
    fingerprints = {}
    for name in RUNTIME_FILES:
        path = _runtime_file(source, name)
        fingerprints[name] = sha256(path)
    return fingerprints


def prepare_runtime(source, destination):
    source, destination = Path(source), Path(destination)
    if destination.exists():
        raise FileExistsError("Runtime stage already exists; choose a fresh build directory")
    fingerprints = runtime_fingerprints(source)
    destination.mkdir(parents=True, exist_ok=False)
    for name in RUNTIME_FILES:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, target)
        if sha256(target) != fingerprints[name]:
            raise ValueError("Runtime changed while copying: " + name)
    return fingerprints


def codec_fingerprints(source):
    source = Path(source)
    if _linked(source) or not source.is_dir():
        raise ValueError("Missing or linked codec runtime folder")
    checksum_path = source / "RUNTIME-SHA256SUMS.txt"
    if _linked(checksum_path) or not checksum_path.is_file():
        raise ValueError("Missing or linked codec checksum file")
    entries = {}
    for line in checksum_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-fA-F]{64})  (.+)", line)
        if not match or match[2] not in CODEC_FILES or match[2] in entries:
            raise ValueError("Unexpected or duplicate codec checksum entry")
        entries[match[2]] = match[1].lower()
    if set(entries) != set(CODEC_FILES) - {"RUNTIME-SHA256SUMS.txt"}:
        raise ValueError("Codec checksums do not cover every runtime/license/source file")
    fingerprints = {}
    for name in CODEC_FILES:
        path = source / name
        if _linked(path) or not path.is_file():
            raise ValueError("Missing or linked codec file: " + name)
        fingerprint = fingerprints[name] = sha256(path)
        if name in entries and fingerprint != entries[name]:
            raise ValueError("Codec hash mismatch: " + name)
    manifest = json.loads((source / "tool-manifest.json").read_text(encoding="utf-8"))
    if (manifest.get("executable") != "librempeg.exe"
            or manifest.get("sha256") != fingerprints["librempeg.exe"]
            or manifest.get("size") != (source / "librempeg.exe").stat().st_size
            or manifest.get("corresponding_source") not in CODEC_FILES
            or manifest.get("corresponding_source_sha256") != fingerprints.get(manifest.get("corresponding_source"))):
        raise ValueError("Codec manifest does not match its executable and corresponding source")
    return fingerprints


def prepare_codec(source, destination):
    source, destination = Path(source), Path(destination)
    if destination.exists():
        raise FileExistsError("Codec stage already exists; choose a fresh build directory")
    fingerprints = codec_fingerprints(source)
    destination.mkdir(parents=True, exist_ok=False)
    for name in CODEC_FILES:
        target = destination / name
        shutil.copyfile(source / name, target)
        if sha256(target) != fingerprints[name]:
            raise ValueError("Codec runtime changed while copying: " + name)
    return fingerprints


def audit_tree(app):
    if _linked(Path(app)):
        raise ValueError("Application folder must not be a link")
    app = Path(app).resolve()
    if app.name != APP_NAME or not (app / (APP_NAME + ".exe")).is_file():
        raise ValueError("Not a Sell build folder")
    files = []
    for folder, directories, names in os.walk(app, followlinks=False):
        for name in (*directories, *names):
            path = Path(folder) / name
            relative = path.relative_to(app)
            lower = tuple(part.lower() for part in relative.parts)
            if _linked(path):
                raise ValueError("Linked path in release: " + relative.as_posix())
            if (PRIVATE_PARTS.intersection(lower) or name.lower() in PRIVATE_NAMES
                    or name.lower().endswith((".sqlite", ".sqlite3", ".sqlite-wal", ".sqlite3-wal",
                                              ".sqlite3-shm", ".db", ".log", ".bak", ".backup", ".pyc"))):
                raise ValueError("Personal/state file in release: " + relative.as_posix())
        for name in names:
            path = Path(folder) / name
            files.append({"path": path.relative_to(app).as_posix(), "bytes": path.stat().st_size,
                          "sha256": sha256(path)})
    runtime = app / "_internal/hongguo_runtime"
    actual = {p.relative_to(runtime).as_posix() for p in runtime.rglob("*")} if runtime.is_dir() else set()
    expected = set(RUNTIME_FILES)
    expected.update(parent.as_posix() for name in RUNTIME_FILES for parent in Path(name).parents
                    if parent != Path("."))
    if actual != expected:
        raise ValueError("Packaged runtime differs from the explicit allowlist")
    runtime_fingerprints(runtime)
    codec = app / "_internal/bytevc2_runtime"
    actual = {p.name for p in codec.iterdir()} if codec.is_dir() else set()
    if actual != set(CODEC_FILES):
        raise ValueError("Packaged codec runtime differs from the explicit allowlist")
    codec_fingerprints(codec)
    av = app / "_internal/av"
    av_libs = app / "_internal/av.libs"
    if not any(av.glob("_core*.pyd")) or not any(av_libs.glob("avcodec*.dll")):
        raise ValueError("Packaged PyAV media runtime is missing")
    return sorted(files, key=lambda row: row["path"])


def compiled_modules(executable, edition="sell"):
    required = required_modules(edition)
    from PyInstaller.archive.readers import CArchiveReader
    reader = CArchiveReader(str(executable))
    modules = set(reader.toc)
    archives = [name for name, value in reader.toc.items() if value[-1] == "z"]
    if not archives:
        raise ValueError("No compiled Python module archive found")
    for name in archives:
        modules.update(reader.open_embedded_archive(name).toc)
    for name in modules:
        if any(name == excluded or name.startswith(excluded + ".") for excluded in EXCLUDED_MODULES):
            raise ValueError("Excluded downloader module is still bundled: " + name)
    missing = sorted(set(required) - modules)
    if missing:
        raise ValueError("Required application modules are missing: " + ", ".join(missing))
    entry_name = "main_full" if edition == "full" else "main_sell"
    if entry_name not in reader.toc or reader.toc[entry_name][-1] != "s":
        raise ValueError("Required application entry point is missing")
    if edition == "full" and "main_sell" in reader.toc and reader.toc["main_sell"][-1] == "s":
        raise ValueError("Full archive contains a Sell application entry point")
    entry = marshal.loads(reader.extract(entry_name))
    instructions = list(dis.get_instructions(entry))
    if edition == "full":
        main_loads = sum(item.opname == "LOAD_NAME" and item.argval == "main" for item in instructions)
        full_call = main_loads == 1 and any(
            first.opname == "LOAD_NAME" and first.argval == "main"
            and second.opname == third.opname == "LOAD_CONST"
            and fourth.opname == "KW_NAMES"
            and entry.co_consts[fourth.arg] in (("downloads_enabled", "sell_mode"), ("sell_mode", "downloads_enabled"))
            and dict(zip(entry.co_consts[fourth.arg], (second.argval, third.argval))).get("downloads_enabled") is True
            and dict(zip(entry.co_consts[fourth.arg], (second.argval, third.argval))).get("sell_mode") is False
            and fifth.opname == "CALL" and fifth.arg == 2
            for first, second, third, fourth, fifth in zip(
                instructions, instructions[1:], instructions[2:], instructions[3:], instructions[4:])
        )
        if not full_call:
            raise ValueError("Full entry point does not select the required application mode")
        return sorted(modules)
    sell_call = any(
        first.opname == "LOAD_NAME" and first.argval == "main"
        and second.opname == "LOAD_CONST" and second.argval is True
        and third.opname == "KW_NAMES" and entry.co_consts[third.arg] == ("sell_mode",)
        and fourth.opname == "CALL" and fourth.arg == 1
        for first, second, third, fourth in zip(instructions, instructions[1:], instructions[2:], instructions[3:])
    )
    if not sell_call:
        raise ValueError("Sell entry point does not select the required application mode")
    return sorted(modules)


def package_release(app, destination, report_path, edition="sell"):
    required = required_modules(edition)
    guide_text = FULL_GUIDE if edition == "full" else GUIDE
    if _linked(Path(app)):
        raise ValueError("Application folder must not be a link")
    app, destination, report_path = Path(app).resolve(), Path(destination).resolve(), Path(report_path).resolve()
    if app.name != APP_NAME or not (app / (APP_NAME + ".exe")).is_file():
        raise ValueError("Not a Sell build folder")
    if destination.exists() or report_path.exists():
        raise FileExistsError("Release or audit report already exists; never overwrite a release")
    if app in destination.parents or app in report_path.parents:
        raise ValueError("Release and audit outputs must be outside the application folder")
    guide = app / "HUONG_DAN.txt"
    if guide.exists() and guide.read_text(encoding="utf-8") != guide_text:
        raise ValueError("Unexpected existing release guide")
    if not guide.exists():
        with guide.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(guide_text)
    files = audit_tree(app)
    modules = compiled_modules(app / (APP_NAME + ".exe"), edition=edition)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".partial")
    with zipfile.ZipFile(temporary, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for row in files:
            archive.write(app / row["path"], APP_NAME + "/" + row["path"])
    with zipfile.ZipFile(temporary) as archive:
        expected = [APP_NAME + "/" + row["path"] for row in files]
        if archive.namelist() != expected or archive.testzip() is not None:
            raise ValueError("ZIP listing or CRC verification failed")
        if any("\\" in name or ".." in name.split("/") or name.startswith("/") for name in archive.namelist()):
            raise ValueError("Unsafe ZIP member name")
    if destination.exists():
        raise FileExistsError("Release appeared during packaging; not overwriting it")
    temporary.rename(destination)
    report = {"application": APP_NAME, "edition": edition, "max_episode_number": None if edition == "full" else 3,
              "zip": destination.name, "sha256": sha256(destination),
              "zip_bytes": destination.stat().st_size, "file_count": len(files),
              "uncompressed_bytes": sum(row["bytes"] for row in files),
              "excluded_modules": list(EXCLUDED_MODULES), "compiled_modules": modules,
              "required_modules": list(required), "codec_allowlist": list(CODEC_FILES),
              "runtime_allowlist": list(RUNTIME_FILES), "personal_data_found": False,
              "zip_crc_verified": True, "files": files}
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    return {key: report[key] for key in ("zip", "sha256", "zip_bytes", "file_count", "uncompressed_bytes",
                                        "edition", "max_episode_number")}


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    runtime = commands.add_parser("prepare-runtime")
    runtime.add_argument("source", type=Path)
    runtime.add_argument("destination", type=Path)
    codec = commands.add_parser("prepare-codec")
    codec.add_argument("source", type=Path)
    codec.add_argument("destination", type=Path)
    package = commands.add_parser("package")
    package.add_argument("app", type=Path)
    package.add_argument("destination", type=Path)
    package.add_argument("report", type=Path)
    package.add_argument("--edition", choices=("sell", "full"), default="sell")
    args = parser.parse_args()
    if args.command == "prepare-runtime":
        result = prepare_runtime(args.source, args.destination)
    elif args.command == "prepare-codec":
        result = prepare_codec(args.source, args.destination)
    else:
        result = package_release(args.app, args.destination, args.report, edition=args.edition)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
