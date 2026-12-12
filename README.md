# Video Project Desktop

Ứng dụng Windows quản lý folder phim, xem ảnh và theo dõi cập nhật trên Hongguo.

Clone từ GitHub: xem [hướng dẫn chuẩn bị source và runtime](SOURCE_SETUP.md).

## Tải phim từ danh sách đã quét

Bản sửa **03/12/2026** dùng giao thức một tập và chữ ký hiện tại từ [hongguoTV b993185](https://github.com/N3urda/hongguoTV/commit/b993185f39c53ea99147f11b066e4ef3a7387ce1). Đây là bản sửa cho trường hợp API cũ trả HTTP 200 rỗng dù app chính thức vẫn xem được. Các tập dùng chung một phiên, giữ giới hạn yêu cầu, hỗ trợ dừng và tuân thủ thời gian chờ máy chủ. Chất lượng vẫn ưu tiên 1080p, nếu nguồn không có thì giữ độ phân giải gốc cao nhất được xác nhận; không nâng độ phân giải. Bộ SDK cũ được giữ để kiểm tra cập nhật riêng, không dùng kết quả giao thức mới để đánh dấu một bản SDK lỗi là hợp lệ.

Chỉ một cửa sổ ứng dụng được dùng chung một thư mục dữ liệu. Mở thêm bản nguồn hoặc bản portable sẽ báo dùng cửa sổ đã mở, tránh một bản cũ ghi đè hàng đợi của bản khác khi đóng. Lượt quét theo lịch vẫn hoạt động độc lập.

Trong **Phim mới theo ngày** hoặc **Bảng xếp hạng**, giữ Ctrl/Shift để chọn nhiều phim rồi bấm nút tải dưới ảnh bìa. Tab **Tải phim Hongguo** đọc lại số tập và thêm thẻ cho từng phim để chọn tải toàn bộ hoặc một khoảng tập. Chọn thư mục lưu rồi bấm **Tải phim** trên thẻ. Cũng có thể dán nguyên lời chia sẻ từ app Hongguo hoặc nhập mã phim, rồi bấm **Thêm phim từ link**.

Thẻ tải hiện tốc độ mạng, số luồng và giai đoạn lấy nguồn / tải dữ liệu / kiểm tra video. Thời gian còn lại chỉ hiện khi biết kích thước phần còn lại và có tốc độ đo được. **Tạm dừng phim / Tiếp tục phim** chỉ áp dụng cho một bộ; **Ưu tiên phim** cấp thêm lượt nhưng các bộ khác vẫn được tải. Tạm dừng riêng được lưu qua lần mở app sau. Tìm theo tên/mã và lọc trạng thái ở hàng đợi; **Ẩn phim hoàn tất** giữ lịch sử, không xóa file. Thẻ hoàn tất mặc định thu gọn, có thể mở rộng lại.

Phim đã có đúng mùa trong thư viện có thêm nút **Tải tập thiếu / Tải tập mới**. App đọc lại danh mục và số tập có file, rồi xếp phần còn thiếu vào đúng thư mục hiện có (kể cả thư mục tập con được nhận diện). Các video có sẵn được giữ nguyên, không được coi là đã xác minh chỉ dựa trên tên. Với phim cũ đã gộp/xử lý, chỉ lấy mốc tập ghi trong `简介.txt` để tải phần mới phía sau và ghi rõ chưa xác minh từng tập cũ. Các thư mục có mã phim không khớp hoặc nhiều bản con không rõ ràng sẽ được báo để kiểm tra.

Tên bảng xếp hạng và thể loại có chú thích tiếng Việt. Bộ lọc **Thể loại** chọn nhãn cụ thể; ô tìm chấp nhận cả tiếng Việt có hoặc không dấu, ví dụ `tiên hiệp` / `tien hiep`, đồng thời vẫn tìm được tên Trung gốc.

Trong **Phim mới theo ngày**, bấm **Ẩn thể loại…** để mở bảng **Thể loại không muốn xem**, tick các thể loại cần ẩn rồi bấm **Áp dụng**. Phim có bất kỳ thể loại nào đã tick sẽ bị ẩn trong các danh sách của tab; bỏ tick để hiện lại. Lựa chọn được nhớ qua lần mở app sau, không xóa phim hoặc thay đổi các lượt tải.

Tick **Chỉ phim mới / có phần mới** để hiện phim mới/phần 1 (hoặc tên không ghi phần tiếp theo) trong ngày/phạm vi đang xem, cùng các bộ theo dõi có thêm mùa hoặc tập mới. Phim mới vẫn hiện sau khi tải, cấp STT, gán kênh hoặc theo dõi; trạng thái đã tải không làm mất tính “phim mới”. Phim tải có STT tự được ghi nhận theo dõi cho các mùa sau. Phần 2, 3, 10… chưa được nhận diện là cập nhật của bộ theo dõi sẽ được ẩn, kể cả tên ghi kiểu `3季` hoặc có tên chương phía sau số phần. Bỏ theo dõi chỉ tắt phần cập nhật, không ẩn phim mới/phần 1. Nút kết hợp với bộ lọc ngày, thể loại và BXH; bỏ tick để xem lại toàn bộ, lựa chọn được nhớ khi mở app lại. Danh sách loại trừ vẫn hiện đầy đủ để có thể bỏ loại trừ.

**Tìm phim để tải** tìm theo tên trực tiếp trên nguồn app Hongguo, kể cả phim chưa xuất hiện trong danh sách quét ké. Kết quả có ảnh bìa bên cạnh tên, số tập và loại phim; giữ Ctrl để chọn nhiều bộ. Không cần mở HG để tìm.

Trong **Phim mới theo ngày**, gõ vào ô **Tìm tên / thể loại** để lọc lưới hiện tại. Bấm **Quét trên Hongguo** ngay cạnh ô tìm hoặc nhấn **Enter** để chuyển tên đã nhập sang tab tải và mở cùng popup kết quả **Tìm phim Hongguo**. Nếu ô đang trống, app đưa tới ô nhập tên trong tab tải.

Hàng đợi hiển thị mỗi bộ một thẻ, có ảnh bìa, số tập và tiến độ riêng. Dán link để đọc số tập, chọn **Tất cả** hoặc **Từ tập… đến tập…**, rồi thêm vào hàng đợi. **Nhiều bộ tải cùng lúc**, tối đa **10 lượt mỗi phim**, mặc định 10; toàn hàng đợi giới hạn **20 lượt**. Khi có nhiều phim hơn, các phim chia lượt công bằng trong giới hạn này. Tập đang chờ thử lại nhường lượt cho các tập và phim khác; lỗi chung của nguồn vẫn tuân theo thời gian chờ máy chủ. **Tải lại tập thiếu** đối chiếu file thực tế với các tập đã chọn, chỉ tải phần chưa hoàn tất. File hoàn tất phải có thông tin đúng nguồn và dấu kiểm tra khớp mới được bỏ qua; file bên ngoài hoặc đã bị sửa được giữ nguyên.

Lượt tải mới mặc định lưu `D:\Download\800.1 <Tên phim>`: bộ mới được cấp số chính tăng dần từ **800**, các mùa cùng bộ giữ số chính, ví dụ `800.1`, `800.2`. Tạo lượt tải mới cho cùng mùa dùng `800.1-2`, `800.1-3`…; lần đầu không có `-1`. Tạm dừng, tiếp tục và **Tải lại tập thiếu** của một lượt vẫn dùng đúng thư mục đã cấp. Số của các phim cũ đã nhập thư viện được giữ trong DB, nên mùa mới của bộ cũ dùng lại số đó. Bên trong gồm `01.mp4`, `02.mp4`… cùng `cover.jpg` và `简介.txt` (giới thiệu tiếng Trung từ nguồn). Hàng đợi được lưu để mở lại; sau khi khởi động lại, bấm **Bắt đầu** để tiếp tục. Các tập tải dở được giữ trong `.hongguo-cache`.

Cột **Remark** trong danh sách phim mới/bảng xếp hạng và kết quả tìm tải hiển thị số thứ tự cùng lịch sử tải đã xác minh. Lịch sử được giữ khi xóa thẻ tải hoặc chuyển video sang chỗ khác; tải từng khoảng ở nhiều lượt được cộng theo mã tập, không đếm trùng. Phim cũ nhập từ thư viện hiển thị **Có trên máy · STT …**, vì thông tin giới thiệu không chứng minh từng video đã được kiểm tra. Lưu cả `data/hongguo/download-library.sqlite3` và `download-library.marker` khi sao lưu; thiếu hoặc sai DB sẽ báo lỗi, không tự cấp lại từ 800.

Các file `.download.json` và `.download.lock` được giữ trong lúc tải. Khi tải đủ các tập đã chọn, app chuyển thông tin xác minh và mã bộ phim vào `data/hongguo/download-state` của app, rồi dọn khóa đã nhả và thư mục cache rỗng. Bước dọn chạy tối đa 4 tác vụ đồng thời dùng chung giữa các bộ để giảm thời gian chờ trên thư mục mạng, có trạng thái và tiến độ riêng. Thư mục phim giữ video, ảnh bìa và mô tả; app vẫn nhận biết tập đã xong khi mở lại. File đang dùng, cache tải dở hoặc dữ liệu chưa xác minh được giữ nguyên.

Nguồn ByteVC2 được chuyển thành H.264 MP4 bằng bộ Librempeg đi kèm, giữ nguyên độ phân giải và âm thanh; H.264/HEVC tiếp tục ghép lại không mã hóa lại. App hiện riêng trạng thái chờ/chuyển định dạng, giới hạn 1–4 lượt chuyển cùng lúc theo CPU, hỗ trợ tạm dừng và chỉ đánh dấu hoàn tất sau khi kiểm tra video, thời lượng và kích thước. Cache phân biệt codec/phiên bản nguồn để tránh thử lại nhầm bản cũ. `bytevc2_runtime` chứa bộ giải mã từ [hongguo-drama v7.0](https://github.com/jackotom/hongguo-drama/releases/tag/v7.0), manifest SHA256, giấy phép AGPL/GPL/x264 và đầy đủ mã nguồn tương ứng.

Video lấy từ nguồn phát của app, chọn chất lượng cao nhất nguồn có (hiển thị riêng từng tập). Không dùng đoạn xem thử của trang chia sẻ. File MP4 được giữ nguyên hình/tiếng, kiểm tra phát được rồi mới đánh dấu hoàn tất; mỗi bộ có thư mục riêng, mỗi tập một file. Có **Dừng**, tải tiếp phần dở và bỏ qua file đã tải đúng nguồn. Tập lỗi giữ trạng thái lỗi; có thể chọn lại để tải tiếp. Không đánh dấu đã tải cả bộ khi còn tập chưa xong.

Khi Hongguo tạm thời không cấp phiên phát hoặc lỗi kết nối, hàng đợi vẫn hoạt động và tự thử lại sau 15, 30 rồi 60 giây; nếu máy chủ yêu cầu chờ lâu hơn thì tuân theo thời gian đó. Các video đã có nguồn vẫn tải tiếp trong giới hạn đã chọn; nguồn phát được lấy theo nhóm trong cùng một phiên để cấp cho nhiều lượt tải. Số luồng hiển thị là số tập đang truyền dữ liệu thực tế, có thể thấp hơn mức đặt khi đang lấy nguồn, kiểm tra file hoặc sắp tải xong. Lỗi nguồn chung không còn khiến hàng trăm tập bị đánh dấu thất bại; có thể tạm dừng hoặc đóng app trong lúc chờ. Lỗi riêng từng tập được thử tối đa 3 lần trước khi chuyển sang tập kế tiếp.

Nguồn bên ngoài có thể giới hạn hoặc thay đổi; đọc đủ mã tập không có nghĩa tất cả video đã được kiểm tra trước. Bản ngày 10/11/2026 đã kiểm tra nguồn app của bộ `7704985117638265918` (695 tập), gồm các tập 1, 12, 350 và 695. Bộ đọc nguồn dùng các module GPL-3.0 của [hongguo-drama](https://github.com/jackotom/hongguo-drama), kèm mã nguồn, LICENSE, NOTICE và dấu kiểm tra tại `hongguo_runtime`. Bản portable đi kèm Node.js và PyAV, không cần cài thêm.

Bản 16/11/2026 bổ sung đường dự phòng Android v5 từ [N3urda/hongguoTV](https://github.com/N3urda/hongguoTV/commit/52f8045e0f65d3bfde4b035352ca7b32b8154f02). Khi yêu cầu nguồn hiện tại trả HTTP 200 rỗng và không yêu cầu chờ, app thử đúng một lần qua giao thức mới, dùng chung phiên và thời hạn lấy nguồn. Video vẫn phải khớp mã tập, chất lượng, kích thước và được kiểm tra sau tải trước khi tính hoàn tất.

Bản sửa 25/11/2026 dùng phiên SDK có bước khởi tạo SDI theo nguồn đã cố định của hongguo-drama v8.3. Phiên được dùng lại cho các tập tiếp theo; không cần mở HG. Lần khởi tạo đầu có thời hạn tối đa 120 giây, các tập sau 45 giây, và vẫn dừng được khi tạm dừng hàng đợi. Từ chối của nguồn hoặc yêu cầu chờ được giữ nguyên. Đã kiểm chứng tải và giải mã toàn bộ tập 1 của bộ `7710253364373638169` thành MP4 1080p, đồng thời lấy được nguồn tập 1 bộ `7710579065828166718` bằng cùng phiên. Kiểm tra đúng mã tập, độ phân giải và file hoàn tất được giữ nguyên; kết quả thử này không thay thế việc xác minh từng tập còn lại khi tải.

Trong tab tải, **Cập nhật nguồn** kiểm tra bản phát hành chính thức của bộ SDK. App tải gói nguồn, kiểm tra mã băm do nhà phát hành công bố, thử khả năng chạy và thử lấy nguồn một tập trong hàng đợi trước khi áp dụng. Bản đang dùng được giữ lại để **Quay lại nguồn trước**. Thay đổi áp dụng từ lượt lấy nguồn tiếp theo; các video đang tải và dữ liệu hàng đợi được giữ nguyên.

**Tự cập nhật mỗi 6 giờ** được bật mặc định. Khi có phim trong hàng đợi, app kiểm tra định kỳ và áp dụng bản tương thích đã thử thành công. Không có bản mới thì báo đang dùng bản mới nhất; nếu SDK mới cần thư viện hoặc giao diện lập trình chưa hỗ trợ, app giữ bản đang dùng và báo cần cập nhật ứng dụng. Cơ chế này nhận các bản sửa đã phát hành, không tự tạo cách lấy nguồn mới khi chưa có bản sửa tương thích. Sau khi quay lại bản trước, tự cập nhật không tự cài lại bản vừa bị bỏ; nút cập nhật thủ công cho phép thử lại.

## Ba mục chính

Lượt quét trong giao diện không tự dừng sau 10 phút hoặc một số trang cố định. App đọc tiếp tới khi nguồn báo hết danh mục, đồng thời hiển thị phim phù hợp theo từng trang. Lỗi kết nối tạm thời được thử lại trên cùng trang; người dùng vẫn có thể dừng quét. Nguồn yêu cầu chờ hoặc dữ liệu không hợp lệ sẽ được báo rõ, không coi phần chưa đọc là đã hoàn tất.

Chỉ số được gắn với thời điểm đọc từng phim, kể cả khi lượt quét kéo dài. Điểm được tính tiếp trong nền theo các số đo đó, nên thời gian quét không bị cộng nhầm vào tuổi phim tại lúc lấy số liệu.

Để giảm các yêu cầu lặp, thể loại đã xác minh của phim bị lọc được nhớ tối đa hai giờ (tối đa 5.000 mục). Bộ nhớ này chỉ giúp bỏ qua thể loại đang ẩn khi thẻ nguồn, loại và ngày còn khớp; đổi thẻ hoặc hết hạn sẽ kiểm tra lại. Không dùng bộ nhớ này thay cho điểm, số tập hay lượt lưu mới, và không đưa phim bị lọc vào danh sách chính.

Trong **Phim mới theo ngày**, nút **Quét từ ứng dụng Hongguo** gọi danh mục trực tiếp, không cần mở HG. Quét theo ngày chỉ lấy loại phim đang tick và ngày/khoảng ngày đang chọn; không đọc bảng xếp hạng trừ khi chọn chế độ hoặc nút bảng xếp hạng. Các bộ lọc tên, thể loại, thể loại ẩn và ngưỡng tập/lượt lưu cũng giới hạn phần lấy chi tiết. Nếu thẻ danh mục chưa đủ thông tin để biết có khớp hay không, app xác minh chi tiết trước khi quyết định. Ngày phát hành đã xác nhận được lưu để dùng lại; chỉ phim mới gặp trong danh sách gần đây cần hỏi chi tiết, không truy vấn lại toàn bộ thư viện trên máy. Số tập nguồn của các phim trong phạm vi quét vẫn được đối chiếu với máy. **Quét từ ứng dụng Hongguo** ưu tiên tìm và hiển thị phim mới theo từng trang, rồi mới làm mới chỉ số của phim đã lưu trong đúng ngày/khoảng ngày đang chọn. Chọn ngày 25/11 thì không hỏi lại chỉ số phim ngày 23–24/11; muốn cập nhật ngày cũ, chọn ngày đó rồi quét. **Tự quét mỗi 30 phút** chỉ lấy phim của hôm nay, không tự mở rộng về 48 giờ trước. Bảng xếp hạng được cập nhật riêng khi chọn mục hoặc nút bảng xếp hạng, theo loại phim đang tick. Nút **Quét app HG** vẫn dùng được khi muốn đọc ké. Dữ liệu và lịch sử cũ được giữ. Nguồn chưa đọc hết, bảng chưa hỗ trợ hoặc phim chưa rõ ngày đều có thông báo được lưu qua lần mở app sau; ngày quét không được dùng làm ngày phát hành.

Trong bảng **Phim mới theo ngày**, **Điểm đề xuất = tổng lượt lưu ÷ tuổi phim tính bằng phút tại thời điểm đo**. Ví dụ phim lên được 30 phút có 300 lượt lưu thì được 10 điểm. Chỉ cần có giờ lên nguồn đã xác nhận, tuổi lúc đo lớn hơn 0 và lượt lưu hợp lệ; phim có thể có điểm ngay từ lần đo đầu, không cần đủ phim đối chiếu. **Δ Điểm** là điểm lần này trừ điểm lần trước, chỉ hiện khi có hai số đo hợp lệ của chính phim, cùng nguồn và công thức; nguồn đặt lại số lượt lưu thì để trống. Điểm phản ánh trung bình lưu/phút từ lúc lên phim, không phải mức tăng giữa hai lần quét. Chi tiết giữ riêng mức tăng thực đo và đánh dấu điểm sơ bộ khi lịch sử còn ngắn. Tuổi dùng trong phép chia gắn với giờ đo; mở lại bảng không làm điểm tự giảm. App giữ các số đo trong 48 giờ đầu để tính điểm lịch sử và ghi rõ khi dùng điểm đã lưu hoặc dữ liệu đã cũ; việc lấy số liệu mới chỉ chạy trong ngày/khoảng ngày đang quét. Điểm của công thức cũ được tách khỏi công thức mới.

**Điểm Hongguo** nhận cả điểm dạng số và chuỗi số nguồn trả về, ví dụ `"8.4"`. Cột **Thích** hiển thị lượt thích lấy từ trang chi tiết Hongguo; có thể bấm tiêu đề cột để sắp xếp. Hai chỉ số này cũng có trong khung chi tiết và tách riêng với **Điểm đề xuất** tính bằng lưu/phút. Cột **Xem (nguồn app)** giữ số nguồn trả về, chưa xác minh đó là tổng lượt xem của cả bộ; không dùng độ hot thay cho lượt xem. Khi nguồn thiếu chỉ số ở lần quét mới, app giữ số đã lưu; chưa từng có số thì hiển thị `—`, còn số 0 được giữ là 0. Mở bản mới và quét lại để bổ sung các chỉ số trước đây chưa được lưu.

Mục **Phim trên máy có cập nhật** phân biệt **Mùa mới** với **Thêm tập** của đúng mùa đã có. Số tập trên máy ưu tiên các file video được đánh số riêng; với thư mục phim đã ghép/xử lý, dùng số tập ghi trong `简介.txt` và hiển thị **máy ghi nhận**. Không cộng trùng nhiều bản của cùng một mùa. Đánh dấu đã xem chỉ ẩn mức số tập hiện tại; khi nguồn tăng tập thì thông báo xuất hiện lại.

- **Folder trên máy:** chọn folder gốc, tìm tên, copy tên, mở folder, xem và phóng to ảnh. Giữ **Ctrl** để chọn nhiều folder rời nhau, **Shift** để chọn một dải, **Ctrl+A** để chọn tất cả folder đang hiển thị sau khi lọc. Nhấn **Delete** hoặc **Xóa folder…** rồi kiểm tra danh sách và bấm **Xóa vĩnh viễn**: toàn bộ folder gốc cùng file/thư mục con bị xóa trực tiếp, không vào Thùng rác. Bấm **Hủy** để giữ nguyên dữ liệu. Folder bị khóa được báo riêng để kiểm tra; app hiển thị số folder đã xóa thành công. Ảnh thu nhỏ được tải nền để giao diện mở nhanh khi có nhiều folder.
- **Bộ mới Hongguo:** theo dõi các mã phim mới xuất hiện trong danh mục đã chọn; xem tên, ảnh, số tập, mô tả và link nguồn.
- **Bộ đang làm · tập / mùa mới:** đối chiếu tên và thông tin gốc trong folder để phát hiện số tập tăng hoặc mùa cao hơn mùa đã có. Cột **Cover máy** lấy ảnh từ folder trên máy, ưu tiên mùa cao nhất đang có; tên folder giữ số thứ tự để dễ nhận ra bộ phim. Ảnh tải nền theo các dòng đang nhìn thấy. Ô tìm kiếm nhận cả số/tên folder. Bấm thông báo sẽ mở kết quả tương ứng kể cả khi đã đánh dấu xem.

Trong **Có tập / mùa mới**, mỗi mùa mới có một dòng riêng (ví dụ máy có mùa 7, nguồn có mùa 8, 9, 10 thì có ba dòng). Chọn dòng rồi bấm **Copy tên phim (Ctrl+C)** hoặc nhấn **Ctrl+C** để copy nguyên tên phim gồm mùa; chọn nhiều dòng sẽ copy mỗi tên một dòng. Nút copy cũng dùng được ở hai mục đối chiếu và agent cần xác nhận.

Icon **📋** bên cạnh tên phim copy đúng tên ở dòng vừa bấm. Rê chuột lên **Cover máy** trong danh sách cập nhật hoặc đối chiếu để xem ảnh lớn; đưa chuột ra thì ảnh tự đóng. Ảnh lớn đọc từ folder trên máy và tải nền khi cần.

Trong **Có tập / mùa mới** hoặc **Các bộ đã đối chiếu**, chọn phim rồi nhấn **Delete** / **Xóa phim trên máy…** để xóa nguyên các folder mùa đang có trong thư viện. Có thể chọn nhiều phim bằng Ctrl/Shift. Hộp xác nhận liệt kê từng folder thực tế trước khi xóa vĩnh viễn; các phim đã xóa hết folder được gỡ khỏi theo dõi. Nếu một folder bị khóa, app báo riêng và giữ lại việc theo dõi phần chưa xóa.
- **Phim hot theo thể loại:** mỗi lượt dò đọc bảng xếp hạng Hoạt hình và Phim AI của Hongguo (Top 100, cập nhật mỗi ngày), lọc theo thể loại ông hay làm, hiện độ hot, điểm, lượt lưu, lượt thích, mức tăng/giảm so với hôm trước và đánh dấu phim mới. Bộ đúng thể loại lần đầu lọt bảng sẽ có thông báo.
- **Phim mới trong ngày:** phim Hoạt hình và Phim AI vừa lên nguồn (7 ngày gần đây), kể cả bộ chưa vào Top 100, kèm độ hot, điểm, lượt lưu và lượt thích hiện tại; lọc theo ngày và thể loại. Cả hai tab mặc định chỉ hiện phim màn ngang và có ảnh bìa của phim đang chọn.
- **ChatGPT agent:** tra web bằng agent Codex đăng nhập qua ChatGPT, hiển thị hạn mức gói, giới hạn nhóm/lượt và giữ lại phần hạn mức cần dành cho công việc khác. Kết quả được kiểm tra lại bằng nguồn Hongguo trước khi xác nhận.

Mở `dist\VideoProjectManagerPortable\VideoProjectManagerPortable.exe`. Cài phạm vi phim và hai giờ dò trong tab Hongguo; lưu cài đặt để Windows chạy ngầm khi đóng cửa sổ app. Xem [hướng dẫn chi tiết](HONGGUO.md).

## Chạy mã nguồn

Python 3.12, Tkinter, Pillow, pywin32, websockets và PyAV. Chức năng tải/tìm phim dùng Node.js 22 trở lên (ưu tiên `hongguo_runtime/node.exe` đã kèm); không cần Chrome cho tìm phim để tải. Bộ tra cứu thư viện cũ vẫn cần Chrome hoặc Microsoft Edge:

```powershell
python main.py
```

`--hongguo-tab` mở mục Hongguo; `--hongguo-scan` chạy ngầm theo lịch và chỉ hoạt động khi tự dò được bật.

## Build và dữ liệu

Chạy `build_hongguo.ps1` bằng PowerShell. Script kiểm thử, build bằng PyInstaller vào vùng tạm, sao lưu bản portable hiện có vào `backups`, rồi cập nhật chương trình và giữ nguyên dữ liệu đã lưu.

`data/settings.json` lưu folder gốc; `data/hongguo/hongguo.sqlite3` lưu lịch sử nguồn, thư viện đã đối chiếu, cập nhật và giờ dò. Nhật ký chạy ngầm nằm trong `data/hongguo/hongguo.log`.

Khi chạy mã nguồn trong project đã có bản portable, app dùng chung thư mục `dist/VideoProjectManagerPortable/data` với lịch Windows và thông báo. Bản portable mang theo dữ liệu cạnh EXE khi chuyển sang máy/thư mục khác.
