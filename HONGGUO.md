# Theo dõi phim mới Hongguo

## Lịch đang sử dụng

Lịch hiện tại chạy bằng **Windows Task Scheduler lúc 09:00 và 21:00 (UTC+7)**. Bộ dò Python đọc danh mục và dùng Chrome/Edge chạy ẩn để tra thêm theo tên các bộ trên máy. Phạm vi là **phim hoạt hình và phim AI**, gồm bộ mới và tập/mùa mới của các bộ đang làm.

**Không gọi AI trong các lượt dò tự động:** `agent_enabled=false`, `deep_search=true`, `enabled=true`, `schedule_transport=windows-python`. Lịch AI trong cuộc chat đã tạm dừng vì vẫn dùng hạn mức Codex/ChatGPT. Bộ dò hiện tại không dùng token AI hoặc API trả phí; máy cần bật, có mạng và tài khoản Windows đang đăng nhập. Có thể đóng Codex và cửa sổ Video Project Desktop. Các tùy chọn ChatGPT agent bên dưới chỉ có hiệu lực nếu người dùng chủ động bật lại và sẽ dùng hạn mức gói.

Mở `dist\VideoProjectManagerPortable\VideoProjectManagerPortable.exe`. Hai tab Hongguo gồm **Bộ mới Hongguo** và **Bộ đang làm · tập / mùa mới**.

- **🔄 Quét tất cả:** một nút có ở cả 4 tab Hongguo; một lượt cập nhật hết bộ mới, tập/mùa mới, bảng hot và phim mới trong ngày. Bấm ở tab nào cũng được, các tab còn lại tự hiện tiến độ và tự tải lại khi xong. Xong lượt, mọi tab hiện dòng **✅ Quét xong lúc HH:MM**; nếu lượt bấm tay không có gì mới để báo, Windows vẫn hiện thông báo "Hongguo: quét xong" kèm tóm tắt.
- **Tự dò mỗi ngày:** nhập hai giờ dạng `HH:MM`, bấm **Lưu lịch**. Mặc định `09:00` và `21:00`, theo giờ Windows trên máy.
- Chọn phạm vi **Người đóng**, **Hoạt hình**, **Phim AI**, rồi bấm **Lưu cài đặt**. Có thể chọn nhiều loại.
- **Dùng ChatGPT agent:** gọi agent Codex bằng tài khoản ChatGPT đang đăng nhập để tra web, đối chiếu tên/mùa và đưa ra ứng viên có bằng chứng. **Kiểm tra ChatGPT** đọc trạng thái đăng nhập và hạn mức gói hiện tại.
- **Nhóm / lượt** giới hạn số nhóm phim agent xử lý trong một lần dò; mặc định 12. **Giữ ít nhất** mặc định 20% hạn mức để dành cho công việc khác. App hiển thị khung hạn mức thật mà tài khoản trả về, không tự quy đổi thành số lượt mỗi ngày.
- **Tra thêm theo tên bộ trên máy** dùng Chrome/Edge chạy ẩn để tìm bộ nằm ngoài danh mục phổ biến. Lượt đầu có thể mất nhiều phút với thư viện lớn; tiến độ được lưu từng tên bộ. **Quét tất cả** và lịch tự dò dùng lại các nhóm đã kiểm tra gần đây và tiếp tục từ nhóm chưa tra; **Tra lại toàn bộ tên…** bỏ qua kết quả đã lưu và tra lại từ đầu (hỏi xác nhận vì có thể mất hơn một giờ). Khi một trang kết quả không còn tên nào cùng bộ, các trang sau chỉ là gợi ý nên không bị tính là thiếu kết quả.
- **Thử thông báo:** gửi thông báo thử. Bấm thông báo hoặc **Mở danh sách** để mở tab Hongguo.
- Bỏ chọn **Chỉ bộ mới chưa xem** để xem danh sách đã lưu từ lần đầu.
- Chọn phim để xem tên gốc, ảnh, số tập, thể loại, mô tả, ngày hiển thị trên nguồn và link mở phim.
- **Đánh dấu tất cả đã xem:** xóa dấu chưa xem của toàn bộ danh sách, kể cả phim đang bị ẩn bởi bộ lọc.

Sau khi bật lịch, có thể đóng cửa sổ app. Windows Task Scheduler mở tiến trình dò ngầm vào giờ đã đặt. Máy cần có mạng và tài khoản Windows đang đăng nhập. Nếu lỡ giờ khi máy ngủ/tắt, lịch cho phép chạy bù khi máy hoạt động lại. App không tự đánh thức máy. Windows có thể hoãn banner khi bật Không làm phiền; việc hiển thị vẫn phụ thuộc cài đặt thông báo Windows.

## Cách nhận diện

Python đọc dữ liệu công khai từ các danh mục đã chọn trên `https://hongguoduanju.com/category/` (`real-drama`, `comic-drama`, `ai-drama`), tải mọi trang mà danh mục công bố, rồi so `series_id` với lịch sử SQLite. Khi bật agent, app còn gọi Codex đã đăng nhập bằng ChatGPT để nghiên cứu web và xử lý các trường hợp cần đối chiếu. Phần agent dùng hạn mức gói ChatGPT/Codex hiện tại, không dùng API key hoặc tự chuyển sang tính phí API.

Lần dò đầy đủ đầu tiên chỉ lưu danh sách gốc. Từ lần sau, mã chưa từng thấy mới được đưa vào danh sách và hàng đợi thông báo. Mã cũ được giữ nên phim rời danh mục rồi quay lại không báo trùng. Thay đổi số tập không được coi là phim mới.

Mỗi loại phim có danh sách gốc độc lập. Bật thêm một loại không làm hàng loạt phim cũ của loại đó bị báo là bộ mới.

## Phim hot theo thể loại

Mỗi lượt dò (tự động hoặc **Quét tất cả**) đọc thêm bảng xếp hạng công khai **漫剧热播榜** và **AI剧热播榜** (`/rank/hot-comic-drama`, `/rank/hot-ai-drama`), mỗi bảng 100 bộ, nguồn cập nhật mỗi ngày. Nút **Chỉ cập nhật bảng hot** trong tab đọc lại riêng bảng này, nhanh hơn chạy cả lượt.

- Mỗi bộ có **độ hot (热度)**, điểm, lượt lưu, lượt thích, thể loại và nhãn 新剧. Độ hot là điểm tổng hợp lượt xem và tương tác do Hongguo tính; nguồn không công bố số lượt xem.
- **So hôm trước** so độ hot và thứ hạng với ngày gần nhất đã lưu; **Mới vào bảng** là bộ chưa có trong bảng ngày đó.
- **Phim mới** là bộ có nhãn 新剧 hoặc lên nguồn trong 30 ngày (ngày lên nguồn tra từ trang chi tiết, tối đa 200 bộ mỗi lượt).
- **Ngày lên nguồn** lọc theo ngày bộ phim lên Hongguo: chọn nhanh (Hôm nay, 3/7/14/30 ngày gần đây…) hoặc gõ **Từ … đến …** dạng `20/10` hay `20/10/2026`; để trống một ô là không giới hạn phía đó. Khi lọc ngày, bộ chưa rõ ngày bị ẩn và dòng trạng thái ghi số bộ đang ẩn.
- **Thể loại của tôi** mặc định lấy các thể loại phổ biến nhất của bộ trên máy đã ghép (tối đa 6), có thể sửa. Thêm dấu `-` trước thể loại muốn loại bỏ (ví dụ `-古代, -宫廷`) để ẩn mọi bộ mang nhãn đó, kể cả khi bộ cũng có thể loại đang theo dõi.
- **Chỉ màn ngang** (bật sẵn) ẩn phim màn dọc. App đọc kích thước video trên trang phát Hongguo một lần cho mỗi bộ rồi nhớ lại; cột **Màn** ghi Ngang, Dọc hoặc Chưa rõ (bộ chưa kiểm tra được vẫn hiện và được thử lại ở lượt sau). Chọn một phim để xem ảnh bìa ở khung bên phải. Thông báo phim hot mới vào bảng không bao giờ báo phim màn dọc.
- Bộ đúng thể loại lần đầu lọt bảng được báo bằng thông báo Windows. Lần đọc đầu tiên chỉ lưu mốc, không báo.
- Lỗi đọc một bảng giữ số liệu cũ của bảng đó và ghi lưu ý; không ảnh hưởng phần danh mục và bộ đang làm. Bảng xếp hạng chỉ có Top 100: phim mới ra chưa đủ hot sẽ chưa có số liệu.

## Phim mới trong ngày

Bảng hot chỉ có Top 100 nên phim vừa ra thường chưa có mặt. Tab **Phim mới trong ngày** tìm phim Hoạt hình và Phim AI lên nguồn trong 7 ngày gần đây, đọc từ danh mục chung và từng danh mục thể loại (玄幻, 脑洞, 豪门…), vì danh mục Hongguo không xếp theo ngày và mỗi danh sách chỉ hiện tối đa 800 bộ. Hongguo hay tạo mã phim vài tuần trước khi phát, nên app xét cả mã tạo trong 45 ngày: mã cũ chưa rõ ngày lên nguồn được kiểm tra một lần (tối đa 500 bộ mỗi lượt dò), bộ đã biết lên nguồn trước cửa sổ 7 ngày thì bỏ qua. Phim chưa xuất hiện trong bất kỳ danh sách nào trên website Hongguo thì app chưa thấy được.

- Mỗi bộ có ngày lên nguồn, số tập, **độ hot**, mức tăng so với lần đọc trước, điểm, số người chấm, lượt lưu, lượt thích và hạng Top 100 nếu đã lọt bảng. Phim quá mới có thể chưa có điểm.
- Mặc định hiện phim lên **từ hôm qua đến nay**, đúng thể loại của tôi, sắp theo độ hot. Bộ lọc ngày, loại phim và tìm kiếm dùng như tab phim hot.
- Chạy cùng mỗi lượt dò. Nút **Chỉ cập nhật phim mới** chạy riêng tab này, mất khoảng 4–5 phút; bộ vừa đọc trong 2 giờ được bỏ qua. Mỗi lượt đọc tối đa 800 bộ, ưu tiên bộ mới nhất.
- Dữ liệu lưu riêng, không thêm phim vào **Bộ mới Hongguo** và không tạo thông báo.

## ⚡ Phim mới theo ngày

Tab có hai nguồn: **ứng dụng Hongguo** và **app HG** (HG短剧助手). Cả hai cùng cập nhật phim mới, bảng xếp hạng và các bộ trên máy có thêm mùa / tập. Lọc Hoạt hình và Phim AI, bỏ phim đã xác định là màn dọc; nguồn chưa rõ khung hình được ghi rõ. Dữ liệu ở `data\hongguo\daily.sqlite3`; tab chỉ **đọc** `hongguo.sqlite3` (danh sách folder trên máy để đối chiếu), không ghi vào đó, không tham gia lịch dò 9h/21h.

**Tự quét mỗi 30 phút:** luôn gọi trực tiếp nguồn **ứng dụng Hongguo**, gồm phim mới, các bảng đã chọn và cập nhật tập/mùa của phim trên máy. Không cần mở HG. Quét HG thủ công không thay đổi nguồn tự quét. Lịch hoạt động khi app quản lý phim đang mở và ô **Tự quét** được bật; không chạy chồng một lượt quét đang diễn ra. Nút **Quét từ ứng dụng Hongguo** đọc ngay cùng nguồn này.

**Quét HG thủ công:** mở HG bằng nút **Mở app HG (đọc ké)** (hoặc `open_hg_debug.bat`; HG phải tắt hẳn trước), chờ đèn 🟢 rồi bấm **Quét app HG**. Tab nhờ cửa sổ HG đang đăng nhập tải danh sách ở chế độ cuộn (quiet), rồi đọc kết quả qua cổng WebView2 `127.0.0.1:9333`. HG vừa kết nối không tự kích hoạt quét.

**Cách đọc nguồn HG khi quét thủ công:**
- Các danh sách (2 feed 上新, 日历, các bảng) được đọc **song song** (tối đa 6 yêu cầu cùng lúc; HG trả song song nhanh gấp ~3 lần lần lượt).
- Feed 上新 xếp mới nhất trước và chỉ giữ ~220 bộ (~2–3 giờ); lượt đọc dừng ở trang đầu tiên không có bộ nào mới (kể cả bộ dọc đã loại trừ).
- Phim dọc: chỉ lấy mã + tên để ghi vào danh sách loại trừ, không lưu thông tin, không tải ảnh, không đối chiếu; lần sau gặp lại thì bỏ qua.
- Bảng xếp hạng (99 bộ, ~10 trang/bảng) chỉ đọc lại sau 3 giờ; nút **🏆 Cập nhật bảng xếp hạng** đọc ngay. **Chọn bảng…** để chọn bảng theo dõi trong mọi bảng HG có (Hoạt hình / Phim AI / Tất cả × 推荐/热播/新剧/热搜/必看/收藏/预约/臻果); mặc định 4 bảng 热播 + 新剧 của Hoạt hình và AI. Chọn càng ít càng nhanh.
- Danh sách trong tab lọc bằng SQL; ô tìm kiếm chờ 0,25 giây sau khi gõ.

**Xem:** chọn **Phim mới theo ngày** (◀ ▶, Hôm nay, khoảng 1–14 ngày, nút đếm 7 ngày), **🆕 Mùa mới của bộ đang làm** (mọi ngày) hoặc **🏆 Bảng xếp hạng** (cột Hạng có ▲▼ so với ngày trước, ✦ mới vào bảng). Mùa mới được tô vàng, cột **Ghi chú** ghi "🆕 Mùa mới · máy đang có mùa N" hoặc "Đã có trên máy" và nhãn 新剧. Sau mỗi lượt quét, dòng tiến độ liệt kê mùa mới vừa phát hiện. Ghép bộ theo tên gốc bỏ "第N季"; folder không ghi mùa được tính là mùa 1.

**🔥 Phim đang nằm BXH:** ở chế độ Phim mới theo ngày, Đề xuất nên làm và Phim theo dõi, cột **Hạng** ghi vị trí tốt nhất của phim trên các bảng đã đọc trong 36 giờ gần nhất (vd `🔥3 热播 ▲2 +1`: hạng 3 bảng 热播, tăng 2 bậc so với hôm trước, còn nằm thêm 1 bảng khác). Dòng phim tô cam; cột **Ghi chú** và khung chi tiết liệt kê mọi bảng. Ô **🔥 Chỉ phim đang nằm BXH** chỉ giữ các phim này. Lượt quét thường (kể cả tự quét 30 phút) đọc kèm Top 50 các bảng đã chọn khi bảng cũ hơn 3 giờ; bảng chỉ có Top 50 nên phim chưa vào top sẽ không có cờ.

**Loại trừ:** phim dọc tự vào danh sách loại trừ (không gỡ được). **🚫 Loại trừ phim đã chọn** (phím Delete) loại thêm bằng tay; **Xem danh sách loại trừ** + **↩ Bỏ loại trừ** để gỡ.

Khi HG đổi phiên bản giao diện, phần đọc ké có thể ngừng chạy; tab báo lỗi từng danh sách và giữ dữ liệu đã có.

## Các bộ đang làm

### ChatGPT agent

Agent dùng tìm kiếm web thật; app kiểm tra nhật ký công cụ để phân biệt một lượt thực sự tra web với câu trả lời chỉ dựa trên dữ liệu có sẵn. Kết quả phải có mã phim, link chi tiết Hongguo và bằng chứng tên/mùa/số tập. App tải lại trang chi tiết để xác minh mã và tên, lấy số tập thực tế từ nguồn thay cho số tập do AI trả lời.

Khi đủ bằng chứng ghép đúng bộ và loại phim, kết quả được đưa vào đối chiếu tập/mùa thông thường. Tên đổi, quan hệ chưa chắc hoặc loại phim chưa xác minh được nằm trong **Agent cần xác nhận**, không tự báo là bộ mới. Người dùng có thể mở nguồn kiểm tra và xác nhận ghép.

Agent lưu tiến độ theo nhóm, luân phiên xử lý các nhóm chưa kiểm tra hoặc đã đến lúc kiểm tra lại. Số nhóm mỗi lượt là giới hạn chủ động của app để quản lý mức sử dụng; không phải hạn mức số lượt do OpenAI công bố. Khi gần chạm mức cần giữ hoặc hết hạn mức gói, app ghi rõ trạng thái và ngừng gọi AI. Chưa đăng nhập hoặc không đọc được hạn mức không được hiển thị thành còn 0%.

Máy cần có Codex đăng nhập bằng ChatGPT dưới đúng tài khoản Windows đang chạy lịch. App tìm lại đường dẫn Codex sau khi cập nhật; không sao chép token và không yêu cầu nhập API key. ChatGPT Work/Codex dùng chung hạn mức gói; số liệu này không được coi là bộ đếm riêng của chế độ Agent trên web ChatGPT.

### Tra theo tên bằng trình duyệt

Khi bật **Tra thêm theo tên**, app dùng Chrome/Edge chạy ẩn với hồ sơ tạm riêng để mở trang tìm kiếm công khai. Không dùng hồ sơ đăng nhập của người dùng. App lọc kết quả đúng tên bộ và loại phim đã xác minh; kết quả gợi ý hoặc loại phim chưa rõ không được tự ghép.

Tiến độ tra tên được lưu theo từng nhóm phim. Các nhóm đã kiểm tra gần đây được dùng lại trong khoảng 11 giờ; nhóm chưa tra được ưu tiên trước nhóm từng lỗi để lượt tiếp theo tiếp tục tiến lên. Website có thể trả lỗi hoặc chỉ cho một phần kết quả. App ghi rõ đã tra bao nhiêu nhóm, còn bao nhiêu và kết quả có giới hạn; không biến lỗi nguồn thành kết luận không có phần mới.

Lượt đầu với nhiều folder có thể kéo dài. Lịch Windows cho phép một lần dò tối đa một giờ, không chạy chồng hai lượt. Nếu nguồn lỗi liên tục, app tạm dừng phần tra tên và giữ tiến độ. Các bộ đã ghép mã vẫn có thể được dò tập qua trang chi tiết.

App đọc tên gốc và **Tổng số tập** trong file `简介.txt` do công cụ tải phim lưu lại. Nếu không có thông tin này, app dùng tên folder để tìm bộ và dùng số tập nguồn lần đầu làm mốc; không đoán số tập từ số file video/SRT.

Đối chiếu ưu tiên mã phim hoặc tên trùng sau khi chuẩn hóa dấu câu, khoảng trắng và cách viết số mùa. Số thứ tự project như `123.4` không được coi là số mùa. Tên chỉ giống gần nhau không tự ghép. Nhiều bản cùng tên/cùng mùa được ghi cần kiểm tra. Bản trùng ở mùa khác không chặn việc theo dõi số tập của một mùa đã khớp chính xác và duy nhất; suy luận mùa cao hơn vẫn giữ kiểm tra cả bộ để tránh ghép nhầm các phiên bản.

- **Thêm tập:** nguồn có tổng tập cao hơn mốc đã lưu của bộ đã ghép đúng.
- **Mùa mới:** cùng bộ có mùa cao hơn mùa cao nhất trong các folder hiện tại.
- Nếu xác định được ngay mùa/tập còn thiếu trong lần đối chiếu đầu, app hiển thị cập nhật ngay; không bắt chờ đến ngày hôm sau.
- Bộ đã ghép bằng mã vẫn được kiểm tra bằng trang chi tiết khi rời danh mục phổ biến.

Mục **Các bộ đã đối chiếu** ghi rõ đã ghép, chỉ khớp cùng bộ/mùa khác, nhiều kết quả hoặc chưa tìm thấy. **Chưa ghép được không có nghĩa là chưa có phần mới.** Chọn một dòng rồi **Ghép đúng phim** để chỉ định một bản nguồn trong danh sách đã đọc. Bỏ ghép thủ công sẽ quay về cách đối chiếu tự động.

Thông báo tập/mùa được lưu thành từng sự kiện riêng, không lặp cùng một mốc tập hoặc cùng mùa. **Đánh dấu tất cả cập nhật đã xem** áp dụng cho mọi cập nhật, kể cả các dòng đang bị bộ lọc ẩn.

**Mới phát hiện** là mới xuất hiện trong phạm vi danh mục theo dõi, không bảo đảm vừa phát hành hôm nay hay bao phủ toàn bộ kho Hongguo. Với mã mới, app tra thêm `first_visible_time` từ trang chi tiết và ghi **Hiển thị lần đầu trên nguồn**. Thiếu ngày thì ghi chưa xác định, không tự suy đoán ngày phát hành.

App kiểm tra loại phim, mã ID, từng trang, số trang, dữ liệu lặp và tính nhất quán trước khi lưu. Nguồn đôi khi kê nhiều vị trí hơn số phim trả về: chỉ chấp nhận thiếu rất nhỏ, vẫn đọc toàn bộ trang, lưu số phim thực tế và hiện lưu ý. Nếu không tải được trang, thiếu nhiều, yêu cầu xác minh hoặc cấu trúc trang thay đổi, app giữ danh sách cũ và ghi lỗi. Thông báo chưa gửi được giữ trong hàng đợi để thử lại. Các lần chạy chồng nhau được khóa để tránh gửi trùng.

## Dữ liệu và build

Trong thư mục chứa app: `data\hongguo\hongguo.sqlite3` lưu lịch sử, giờ dò, dấu chưa xem và hàng đợi thông báo. `data\hongguo\hongguo.log` lưu nhật ký chạy ngầm, tối đa 3 file khoảng 1 MB/file.

Lịch chạy bằng quyền tài khoản hiện tại. Khi di chuyển app sang chỗ khác, tắt lịch ở bản cũ rồi lưu lịch tại bản mới.

Chạy mã nguồn bằng Python 3.12, Tkinter, Pillow và pywin32: `python main.py`. Thêm `--hongguo-tab` để mở tab Hongguo. `--hongguo-scan` là chế độ chạy ngầm dành cho lịch Windows, chỉ dò nếu tự dò đang bật.

Chạy `./build_hongguo.ps1` bằng PowerShell để kiểm thử và build bằng PyInstaller. Script build vào vùng tạm riêng, sao lưu bản portable hiện có vào `backups`, cập nhật chương trình và giữ dữ liệu đã có. Script không tự bật lịch; bật trong app hoặc giữ lịch đang sử dụng.
