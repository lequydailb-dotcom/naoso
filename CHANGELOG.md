# Nhật ký cập nhật

***Tiếng Việt** · [English](CHANGELOG.en.md)*

Lịch sử phiên bản NAOSO. Bản mới nhất ở trên cùng. Xem ngay trong app tại mục **Cập nhật** (bấm ô tài khoản dưới đáy thanh bên).

Định dạng: mỗi phiên bản là một khối `## [x.y.z] - ngày`, bên dưới nhóm thay đổi theo `### Thêm mới / Sửa lỗi / Cải thiện / Bảo mật`.

## [1.160.1] - 2026-12-19
### Sửa lỗi
- **Trang chia sẻ không còn bị treo khi ghi chú có dòng bắt đầu bằng dấu |.** Dòng đó giờ hiện như chữ thường, trang mở ra bình thường.

## [1.160.0] - 2026-12-19
### Thêm mới
- **Quay lại bản trước của một gói trong Chợ ứng dụng.** Cập nhật gói xong, NAOSO cất bản cũ trên máy. Bản mới chạy không ổn thì bấm **Quay lại bản ...** ngay trên thẻ gói. Bấm lần nữa là lên lại bản mới.
- Cài đặt, dữ liệu và công tắc bật tắt của gói giữ nguyên khi quay lại. Bản cũ bị sửa trên máy hoặc không hợp với bản NAOSO đang chạy thì NAOSO nói rõ và không chạy nó.
- **Bản mới không chạy được thì NAOSO tự giữ bản đang dùng**, không để gói đứng im.

## [1.159.0] - 2026-12-19
### Sửa lỗi
- **Gửi tin từ khung Bàn với Agent không còn làm bot nghỉ.** Trước đây bấm "Gửi khách" trên thẻ tin Agent soạn thì bot dừng trả lời khách đó như khi bạn tự nhắn. Giờ bot vẫn trực, và tin này được tính là việc NAOSO làm ở tab Thống kê.
- Muốn tự trả lời tiếp thì bấm **Để tôi trả lời** ngay trên thông báo vừa hiện. Cuộc chat bạn đã chọn tự trả lời thì vẫn giữ như cũ.

## [1.158.0] - 2026-12-18
### Cải thiện
- **Mã nguồn NAOSO được viết lại theo cách trình bày riêng.** Bạn dùng không thấy gì khác: mọi tính năng chạy y như cũ.

## [1.157.0] - 2026-12-18
### Thêm mới
- **Báo cáo sáng gửi được về Zalo của bạn.** Ở tab Thống kê trang Chatbot, khi đã bật Báo cáo sáng, tick thêm ô "Gửi cả về Zalo" là mỗi sáng báo cáo tới Zalo qua bot Zalo của bạn (trang Kênh), cùng lúc với chuông và Telegram.
- Ô này tắt sẵn. Bot Zalo chưa bật, hoặc danh sách người được phép có nhiều hơn một người, thì NAOSO nói rõ lý do và không gửi cho ai khác.

## [1.156.0] - 2026-12-18
### Sửa lỗi
- **Bot không còn tốn thêm một lượt vô ích khi chạm hạn mức token mỗi phút.** Trước đây lỗi "quá hạn mức" của Groq hay lỗi "quá dài" bị hiểu nhầm là ảnh khách gửi quá nặng, NAOSO thu nhỏ ảnh rồi gửi lại ngay và lại dính đúng lỗi đó.
- Ảnh thật sự quá nặng thì vẫn được thu nhỏ và gửi lại như bản 1.151.0.

## [1.155.0] - 2026-12-18
### Thêm mới
- **NAOSO tự dọn nhật ký phiên Codex cũ.** Mỗi ngày một lần, nhật ký không dùng quá 7 ngày bị xoá, mỗi tài khoản ChatGPT giữ dưới 3 GB. Máy chủ không còn đầy ổ vì thư mục Codex phình lên hàng chục GB.
- **Chat cũ vẫn dùng tiếp được**, NAOSO tự nạp lại từ lịch sử của mình. Thống kê token được cập nhật trước mỗi lần dọn nên không mất số liệu.
- Muốn tắt thì đặt `NAOTA_CODEX_LOG_CLEANUP=0`.

## [1.154.0] - 2026-12-18
### Cải thiện
- **Trang Công việc mở nhanh dù đã có rất nhiều việc cũ.** Thử với 200.000 việc: mở bảng từ gần 2 giây còn dưới 0,1 giây. Tốc độ không còn phụ thuộc số việc đã lưu.
- **Thống kê việc và số việc trên thẻ từng trợ lý tải nhanh hơn nhiều lần** khi có nhiều nhóm và nhiều lịch sử.
- **Tìm trong chat nhóm nhanh hơn khoảng 10 lần** ở nhóm có nhiều tin. Hàng đợi và chi tiết việc của nhóm cũng mở nhanh hơn.
- File `Naota/kanban.json` luôn giữ các việc đang làm, kể cả khi bảng có hơn 5.000 việc.

## [1.153.0] - 2026-12-18
### Bảo mật
- **Bot trả lời khách chạy trên Antigravity CLI giờ chỉ có đúng quyền của bot.** Trước đây CLI này nạp cả cấu hình dùng chung của máy, khách lạ có thể chạm tới công cụ của chủ. Nay bot vẫn giữ model bạn chọn, nhưng chỉ thấy công cụ của chính nó; công cụ đọc file và chạy lệnh riêng của CLI bị chặn. Model cố với tới thì lượt bị cắt trước khi khách nhận được gì, rồi hỏi lại một lần.
- Bot cần bản `agy` có lệnh `acp`; thiếu thì thẻ bot nói rõ cần cập nhật. Bot Toàn quyền chạy như cũ.

### Sửa lỗi
- **Bot Zalo nhận ra mình bị tag ngay cả sau khi khởi động lại**, không còn im khi khách tag bot trong nhóm.
- Lượt Antigravity không có câu trả lời giờ báo đúng nguyên nhân, không bảo nâng cấp CLI nữa.

## [1.152.0] - 2026-12-17
### Thêm mới
- **Báo cáo sáng kèm số bán từ POS.** Ở ô Báo cáo sáng (tab Thống kê trang Chatbot) có thêm ô **Kèm số bán POS**, tắt sẵn. Tick vào thì mỗi sáng báo cáo có số đơn và doanh thu hôm qua so với hôm kia, đọc từ POS đã nối vào bộ não chính.
- NAOSO chỉ đọc POS, không sửa gì. Đơn huỷ hay hoàn không tính. Không đọc được POS thì báo cáo nói rõ lý do, không đoán số.

## [1.151.0] - 2026-12-17
### Sửa lỗi
- **Ảnh nặng quá cũng được xem.** Ảnh dán vào chat hay ảnh khách gửi bot mà vượt cỡ nhà cung cấp cho phép thì NAOSO tự thu nhỏ rồi gửi lại cho đúng model đó, không còn báo nhầm "model không nhìn được ảnh" hay tốn thêm một bộ não khác xem hộ.

## [1.150.0] - 2026-12-17
### Sửa lỗi
- **Dùng API key cũng xem được ảnh dán vào chat.** Với OpenRouter, Gemini API, Anthropic API..., ảnh kéo thả hay dán vào khung chat giờ tới thẳng model đang chạy. Model không nhận ảnh thì NAOSO nói rõ, không đoán.
- **Thẻ Claude Code trên Windows báo khi chưa có token dài hạn**, bằng dòng vàng cạnh nút Dán token.

## [1.149.0] - 2026-12-17
### Thêm mới
- **Tìm Fanpage trong hộp Fanpage đã kết nối.** Có từ 5 trang trở lên thì có ô tìm: gõ tên trang (không dấu cũng được), Page ID, Instagram hay tên bot là lọc ra ngay.
### Cải thiện
- **Nút trên mỗi Fanpage gọn thành biểu tượng** trên một hàng. Các hộp kết nối không còn tràn ra ngoài màn hình điện thoại.

## [1.148.0] - 2026-12-17
### Sửa lỗi
- **Hết hộp lỗi "Can not find script file" bật lên mỗi phút trên Windows.** Gỡ NAOSO giờ xoá luôn tác vụ canh máy chủ; tác vụ cũ được tự đăng ký lại khi khởi động.
### Cải thiện
- **Tải cả thư mục có báo "Đang nén" kèm thanh phần trăm thật.** Không còn trông như bấm hụt khi thư mục lớn; dòng báo tự tắt khi file bắt đầu tải về.

## [1.147.0] - 2026-12-16
### Thêm mới
- **Báo cáo sáng một chạm.** Trang Chatbot, tab Thống kê có ô **Báo cáo sáng**. Tick một lần là mỗi sáng (7:00, đổi giờ được) NAOSO gửi về chuông và Telegram số khách nhắn, khách mới, tin khách, số tin A.I. và bạn trả lời của hôm qua, so với hôm kia.
- Báo cáo kèm số khách **đang chờ bạn trả lời** và **đơn nháp chờ duyệt**, để mở máy là biết việc đầu ngày. Không tốn lượt model nào. Mặc định tắt; bấm **Gửi thử** để xem ngay một bản.

## [1.146.0] - 2026-12-16
### Bảo mật
- **Mật khẩu nằm trong đường link được che.** Link dạng `https://tên:mật-khẩu@máy` (proxy, kho git, máy chủ nội bộ) hiện trong kết quả lệnh, lỗi hay nhật ký giờ chỉ còn `tên:***@máy`.

## [1.145.0] - 2026-12-16
### Bảo mật
- **Mã phiên đăng nhập không còn nằm nguyên văn trên đĩa.** NAOSO chỉ lưu bản băm, ai đọc được file phiên cũng không đăng nhập thành bạn được. Cập nhật không làm bạn bị đăng xuất.
### Sửa lỗi
- **Bảy thông báo ngắn trước đây không bao giờ hiện, giờ đã hiện**, ví dụ khi bật tắt "tự xếp chat vào dự án" hay khi đổi tên file trùng tên.
### Cải thiện
- **Thông báo dài đọc được trên điện thoại:** rộng theo chữ và ở lại lâu hơn khi câu dài.

## [1.144.0] - 2026-12-16
### Thêm mới
- **Giờ trực của bot có ô Múi giờ.** Mặc định theo múi giờ trong Cài đặt. Bot bán cho khách ở nơi khác thì chọn múi giờ của khách, để 08:00 là 08:00 giờ bên đó.
### Sửa lỗi
- **Bot và nút A.I. trả lời không còn báo lỗi ngay khi ChatGPT quá tải.** NAOSO tự thử lại vài lần; bot bật "Model hết lượt hoặc quá tải" thì chuyển sang model kế tiếp. Lượt trả lời đầu sau khi khởi động không còn làm khựng các bot khác.
### Cải thiện
- **A.I. trả lời soạn nhanh hơn.** Tra tài liệu, xem ảnh khách gửi và đoán cách xưng hô chạy cùng lúc, khách mới không còn chờ thêm tới 12 giây.

## [1.143.0] - 2026-12-16
### Thêm mới
- **Chọn cỡ chữ cho cả app: Nhỏ, Vừa, Lớn, Rất lớn.** Ở đầu tab Chung trong Cài đặt. Bấm là đổi ngay, mỗi máy nhớ riêng. Trên máy tính, mục này chỉ cách phóng to bằng Ctrl và dấu +.
### Sửa lỗi
- **Hòm thư Chatbot lúc trống không còn lệch:** biểu tượng (i) và biểu tượng trong nút không còn bị vẽ to và mờ.
- **Dải báo "Chưa kết nối Model AI" hiện đúng câu ngay** khi vừa mở app, không còn hiện mã kỹ thuật.
### Cải thiện
- **Chuyển trang nhanh hơn hẳn, nhất là trên điện thoại:** bỏ hiệu ứng mờ dần, trang mới hiện ngay. Nền sao nghỉ hẳn khi bạn đang ở trang khác.

## [1.142.0] - 2026-12-15
### Thêm mới
- **Khách chốt đơn là có đơn nháp chờ bạn duyệt.** Bật ở trang Chatbot, phần cài đặt của bot: "Khách chốt đơn: tự tạo đơn nháp". Khách gửi số điện thoại hoặc nói chốt, giao về... rồi ngưng nhắn vài phút thì A.I. tự điền đơn nháp trong bảng Thông tin của cuộc chat và báo bạn ở chuông.
- Bạn vẫn soát, sửa và bấm Duyệt như trước. Không gửi gì cho khách, không ghi vào POS, không thay đơn bạn đã tự tạo hay đã duyệt. Mặc định tắt vì mỗi đơn nháp tốn một lượt model nền.

## [1.141.0] - 2026-12-15
### Sửa lỗi
- **Skill dài không còn bị cắt mất đoạn giữa.** Với bộ não chạy bằng khoá API (OpenRouter, Anthropic API, Gemini, DeepSeek...), skill dài hơn khoảng 8.000 ký tự trước đây chỉ tới model phần đầu và phần cuối, nên các mẫu file nằm giữa (ví dụ mẫu Loop, mẫu Plugin của naota-builder) bị mất. Giờ model nhận cả skill như khi chạy bằng Claude Code.

## [1.140.0] - 2026-12-15
### Thêm mới
- **Cập nhật Claude Code và Codex ngay trên thẻ.** Mở trang Models là NAOSO xem có bản mới chưa; có thì thẻ hiện nút Cập nhật. Bật Tự cập nhật thì NAOSO tự lên bản mới.
### Sửa lỗi
- **Tạo tệp hay đổi tên trùng tên không còn làm mất tệp cũ.** NAOSO báo tên đã có ngay trong ô đặt tên và giữ nguyên tệp cũ, cả ở trang Tệp lẫn cây ghi chú.
### Cải thiện
- **Codex vẫn cập nhật được khi máy không cho ghi thư mục npm chung** (VPS, Docker): NAOSO cài bản mới vào thư mục của người dùng.

## [1.139.0] - 2026-12-15
### Sửa lỗi
- **NAOSO Gate chỉ hiện tool chung cho AI bên ngoài.** ChatGPT hay Claude nối qua Gate không còn thấy tool riêng của một tài khoản (ví dụ tool gửi tin của một nick Zalo). Tool đó vẫn tìm và chạy được qua ô tìm tool.
### Cải thiện
- **Bước kiểm chứng soát cả con số.** Nghiệm thu việc nền, bước kiểm của workflow và Loop dùng chung 6 tiêu chí, có soát số khớp nguồn và số khớp nhau. Chỉ đánh trượt khi chỉ ra được chỗ sai, nên việc làm đúng không bị chạy lại oan.
### Bảo mật
- **Tin khách không thành luật chủ.** Ở khung Bàn với Agent, luật Agent tự ghi giờ hiện thành thẻ chờ bạn bấm lưu. Tự học chỉ đọc câu bạn gõ, không đọc nhầm tin khách là lời bạn.
- **Trợ lý chạy nền chỉ nhớ "luật" có bằng chứng.** Câu kiểu "từ giờ luôn làm X" đọc được từ tin khách, trang web hay agent khác bị bỏ nếu không nói rõ tình huống và bằng chứng. Luật bạn dặn thẳng trong chat vẫn nhớ như cũ.

## [1.138.0] - 2026-12-15
### Sửa lỗi
- **Zalo bị đăng xuất giờ đăng nhập lại ngay trên thẻ.** Thẻ báo rõ Zalo đã đăng xuất, nút Kết nối lại mở mã QR. Quét bằng đúng nick đó là xong: bộ não, bot và lịch sử tin nhắn giữ nguyên.
- **Đăng nhập Webcake Landing chạy được trên VPS.** Đăng nhập xong, tab hiện một trang không tải được: chép địa chỉ trang đó dán vào ô NAOSO mở sẵn là kết nối xong.
- **Thông báo lỗi đăng nhập không còn nhắc nhầm Meta Ads.** Máy chủ từ chối thì NAOSO nói đúng lý do, kèm tên thẻ khác của cùng dịch vụ (ví dụ thẻ Webcake Landing chạy trên máy với JWT).

## [1.137.0] - 2026-12-13
### Thêm mới
- **Đơn nháp đẩy thẳng sang POS.** Đơn nháp đã duyệt có nút **Đẩy sang POS** khi bạn đã nối một POS cho tạo đơn. Bạn xem trước POS sẽ nhận gì, bấm **Gửi ngay** mới ghi vào POS.
- **Mã đơn POS vào hồ sơ khách.** POS trả mã đơn thì bảng Thông tin hiện mã đó, hồ sơ khách thêm dòng "Đơn đã tạo trên POS". Mỗi đơn nháp chỉ gửi được một lần.
- **Không gửi nửa vời.** POS đòi thứ đơn nháp không có (mã sản phẩm, mã tỉnh) thì NAOSO nói rõ thiếu gì và không gửi. POS không xác nhận rõ thì NAOSO nhắc kiểm trong POS trước khi gửi lại.

## [1.136.0] - 2026-12-13
### Bảo mật
- **Chặn chặt hơn link trỏ vào máy chủ.** Máy chạy NAOSO ở mạng chỉ có IPv6 (NAT64) từng để lọt một số link trá hình trỏ vào chính máy hoặc vào dịch vụ giữ khoá của máy chủ đám mây. Giờ các link đó bị chặn khi bot tải ảnh, tải file Zalo, theo dõi trang web, cài gói, gọi webhook và kết nối MCP. Trang web thật vẫn mở bình thường.

## [1.135.0] - 2026-12-13
### Bảo mật
- **Khoá trong đường link được che.** Khi Facebook, Threads hay một kết nối báo lỗi, đường link trong câu lỗi từng mang nguyên mã truy cập Trang. Giờ mã đó bị che trước khi vào nhật ký, kết quả công cụ hay lượt của A.I.
- **Mật khẩu viết thường cũng được che.** Dòng như `password=...`, `client_secret=...`, mật khẩu trong ngoặc kép có dấu nháy, khoá đối tác của sàn đều bị che. Chữ thường và đoạn code vẫn giữ nguyên để A.I. đọc được.

## [1.134.0] - 2026-12-13
### Sửa lỗi
- **Bot chăm khách giữ đúng vai ngay tin đầu.** Bot Toàn quyền không còn chào khách bằng giọng NAOSO khi khách chỉ gửi "Xin chào" hay sticker.
- **Trang Messenger không còn điếc sau một lỗi của Meta.** Bot tự thử lại cho tới khi nghe được, và tin khách nhắn trong lúc chờ vẫn vào Hộp thư.
- **Phiên Claude đầy tự khôi phục.** Câu "Autocompact is thrashing" không còn gửi tới khách, NAOSO mở phiên mới từ lịch sử đã lưu.
- **Vài lỗi nhỏ khác.** Zalo và trình kết nối npm tự hết lỗi ETARGET, cảnh báo link file chỉ báo khi file thật sự không có và nói đúng ngôn ngữ giao diện, Antigravity biết lượt nào là của chủ.

## [1.133.0] - 2026-12-13
### Cải thiện
- Model Astra 6.3 dùng đúng mức suy nghĩ bạn chọn khi chạy bằng OpenAI API. Bảng chi phí ước tính có thêm giá của Astra 6.3 và 6.2.
- **Trợ lý chỉ ghi nhớ bài học có bằng chứng.** Mỗi bài học nói rõ ba thứ: gặp tình huống nào, làm gì, và lần chạy vừa rồi thấy gì chứng minh. Bài học đoán mò, không có bằng chứng thì bị bỏ.
- **Bài học đúng nhiều lần không bị nhân bản.** Cùng tình huống và cách làm thì tính là một bài. Bài gặp lại được đưa lên đầu kèm bằng chứng mới, nên không bị bài mới đẩy ra.
### Bảo mật
- **Mật khẩu admin và token của NAOSO không còn lọt sang công cụ bên ngoài.** Claude Code, Codex, Grok, Antigravity và các MCP chạy trên máy không còn thấy các biến bí mật của NAOSO, nên không vô tình in chúng ra. MCP bên thứ ba cũng không nhận khoá API của máy chủ, trừ khoá bạn đặt riêng cho kết nối đó.

## [1.132.0] - 2026-12-12
### Thêm mới
- **Đơn nháp từ chat.** Khách chốt món trong tin nhắn thì bạn mở bảng Thông tin của cuộc chat, bấm **Tạo đơn nháp từ chat**: A.I. điền sẵn người nhận, số điện thoại, địa chỉ, món và số lượng.
- **Mỗi ô có câu gốc của khách ngay bên dưới**, soát một lần là xong. Ô nào A.I. không chỉ ra được câu gốc thì bỏ trống, không đoán.
- Bạn sửa được mọi ô, rồi bấm **Duyệt** hoặc **Chép đơn** để dán sang POS, sổ đơn. Đơn nháp không gửi gì cho khách, không ghi vào POS; mỗi lần tạo tốn một lượt model chạy nền.

## [1.131.0] - 2026-12-12
### Sửa lỗi
- **Bot trả lời khách trong nhóm không còn gộp tin của hai người làm một.** Lúc bot đang bận mà hai khách cùng nhắn, trước đây bot đọc chung cả hai rồi trả lời như thể một người nói. Nay tin của mỗi người thành một lượt riêng, bot trả lời đúng người, lần lượt.

## [1.130.0] - 2026-12-11
### Cải thiện
- **Hồ sơ khách ghi cả đơn mua ở chỗ khác.** Khi bot tra đơn trên POS (khách mua tại quầy hay kênh khác), đơn nào mang đúng số điện thoại của khách thì thành dòng "Đơn trên POS" kèm ngày đặt, mã đơn, món và tổng tiền.
- **Không lẫn đơn của người khác.** Đơn không có số điện thoại, hay số không khớp với số khách đã để lại, thì không ghi. Hồ sơ vẫn giữ 5 đơn gần nhất, bạn xoá được ở ô ghi chú.

## [1.129.0] - 2026-12-11
### Sửa lỗi
- **Khách gửi ảnh hay file mà máy không tải về được, bot nói thật là chưa xem được và nhờ gửi lại**, không đoán nội dung ảnh. Đúng cho Telegram, Messenger, WhatsApp và WeChat.
### Bảo mật
- **Lỗi tải ảnh từ Telegram không còn lộ khoá bot.** Trước đây dòng báo lỗi có thể chứa đường dẫn mang khoá bot, nằm trong hộp thư và lượt chat của model. Nay chi tiết lỗi chỉ ghi vào nhật ký máy, đã che khoá.

## [1.128.0] - 2026-12-11
### Sửa lỗi
- **Bot trả lời khách gọn hơn.** Không còn gửi kèm câu "Để em kiểm tra..." trước khi tra cứu, và không tự trả lời khi khách chỉ thả cảm xúc vào tin có tên bot. Bot kênh Pancake bật được cho từng cuộc chat.
- **Kết nối Zalo bằng mã QR không còn kẹt ở "Đang khởi động".** Mã hiện ngay, mở lại hộp thoại không sinh thêm lượt đăng nhập.
- **Telegram chạy Antigravity hay Grok nhận được tin thoại và ảnh**, cùng vài sửa lỗi cho Docker, Claude in Chrome và máy chỉ có Edge.
### Cải thiện
- **Bấm kết quả tìm trong lịch sử chat là mở đúng tin có chữ đó**, video trong bộ não phát ngay trong chat, bot đọc được Google Sheet, Doc dài tới 500.000 ký tự.

## [1.127.0] - 2026-12-11
### Sửa lỗi
- **Gõ trong "Bàn với Agent" trên điện thoại không còn mất con trỏ.** Lúc bàn phím bật, khung chỉ giữ tên agent, tin nhắn và ô nhập. Viết dài thì ô tự cuộn bên trong.
- **Không còn đơ khi viết dài**, bấm nút trúng chỗ, danh sách tin bám theo tin mới nhất. Ô trả lời khách cũng gọn lại lúc bàn phím bật.
- **Cài gói trên Windows không còn báo lỗi thiếu file** với gói có thư mục lồng sâu, cả gói lẫn plugin zip.

## [1.126.0] - 2026-12-11
### Thêm mới
- **Tài khoản gói bị khoá thì NAOSO ngắt cả thẻ.** Trước đây NAOSO chạy tiếp ngay bằng tài khoản kế, dễ bị khoá lây. Nay chat, chatbot và việc nền chuyển sang thẻ kế, chuông báo một lần. Bạn tắt hoặc gỡ tài khoản bị khoá thì thẻ chạy lại.
- **ChatGPT bị ngắt thì đọc giọng nói, xem ảnh, tạo ảnh và cuộc gọi cũng dừng**, không gọi lén tài khoản nào của thẻ.
### Cải thiện
- **Thẻ Antigravity nói rõ rủi ro bị khoá** trong nút (i), và nhắc đừng thêm tài khoản Google chính.
### Bảo mật
- **Token tài khoản gói phụ chỉ chủ máy mở được**, không lọt vào git. Khách nhắn câu báo khoá cho chatbot cũng không ngắt được thẻ của bạn.

## [1.125.0] - 2026-12-10
### Cải thiện
- **Hồ sơ khách ghi đơn thật trên POS.** Khi bot lên đơn cho khách và POS xác nhận, hồ sơ khách có thêm dòng "Đơn đã tạo trên POS" với mã đơn, món, tổng tiền và ngày. Lần sau khách nhắn, bot biết khách đã mua gì thật, không chỉ dựa vào lời trong chat.
- Đơn bị POS từ chối hay chưa có mã đơn thì không ghi. Hồ sơ giữ 5 đơn gần nhất, bạn xem và xoá được ở ô ghi chú của bảng Thông tin.

## [1.124.0] - 2026-12-10
### Bảo mật
- **Khoá quản trị Muse Gateway không bị gửi nhầm chỗ.** Nếu địa chỉ gateway chuyển hướng sang một máy chủ khác, NAOSO bỏ khoá ra trước khi đi tiếp, nên khoá chỉ tới đúng máy anh đã điền.

## [1.123.0] - 2026-12-10
### Cải thiện
- **Thẻ "Cần bạn" nói rõ việc cần làm.** Ở tab Công việc của cộng sự, dòng đầu thẻ gọi tên quyết định (trả lời, duyệt, cho phép...) và đã chờ bao lâu. Thân thẻ ghi đủ câu hỏi và phần đã làm, khỏi phải mở việc.
- **Giải quyết ngay trên thẻ.** Có sẵn ô trả lời và các nút Sửa lại, Nhận như vậy, Duyệt, Cho phép, Thử lại. Trên điện thoại chữ to hơn, nút chính rộng hết thẻ.
- **Thẻ "Đang chờ" nói chờ cái gì.** AI tự vận hành đang tắt thì thẻ báo rõ việc sẽ không tự chạy, kèm nút bật lên hoặc chạy riêng việc đó.

## [1.122.0] - 2026-12-10
### Thêm mới
- **Nút bấm trên Telegram.** Bản nháp hay câu hỏi NAOSO gửi qua Telegram giờ có nút bấm ngay dưới tin (ví dụ Đăng, Sửa, Bỏ). Bấm một cái là NAOSO làm luôn.
- **Webhook chạy thẳng công cụ**, không qua AI, nên báo ngay và không tốn token. Có nút thử với dữ liệu mẫu trước khi lưu.

### Sửa lỗi
- **Messenger không lỡ tin khách.** NAOSO đối chiếu hộp thư Trang với Hộp thư của mình, báo khi có tin bị lỡ. Khách gửi ảnh rồi nhắn thêm thì bot trả lời một lần. Đồng hồ máy chủ chạy sai giờ cũng không làm bot im lặng.
- **Bot báo "cần người" đúng hơn.** Bot tự biết lúc nào cần bạn vào giúp, dù bạn đổi cách bot nói. Bot chỉ báo khách chuyển tin lỗi khi lỗi thật, Hộp thư hiện bot đã chuyển tin cho ai.

## [1.121.0] - 2026-12-10
### Sửa lỗi
- **Zalo hiểu khách hơn.** Khách gửi ghim vị trí thì bot đọc được để trả lời. Khách mở đầu bằng một sticker thì bot chào lại. Trong nhóm, bot xem đủ cả loạt ảnh và đọc được file PDF gửi từ trước.
- **Đọc chữ không hụt câu.** Mic nghe thiếu thì NAOSO tự nghe lại hoặc nhờ bộ nghe khác, bạn không phải nói lại.
- **Việc chạy nền lâu vẫn dừng được**, và danh sách không còn báo "vẫn chạy" cho việc đã xong.
- Khách bấm nút menu trên WeChat được bot trả lời. NAOSO chạy bằng Claude Code dùng được Claude in Chrome trong chat của bạn.

## [1.120.0] - 2026-12-09
### Cải thiện
- **Tạo file Word, Excel, PowerPoint chạy chắc chắn.** NAOSO giờ cài sẵn ba bộ công cụ tạo file văn phòng. Cài gói Hermes · Office trong Chợ ứng dụng rồi bảo NAOSO "làm file Word" hay "làm file Excel" là nhận được file, không còn lúc được lúc báo lỗi thiếu thư viện.

## [1.119.0] - 2026-12-09
### Cải thiện
- **Hồ sơ khách ghi ngày cho từng điều.** Mỗi dòng trong hồ sơ khách (ô ghi chú ở bảng Thông tin của trang Hội thoại) giờ có ngày biết điều đó, ví dụ "Quan tâm: áo khoác (05/12/2026)". Bạn nhìn là biết khách thích gì từ bao giờ.
- **Địa chỉ mới thay địa chỉ cũ.** Khách đổi địa chỉ, số điện thoại hay email thì hồ sơ giữ cái mới làm cái chính, cái cũ chuyển sang dòng "Địa chỉ cũ" kèm ngày. Bot đọc hồ sơ và giao theo cái mới, không gửi nhầm về chỗ cũ.

## [1.118.0] - 2026-12-09
### Bảo mật
- **Che cả những khoá không có dạng quen.** Khoá của phần mềm bán hàng, giao vận hay sàn thường không có đầu nhận dạng như khoá AI, nên trước đây lọt nguyên văn khi trợ lý mở file cấu hình trong terminal hay đọc trang web. Giờ NAOSO nhận ra khoá theo tên ô chứa nó (mật khẩu, token, API key...) và che đi trước khi trợ lý đọc hay ghi vào nhật ký chat.
- **Khoá toàn chữ số cũng được che.** Trước đây một khoá chỉ có số đi qua mà không bị che.

## [1.117.0] - 2026-12-09
### Thêm mới
- **Mỗi nhóm chọn riêng lúc A.I. lên tiếng.** Ở bảng Thông tin của trang Hội thoại, ô "Ở nhóm này, A.I. lên tiếng khi" giờ chỉ đổi cho nhóm đang mở: nhóm này "Mọi tin", nhóm kia "Được gọi tên" đều được. Lựa chọn đầu "Theo cài đặt bot" để nhóm đi theo cài đặt chung như trước. Trước đây đổi ô này là đổi cho mọi nhóm của bot.

## [1.116.0] - 2026-12-09
### Thêm mới
- **Đổi trợ lý phụ trách cho lịch có sẵn ngay trong chat.** Nói "chuyển các lịch này sang trợ lý X" là NAOSO đổi được, cả nhắc hẹn lẫn việc lặp, không phải xoá đi tạo lại. Từ lần chạy tới, việc chạy bằng vai trợ lý mới; nói "trả về NAOSO" để gỡ.
- **Danh sách lịch trong chat ghi rõ ai đang chạy từng việc.** Hai trợ lý trùng tên thì NAOSO hỏi lại, không đoán.
### Cải thiện
- **Tin thoại của NAOSO tới Telegram đúng dạng tin nhắn thoại.** Bảo NAOSO "đọc cho tôi nghe" hay bật **Đọc thành tiếng** cho nhắc hẹn, bot gửi tin nhắn thoại có sóng âm và nút tua 1,5x, 2x như người ghi âm, không còn là file nhạc mp3. Máy chủ thiếu ffmpeg hay bạn đã tắt nhận tin nhắn thoại thì vẫn nhận file mp3 như trước.
- **Hướng dẫn nói đúng cách NAOSO nghe tin thoại** trên Telegram, Zalo và các kênh khác. Không còn bắt buộc key Groq: gói ChatGPT, key OpenAI hay Gemini, hoặc bộ nghe offline đều dùng được.

## [1.115.0] - 2026-12-09
### Sửa lỗi
- **Messenger báo đúng lỗi khi Meta chặn app**, chỉ cách gỡ thay vì bảo nhầm là app đang ở chế độ phát triển.
- **Giọng nói ổn hơn.** Giọng Edge rớt mạng thì tự thử lại, đọc chữ không tự tắt giữa chừng, cuộc gọi giữ đúng cách xưng hô và ngôn ngữ bạn đã lưu.
- **Antigravity nhiều tài khoản chạy đúng.** Việc nền xoay vòng các tài khoản, tài khoản hết lượt nghỉ tới giờ reset, ô chọn model hiện đúng tài khoản đang trả lời.
- **Cập nhật và nhóm cần duyệt an toàn hơn.** Cập nhật không còn vướng file trạng thái máy tự ghi; nhóm cần duyệt chặn trợ lý tự dựng kho git để chạy lệnh, mà không bắt duyệt lệnh chỉ đọc. Merge GitHub bấm lại được sau lỗi bản nháp.

## [1.114.0] - 2026-12-08
### Sửa lỗi
- **Cuộc chat dài giữ đúng ngôn ngữ của bạn.** Với bộ não dùng API key, khi cuộc chat dài NAOSO tóm tắt phần đầu để tiết kiệm. Bản tóm tắt đó từng có thể ra tiếng Việt dù bạn chat bằng tiếng Anh, kéo các câu trả lời sau lệch ngôn ngữ. Giờ tóm tắt luôn viết bằng ngôn ngữ bạn gõ, tên riêng và đường dẫn giữ nguyên.

## [1.113.0] - 2026-12-08
### Sửa lỗi
- **Bộ não API không còn chạy công cụ với tham số rỗng.** Với DeepSeek, Groq, Ollama, OpenRouter và các bộ não dùng API key, khi model viết sai một dấu phẩy trong lệnh gọi công cụ, NAOSO từng chạy công cụ đó mà không có nội dung gì (ví dụ gửi tin trống, ghi file trống). Giờ lỗi nhỏ được tự sửa và công cụ chạy đúng nội dung model muốn.
- **Lệnh gọi bị cắt dở thì không chạy, model được báo để gửi lại.** Lượt chat cũng không còn hỏng giữa chừng vì một lệnh gọi viết sai.

## [1.111.0] - 2026-12-08
### Sửa lỗi
- **Số phiên bản và nút Cập nhật ở góc dưới bên trái lại nằm cùng một hàng.** Ở bản trước, nút Cập nhật bị rơi xuống dòng dưới trông lệch. Giờ cả hai gọn trên một hàng, kể cả khi nút đổi thành "Có bản mới".

## [1.110.0] - 2026-12-08
### Cải thiện
- **Bỏ dòng "by Hoàng Ngọc Vương" ở góc dưới bên trái.** Góc đó giờ ghi gọn "NAOSO v1.110.0" cạnh nút Cập nhật, không còn tên người, hợp với người giới thiệu NAOSO cho người khác.

## [1.109.0] - 2026-12-08
### Sửa lỗi
- **Trả lời bình luận dưới bài đăng ảnh không còn thành bình luận mới.** Trên Messenger, bài đăng chỉ có một tấm ảnh làm câu trả lời của bot hoặc của bạn hiện thành một bình luận riêng dưới bài, thay vì nằm dưới bình luận của khách. Giờ câu trả lời nằm đúng chỗ.
- **Dán hoặc kéo ảnh vào ô trả lời khách giờ gắn vào đúng câu trả lời đó.** Ở Chatbot > Hội thoại, ảnh dán (Ctrl+V) hay kéo thả vào ô trả lời từng chạy sang khung chat chính đang ẩn. Giờ ảnh và file vào thẳng câu trả lời cho khách, như nút +. Luồng bình luận Facebook vẫn chỉ nhận ảnh.

## [1.108.0] - 2026-12-08
### Sửa lỗi
- **Bộ não đặt tên có dấu không còn mất hết công cụ.** Trên engine Claude Code, bộ não tên tiếng Việt có dấu (như "Công việc") làm NAOSO mất toàn bộ công cụ: Zalo, bán hàng, file, việc, nhắc lịch. Giờ tên bộ não được mã hoá đúng cho mọi engine, cả việc chạy nền.
- **Bot không còn chen lời khi nhân viên vừa nhắn khách.** Ở Messenger và Zalo OA, bot có bật "Nhường khi bạn nhắn tay" mà khách trả lời nhân viên trong vòng 10 giây thì bot từng trả lời chen vào. Giờ bot nhường đủ thời gian đã đặt.

## [1.107.0] - 2026-12-08
### Thêm mới
- **Bàn với Agent nhận tin nhắn thêm trong lúc Agent đang làm.** Gõ thêm rồi bấm Gửi là tin tới thẳng phần việc đang chạy, như khung chat chính. Dưới tin có dòng cho biết Agent đã đọc, sẽ làm ngay sau, hay bị bỏ khi bấm Dừng.
- **Chọn model và mức suy nghĩ ngay trong khung Bàn với Agent.** Hai nút dưới ô nhập mở đúng danh sách model và thanh mức suy nghĩ của khung chat chính. Lựa chọn chỉ áp cho cuộc bàn về khách đó; cài đặt của Agent và bot trả lời khách giữ nguyên.
- **Nút Gọi để nói chuyện trực tiếp với Agent.** Nói xong là tin tự gửi, Agent trả lời bằng giọng rồi nghe tiếp. Trong lúc Agent đang nghĩ cứ nói thêm, lời đó tới thẳng phần việc đang chạy. Có nút Ngắt lời, Tắt mic và Cúp máy; bắt đầu gọi ở đây thì cuộc gọi ở khung chat chính dừng trước.
### Sửa lỗi
- **Tin nhắn riêng của bot gửi trước câu trả lời công khai dưới bình luận.** Câu "kiểm tra tin nhắn" chỉ lên khi tin riêng đã đi. Gửi lỗi thì chủ được báo ngay để nhắn tay từ Hộp thư; Meta báo bình luận đã có tin riêng thì bỏ qua êm, kể cả mã -1 kiểu Instagram.
### Cải thiện
- **Gõ chữ trong khung Bàn với Agent không còn trễ.** Ô nhập tự giãn bằng CSS thay vì đo lại cả trang Hộp thư sau mỗi phím.

## [1.106.0] - 2026-12-07
### Cải thiện
- **Tự học chỉ chạy khi bạn đang chat.** Không còn mẻ học tự mở 15 phút sau khi bạn rời đi. Bạn quay lại sau một lúc nghỉ thì NAOSO học cuộc trò chuyện trước, chat liền một mạch thì 2 tiếng học một lần, nói "ghi nhớ giúp" thì học ngay. Không ai nhắn thì không tốn lượt model nào.
- **Không học hội thoại của khách với chatbot.** Tự học chỉ đọc tin bạn tự nhắn. Hàng chờ học lưu xuống đĩa nên bấm Cập nhật không mất phần chưa học.
### Sửa lỗi
- **AI khác đổi effort qua NAOSO Gate là giữ nguyên cho cả hội thoại**, giống như đổi model: chip Effort hiện đúng mức mới, bạn đổi lại trên chip được.

## [1.105.0] - 2026-12-07
### Thêm mới
- **Thẻ Google Maps trong kho Kết nối.** NAOSO tìm quán, cửa hàng, đối thủ quanh một khu vực kèm link Maps, tính đường đi, xem thời tiết. Chỉ cần dán một API key Google Cloud, mức Chỉ đọc là đủ.
### Sửa lỗi
- **Key sai không còn báo xanh giả.** Bấm Kết nối, Test kết nối hay Lưu và kiểm tra thì NAOSO gọi thử thật, đèn giữ màu đỏ tới khi key được sửa. Lỗi key của Google nói rõ sai ở đâu.
- **Ô tìm kiếm không còn bị trình duyệt tưởng là ô đăng nhập.** Chrome thôi gợi ý mật khẩu đã lưu ở ô tìm kiếm và thôi điền mật khẩu vào ô dán API key, token.

## [1.104.0] - 2026-12-07
### Thêm mới
- **Chọn khung khi tải ảnh đại diện.** Chọn ảnh xong, bạn kéo dời và phóng to, thu nhỏ ảnh trong một khung tròn. Áp dụng cho trợ lý, Team và linh vật.
- **Bấm vào ảnh đại diện để xem ảnh gốc.** Ở phần cài đặt trợ lý và Team, bấm ảnh tự tải lên là mở cả tấm, phóng to và tải về được. Ảnh tải lên từ trước chỉ còn bản nhỏ: tải lại một lần để xem ảnh gốc.
### Cải thiện
- **Xoá hội thoại là xoá luôn file đã gửi trong đó** (ảnh, PDF, file dán vào khung chat), không để nằm lại trên máy chủ.
- File đã lưu vào bộ não, file gắn vào project hay nhóm, file mà chat khác hay việc nền chưa xong còn dùng thì vẫn giữ. Lưu trữ hội thoại vẫn giữ nguyên mọi thứ.

## [1.103.0] - 2026-12-06
### Sửa lỗi
- **Thẻ việc trong khung chat giữ đúng dấu tick.** Trước đây tick xong, sang trang khác rồi quay lại thì thẻ hiện như chưa làm, dù việc đã được lưu là xong. Giờ thẻ đọc trạng thái thật từ Nhiệm vụ, kể cả việc tick trên trang Nhiệm vụ.
- **Tên việc trên thẻ không còn màu xanh như link thường**, giống dòng việc trên trang Nhiệm vụ.

## [1.102.0] - 2026-12-06
### Cải thiện
- **Trang Trình duyệt rộng hơn.** Bỏ dòng tiêu đề trang ở trên cùng, phần đó dành cho trang web. Trên điện thoại, ô địa chỉ cũng rộng ra vì nút chìa khoá chỉ hiện khi đang mở một trang web.
- **Tab trống mở ra ô gõ địa chỉ ngay giữa.** Lúc mới bật hay bấm Tab mới, gõ địa chỉ hoặc từ cần tìm vào ô lớn ở giữa rồi bấm mũi tên. Tab trống giờ tên là Tab mới thay vì about:blank.

## [1.101.0] - 2026-12-05
### Cải thiện
- **Form bot chọn Agent bằng ô tìm.** Gõ tên hay vai trò (không dấu cũng được), mỗi Agent một dòng có ảnh đại diện. Agent đã chọn hiện thành thẻ có nút Sửa và Đổi. Ô tên bot giữ nguyên.
- **Bot mới không chọn sẵn Agent.** Chưa chọn thì form chỉ rõ chỗ cần chọn thay vì báo lỗi chung.
- **Khối "Trả lời ở" gọn hơn.** Mỗi tài khoản là một thẻ có logo, tên và kênh, nút Đổi nằm ở đầu mục.

## [1.100.0] - 2026-12-05
### Thêm mới
- **Trang Trình duyệt (nhóm Năng lực).** Một Chromium thật chạy trên máy cài Naota, hình hiện ngay trong dashboard, dùng được cả trên điện thoại. Tự tắt sau 10 phút không ai xem.
- **Đăng nhập rồi bấm Lưu đăng nhập là xong.** Phiên vào thẳng trang Cookies, không cần xuất cookie bằng tay. Naota chạy trên VPS thì trang web thấy đúng IP của Naota, nên ít bị bắt xác minh lại.
- **Đăng nhập lại trong Trình duyệt.** Mỗi thẻ ở trang Cookies có nút này cho lúc phiên hết hạn.
- **File tải về nằm trong bộ não**, có bảng Tệp đã tải để xoá hay tự dọn sau 30 ngày. Trên Windows trình duyệt tắt cùng Naota.

## [1.99.0] - 2026-12-05
### Thêm mới
- **Nhắc việc và thói quen kèm thẻ việc ngay trong khung chat.** Thẻ giống dòng trên trang Nhiệm vụ: ô tròn để tick xong, tên việc và nút mở sang Nhiệm vụ.
- **Tick là xong luôn, không cần chuyển trang.** Thói quen tick xong hiện ngọn lửa, việc thường hiện dấu tick xanh, bấm lại để bỏ. Lịch hẹn có biểu tượng lịch, không có ô tick.
- Telegram và Zalo vẫn nhận câu nhắc gọn như cũ.

## [1.98.0] - 2026-12-05
### Thêm mới
- **Bot trả lời sau vài giây ngẫu nhiên.** Mặc định chờ 3-10 giây, có hiện "đang soạn tin", trông giống người thật hơn và ít bị nền tảng nghi là bot. Mỗi bot chỉnh được khoảng này ở mục "Thời gian phản hồi ngẫu nhiên"; để 0 đến 0 là trả lời ngay.
- **Đang chờ mà bạn nhận cuộc chat thì bot không gửi nữa.** Chuyển cuộc chat sang "Tôi trả lời", hoặc nhân viên trả lời trong lúc bot chờ, thì câu của bot được bỏ đi.
- **Đổi cộng sự chăm riêng một cuộc chat.** Khung "Bàn với Agent" ở trang Hội thoại có nút Đổi: chọn cộng sự khác chăm riêng khách này, khách khác vẫn như cũ. Bấm "Về cộng sự của bot" để trả lại.
### Sửa lỗi
- **Chat với cộng sự không còn hiện dòng "Đã tạo lịch · Hoàn tác".** Dòng này đôi khi hiện cả lịch do việc khác tạo ra. Lịch vẫn tạo bình thường, chat với Naota giữ dòng này như cũ.

## [1.97.0] - 2026-12-05
### Thêm mới
- **Thẻ API tuỳ chỉnh tự học mọi lệnh của API.** Dán địa chỉ và API key là Naota tự tìm file mô tả (OpenAPI, Swagger, Postman), lưu thành bản đồ API để AI tra đúng lệnh rồi gọi. Menu của kết nối cho thấy số lệnh, key gửi tới đâu, và nút làm mới.
- **Code mode ghi được qua API tuỳ chỉnh.** Kết nối để Toàn quyền thì một đoạn code có thể tạo, sửa, xoá qua API đó, có trần số lần ghi mỗi lượt và mỗi 10 phút.
### Sửa lỗi
- **Làm mới bản đồ API bỏ đúng dấu "bị cắt bớt".** File mô tả đọc lại đầy đủ thì thẻ không còn báo bản đồ bị cắt từ lần đọc trước.
- **Xoá kết nối API tuỳ chỉnh không để lại bản đồ sót.** Kể cả khi xoá lúc Naota còn đang đọc file mô tả của nó.
- **Lệnh ghi bị chặn không ăn vào trần 10 phút.** Một loop ở mức giới hạn thử ghi rồi bị chặn sẽ không còn làm script của bạn bị từ chối ghi trên cùng kết nối.
### Cải thiện
- **Thẻ nói rõ khi bạn tự đặt cách gửi key.** Menu kết nối hiện "Cách gửi key: bạn tự đặt" thay vì bỏ trống, và (i) ghi rõ API GraphQL cần Toàn quyền kể cả khi chỉ đọc.

## [1.96.0] - 2026-12-04
### Cải thiện
- **Hỏi Wiki tốn ít token hơn hẳn.** Naota tìm trong `wiki/` và `sources/` bằng công cụ mới `naota_wiki` rồi chỉ đọc đúng đoạn hay đúng mục cần, thay vì đọc cả mục lục rồi nguyên từng trang. Gõ không dấu vẫn tìm ra.
- **Biết rõ phần bị cắt.** Kết quả dài quá trần thì luôn giữ đoạn khớp nhất và nêu tên phần bị bỏ, kèm cách lấy đủ.
- **Bản đồ wiki gọn.** Hỏi "bản đồ wiki" là thấy số trang, trang được nối nhiều nhất, trang mồ côi và link gãy trong khoảng 1.500 ký tự. Tắt bằng `NAOTA_WIKI_RECALL=0`.

## [1.95.0] - 2026-12-04
### Thêm mới
- **Thêm MCP chỉ cần dán link rồi bấm Kết nối.** Naota tự dò máy chủ trước khi lưu: vào được thì xong, đòi đăng nhập thì mở trang đăng nhập ngay, đòi key thì hiện đúng một ô API key. Tên tự điền, phần còn lại nằm trong Nâng cao.
- **Nhờ Naota thêm MCP qua chat thì nhận luôn link đăng nhập.** Đăng nhập xong kết nối tự bật và Naota báo lại vào đúng chat đó.
- **Thẻ kết nối báo đỏ vì chưa đăng nhập có nút Đăng nhập ngay trên thẻ.**
### Sửa lỗi
- **Máy chỉ nối OpenRouter (hay model khác) mà Claude Code cài sẵn nhưng chưa đăng nhập giờ chạy bình thường.** Không còn báo "Chưa kết nối model AI", không còn câu "Claude Code mất đăng nhập" mỗi 10 phút, và kênh chat không bao giờ gửi dòng "Not logged in · Please run /login" cho người nhắn.
- **Model chính tự nhường chỗ.** Claude Code chưa đăng nhập thì thẻ đầu tiên chạy được làm model chính, đúng như trang Models hiển thị. Đăng nhập Claude Code xong, nó tự lên lại vị trí cũ.
### Bảo mật
- **Mức chỉ đọc chỉ xin quyền đọc.** Kết nối OAuth ở mức chỉ đọc không còn xin thêm các quyền như giao dịch, gửi, xoá khi máy chủ có sẵn quyền đọc riêng.

## [1.94.0] - 2026-12-04
### Thêm mới
- **Bot hết lượt dùng model thì trả lời bằng model kế tiếp.** Trong cài đặt từng bot có công tắc mới "Hết lượt dùng model: trả lời bằng model kế tiếp". Bật lên, khi model của bot hết hạn mức (ví dụ Antigravity báo hết quota), bot trả lời khách bằng model kế tiếp theo thứ tự ở trang Models, vẫn đúng vai Agent và mức quyền của bot. Lượt nào bot đã dùng công cụ thì không chạy lại, để không làm một việc hai lần. Khách không thấy dòng báo đổi model. Mặc định tắt.
- **Bot trả lời bình luận Facebook có gắn tên người bình luận.** Câu trả lời công khai của bot dưới một bình luận trên Fanpage giờ gắn tên người đã bình luận (tên tô xanh, họ nhận thông báo). Meta chỉ cho gắn tên khi ứng dụng có tính năng Page Mentioning: Trang nào bị từ chối, hoặc tên hiện ra thành chữ thô, thì Naota tự gửi lại câu trả lời không gắn tên và thôi gắn tên cho Trang đó. Instagram giữ cách cũ.
- **Xếp chat vào dự án bằng lời.** Nhắn "gợi ý xếp các chat chưa có dự án" để Naota liệt kê chat nào hợp dự án nào, kèm mức Chắc hay Có thể và từ khớp. Nhắn "xếp chat này vào dự án X" là Naota xếp luôn. Naota chỉ xét chat của bộ não đang mở và không tự tạo dự án mới. Chat đã ở dự án khác chỉ được chuyển khi bạn nói rõ.
- **Tự xếp chat vào dự án (tuỳ chọn).** Trong menu chọn dự án ở cột chat có công tắc mới "Tự xếp chat vào dự án", mặc định tắt. Khi bật, chat chưa có dự án mà rõ ràng thuộc một dự án sẽ tự vào dự án đó, kèm dòng "Đã xếp chat này vào dự án" có nút Hoàn tác. Chat chỉ có thể thuộc thì hiện dòng gợi ý kèm nút "Xếp vào". Mỗi chat chỉ được báo một lần.
- Ghi chú dự án loại "term" được dùng làm từ khoá nhận diện chat của dự án đó.
### Sửa lỗi
- **Bot chăm khách chạy Claude Code không còn trả lời như trợ lý lập trình.** Lượt của bot giờ chạy trong một thư mục trống riêng, không nạp CLAUDE.md hay cài đặt của chủ, và tin của khách luôn kèm nhãn "[Tin nhắn của khách]". Trước đây, ở tin đầu chỉ có sticker hay vài chữ ngắn, bot có thể hỏi lại khách muốn mình làm gì trong thư mục cài đặt của máy chủ.
- **Bot chăm khách mức Toàn quyền không còn quên tin nhân viên gửi tay khi một lượt bị hỏng.** Lượt bot trước không gửi được gì thì lượt sau được xem lại các tin nhân viên và chủ đã gửi trong chat riêng, nên không trả lời ngược với điều nhân viên vừa báo khách.
- **Bước workflow chạy nền giới hạn công cụ của agent dùng Ollama giờ chạy đúng bằng Ollama.** Trước đây bước đó âm thầm chạy bằng Claude Code và bỏ mất model Ollama đã chọn. Nay bước chạy bằng Ollama (trên máy hoặc Ollama Cloud), chỉ thấy đúng các công cụ bước đó được cấp, không có lệnh máy. Ollama chưa cài hay không kết nối được thì bước báo lỗi rõ, không chuyển sang Claude Code.
- **Bot nhóm Zalo ở chế độ Mọi tin trả lời cả ảnh gửi không kèm chữ.** Trước đây ảnh trơn trong nhóm chỉ được nhớ cho tin người đó nhắn sau, ở mọi chế độ, nên bot im khi khách chỉ gửi ảnh. Nay một người gửi liền nhiều ảnh thì bot chờ người đó ngừng gửi 20 giây rồi trả lời một lần; người đó nhắn chữ trong lúc chờ thì bot trả lời tin chữ kèm ảnh, không trả lời hai lần. Các chế độ khác giữ nguyên.
### Bảo mật
- **Câu trả lời có đường dẫn thư mục của máy chủ không bao giờ tới tay khách.** Naota giữ lại câu đó, không gửi, và báo chủ ở chuông thông báo. Đường dẫn trên máy của chính khách (ví dụ C:\Users) vẫn gửi bình thường.

## [1.93.1] - 2026-12-03
### Sửa lỗi
- **Cập nhật xong không còn dòng cảnh báo "Sửa đổi cục bộ chưa khôi phục được trên bản mới".** Một file ghi hàng chờ thông báo bị đưa nhầm vào bản phát hành, nên lần cập nhật nào Naota cũng tưởng bạn tự sửa mã. Bản mới vẫn cài đúng, chỉ dòng cảnh báo là sai. Lần cập nhật lên bản này có thể còn hiện cảnh báo đó một lần cuối.

## [1.93.0] - 2026-12-03
### Sửa lỗi
- **Mọi việc chạy Claude đều theo đúng thứ tự tài khoản trên thẻ Claude Code.** Trước đây chỉ khung chat, Telegram và việc nền làm đúng. Tóm tắt, đặt tiêu đề, bot có công cụ, quét Wiki, các bước workflow và cuộc gọi thoại vẫn chạy bằng tài khoản 1, kể cả khi tài khoản 1 đã tắt.
- **Vòng đo hạn mức tách theo từng tài khoản.** Chuyển sang tài khoản khác thì không còn hiện % và tên gói của tài khoản cũ (ví dụ đã chuyển sang Max mà vòng vẫn ghi "Claude · Pro" và 71%).
- **Thẻ Claude Code ghi rõ phiên claude.ai đang chạy là email nào, gói gì,** kèm nút **Đổi tài khoản claude.ai**. Trước đây "Lấy token mới" chỉ thay token dự phòng, phiên claude.ai cũ (có thể là tài khoản khác) vẫn chạy mà thẻ không nói.
- **Kết nối Claude, bước 2 không lấy được token dự phòng thì thẻ nói rõ bước 1 đã đăng nhập xong,** kèm nút thử lại và Để sau. Trước đây thẻ vẫn ghi "Chưa đăng nhập" nên người dùng tưởng hỏng cả. Naota cũng chờ Claude Code lâu hơn (45 giây) trên máy chậm.
- **Trên Mac, Naota tự đọc được khoá quản trị của Muse Gateway** (trước đây tìm sai thư mục nên phải gõ tay).
- **Gateway đổi cổng (`muse serve --port 8090`) thì Naota tự nhận cổng mới,** không cần gõ lại địa chỉ.
- **Việc định kỳ ghi đúng bộ não của nó.** Công cụ đọc, ghi file của một việc chạy nền trước đây theo bộ não bạn vừa chat gần nhất, nên việc của bộ não A có thể ghi nhầm sang bộ não B. Nay việc nào ghi đúng bộ não của việc đó.
- **Vòng lặp viết code ở mức Toàn quyền ghi được vào thư mục Naota/.** Trước đây nó bị chặn như mức nhẹ hơn.
- **Đọc được đoạn chữ dài trong kết quả công cụ đã lưu.** `naota_query` không còn từ chối khi đường dẫn trỏ vào một đoạn chữ dài hay một khối dữ liệu.
- **Thông báo đổi model có số để hoàn tác,** và một model bị bỏ qua không còn bị tính là chạy lỗi.
- **Bot trả lời khách biết giờ hiện tại,** nên phân biệt được tin nhắn đến trước hay sau đơn hàng. Lịch sử hội thoại vẫn giữ nguyên lời khách.
- **Soạn tin trả lời trong Hộp thư trên điện thoại không còn bị bàn phím che.** Khi đang sửa bản nháp, các nút phụ tạm ẩn và nút Gửi tự cuộn vào tầm nhìn.
- **Phiếu "đã nhớ" dưới câu trả lời chỉ liệt kê điều nhớ trong cuộc chat này,** không lẫn điều một cuộc chat khác vừa ghi.
- **Trang Việc không báo lỗi khi rời trang lúc đang đếm ngược hoàn tác.**
- **Windows: Naota tìm thấy Claude Code cài từ bên trong app Claude Desktop,** và câu báo thiếu Claude Code chỉ cách cài lại cho đúng.
- **Lịch dài không còn bị cắt mất bước cuối.** Nội dung lịch trước đây bị cắt âm thầm ở 2.000 ký tự, nên việc nhiều bước có thể bỏ sót các bước sau. Nay giữ nguyên tới 20.000 ký tự; dài hơn thì báo ngay lúc tạo hoặc sửa để rút gọn hay tách lịch.
### Cải thiện
- **Nhắc hẹn gọn thành một dải.** Nhắc hẹn và vòng lặp chạy xong thu lại thành một dải một dòng giống dải việc nền trên thanh trên cùng: icon, tên lịch, giờ chạy. Chạm vào dải mới mở kết quả, kèm nút icon mở trang Việc định kỳ. Thẻ lỗi, bị chặn, đang hỏi hay chưa xác minh vẫn mở nguyên để bạn đọc ngay. Nút mở trang trên các thẻ việc giờ là icon, ít chữ hơn.

## [1.92.0] - 2026-12-03
### Sửa lỗi
- **Việc định kỳ của trợ lý hiện trong khung Công việc.** Nhắc hẹn và vòng lặp chạy dưới tên một trợ lý trước đây chỉ thấy ở trang Nhiệm vụ. Nay chúng có nguồn "Việc định kỳ" ngay trong khung Công việc của trợ lý đó: đang chạy, giờ chạy tới, lặp ra sao, và nút Mở dẫn sang trang Nhiệm vụ.
### Cải thiện
- **Việc đã xong gấp gọn như Lưu trữ.** Khung Công việc mở ra là thấy việc còn đang chạy; mục Đã xong thu thành một dòng, bấm mới mở, và nhớ lựa chọn đó.

## [1.91.0] - 2026-12-03
### Sửa lỗi
- **Anthropic API không còn dừng giữa chừng khi gọi công cụ:** với Claude Opus 5.5, Sonnet 5.5 và Fable, lượt nhiều bước từng hỏng với lỗi "Invalid signature in thinking block ... bound to a different conversation" sau khi Naota rút gọn kết quả công cụ cũ. Giờ Naota báo cho Anthropic bỏ qua các khối suy nghĩ cũ không còn khớp, hoặc tự gỡ chúng rồi gửi lại, nên lượt chạy tiếp tới cuối.
- **Haiku 5.5 bật "độ sâu suy nghĩ" được:** trước đây Naota gửi kiểu cài đặt cũ mà model này từ chối.
- **Con trỏ không còn nhảy lung tung sau thẻ agent hay skill:** chọn một agent hay skill trong ô chat rồi gõ tiếp, con trỏ nằm đúng sau chữ vừa gõ thay vì lùi lại gần một ký tự, trên cả điện thoại lẫn máy tính.
- **Bot không còn chèn tên app cờ bạc hay web đen tiếng Trung vào câu trả lời.** Model đời GPT-4o trở về sau thỉnh thoảng nhả bừa một cụm chữ Hán rác (ví dụ tên app cờ bạc "彩神争霸电脑版"), nhất là khi câu trả lời rất ngắn. Naota nay xoá các cụm đó trước khi gửi ra mọi kênh (Zalo, Telegram, Messenger, hòm thư, nhắc việc, kết quả việc nền) và trước khi ghi vào lịch sử. Chữ Hán bình thường giữ nguyên. Câu trả lời chỉ toàn rác thì tính là lượt lỗi, không gửi gì cho khách.
- **Cài trên Hostinger không còn bị chặn vì vượt 32.768 ký tự:** file compose cho Docker Manager gọn hơn một phần tư (rút bớt ghi chú, thiết lập giữ nguyên), nên hPanel nhận được kể cả khi bạn sửa thêm tên miền trong khung soạn. Dự án tạo từ bản cũ: vào Docker Manager, Compose, URL, dán lại link cài và Deploy với cùng tên dự án, dữ liệu vẫn giữ nguyên.
- **Cài từ Chợ ứng dụng không còn dừng ở bước tải với lỗi 404:** token GitHub đã lưu mà hết hạn thì GitHub trả 404 như thể không có tệp. Giờ Naota hỏi lại một lần không kèm token, vì tệp trong Chợ ứng dụng là công khai.
- **Ảnh kèm lời nhắn mà agent gửi qua Zalo không còn bị mất khỏi hộp thư Chatbot.** Trước đây, nếu trong 15 phút trước đó có một lần gửi ảnh hỏng hoặc chưa có hồi âm, vòng đọc Zalo coi ảnh kế tiếp của tài khoản là tiếng vọng của ảnh cũ và bỏ qua. Khách vẫn nhận được tin (ví dụ ảnh bill kèm chi tiết đơn), nhưng hộp thư không có dòng đó. Nay ảnh có lời nhắn luôn được ghi vào hộp thư, và một lần gửi ảnh hỏng không còn để lại bản ghi treo.

## [1.90.2] - 2026-12-04
### Sửa lỗi
- **Nút Cập nhật không lên được bản mới.** Ứng dụng đang hỏi bản mới ở kho gốc của NAOTA (nên báo có 1.96.0) trong khi tải về từ kho NAOSO, nên luôn báo "chưa lên". Giờ mọi kiểm tra phiên bản, nhật ký và thông báo đều đọc từ kho NAOSO (`server/release_repo.py`).
### Gỡ bỏ
- **Bỏ lời mời tặng sao GitHub** (thẻ mời, nút Tặng sao, các route và tài nguyên kèm theo).
- **Bỏ liên kết cộng đồng và chân trang trỏ về kho gốc.** Chân trang đổi thành "by ĐẠI LÊ AI".

## [1.90.1] - 2026-12-02
### Thêm mới
- **NAOSO gộp toàn bộ bản NAOTA 1.61 đến 1.90 và giữ nguyên thương hiệu NAOSO.** Các tính năng mới của NAOTA (Bàn với Agent có đính kèm file, nhắn riêng cho người bình luận, hộp thư tải lại khi có thay đổi, cộng sự nhiều project...) đều có trong bản này.
### Cải thiện
- **Văn phòng 3D: mỗi nhân viên có chức danh ngay trên bàn** và mỗi việc tự động hiện lần chạy cuối trên bàn (từ 1.60.5).

## [1.90.0] - 2026-12-02
### Thêm mới
- **Khung Bàn với Agent có nút + để đính kèm ảnh và file.** Agent mở file ra đọc rồi mới trả lời. Dán ảnh thẳng vào ô cũng được, và tin đã gửi vẫn hiện kèm file sau khi tải lại trang.
- **Số điện thoại và email của khách tách thành hai dòng ở bảng Thông tin.** Email có dấu @, mỗi dòng có cây bút để sửa ngay tại chỗ. Khách để lại email sau thì không còn đè mất số điện thoại.
- **Dừng Agent giữa chừng.** Khi Agent đang trả lời, nút Gửi đổi thành nút Dừng màu đỏ. Bấm là Agent dừng ngay, lần hỏi sau Agent đọc lại toàn bộ cuộc chat với khách.
- **Bot Fanpage nhắn riêng cho người bình luận**: khi bật ở thẻ Page (chỉ khi bình luận do bot tự trả lời công khai), bot được gửi một tin nhắn riêng Messenger hoặc Instagram cho người bình luận, ví dụ khi họ xin link hay thông tin. Phần nhắn riêng không bao giờ hiện công khai, mỗi bình luận chỉ một tin theo luật của Meta, và tin đó hiện trong Hộp thư như khi chủ bấm "Nhắn riêng". Mặc định tắt.
### Sửa lỗi
- **Thẻ NAOSO Core ở trang Cộng sự không còn đè chữ lên giờ khi kéo cột hẹp.** Nhãn Hệ thống tự thu gọn, chật quá thì nhường chỗ để giờ luôn đọc rõ như các trợ lý khác.
- **Nút A.I. trả lời đọc cả cuộc chat.** Khi bạn hoặc bot đã nhắn sau tin cuối của khách, bản nháp viết tiếp từ tin mới nhất trong cuộc chat, không trả lời lại một tin cũ của khách như thể khách vừa gửi.
- **Bỏ bản nháp không còn mất câu lệnh.** Câu lệnh bạn gõ cho A.I. quay lại khung nhập (nếu khung đang trống) để sửa và bấm lại ngay.
- **Dòng công cụ dưới câu trả lời tắt sẵn.** Telegram, Zalo, Discord, Slack và các kênh chat của bạn không còn dòng "⚙ Chạy lệnh · 12s" dưới mỗi tin, trừ khi bạn bật lại ở trang Kênh.
- **Bot trả lời bình luận không còn nói là đã nhắn riêng.** Khi Trang chưa bật nhắn riêng cho bot, bot được dặn không bao giờ nói đã gửi gì qua Messenger, chỉ mời khách nhắn tin cho Trang.
### Cải thiện
- **Thẻ Tin gửi khách trong Bàn với Agent gửi được luôn.** Sửa chữ ngay trong thẻ rồi bấm Gửi khách, không phải đưa vào ô trả lời nữa. Gửi xong thẻ mờ đi, kèm dấu Đã gửi khách và giờ gửi.
- **Nút Nhắn riêng dưới bình luận mở hẳn khung chat riêng.** Chưa có chat riêng thì khung vẫn chuyển sang chat riêng với người đó, ghi rõ chưa nhắn riêng (cả bạn lẫn A.I.) và có ô gõ tin đầu tiên, tách khỏi ô trả lời bình luận. Mũi tên ở đầu khung đưa về bình luận.

## [1.89.0] - 2026-12-02
### Thêm mới
- **Bot biết gọi khách là anh hay chị nhờ ảnh đại diện.** Lần đầu bot trả lời một khách ở chat riêng trên Zalo OA, Messenger, Instagram hay Zalo cá nhân, một bộ não xem được ảnh nhìn ảnh đại diện một lần và chỉ ghi lại giới tính, độ tuổi và cách gọi. Bot dùng phỏng đoán đó khi chưa có gì chắc hơn, không nhắc tới ảnh với khách. Ảnh là logo, phong cảnh hay nhiều người thì bot vẫn gọi "anh/chị". Tắt bằng `NAOTA_AVATAR_HINT=0`.
- **Gói trong Chợ ứng dụng giờ thêm được kết nối đăng nhập bằng quét QR**, như Zalo cá nhân. Trước đây chỉ Zalo có đường này, gói nào muốn làm tương tự phải vá thẳng vào NAOSO và mất sau mỗi lần cập nhật.
- **Màn quét QR của gói hiện cảnh báo trước khi hiện mã.** Một câu rủi ro ngắn, danh sách cảnh báo đầy đủ trong nút (i), và phải tích "đã đọc" thì mới bấm hiện mã được. Đóng hộp giữa chừng là NAOSO dừng luôn lượt đăng nhập.
- **Gói tự mang bản tiếng Anh** cho tên, mô tả, hướng dẫn và cảnh báo của kết nối, nên người dùng giao diện tiếng Anh đọc được.
- **Form thêm tài khoản của kênh từ gói Chợ ứng dụng có nút Mở Kết nối**, cạnh ô chọn tài khoản đã nối ở trang Kết nối, giống thẻ Zalo cá nhân. Thiếu tài khoản thì bấm sang nối một lần ở đó, không phải dán lại khoá.
### Sửa lỗi
- **Form kênh của các gói Chợ ứng dụng và API nội bộ không còn hiện thừa ô token kiểu Telegram** ("Dạng 123456789:AbC-xyz" kèm nút Kiểm tra).
### Cải thiện
- **Hộp thư chỉ tải lại khi có chuyện mới.** Trước đây trang Hội thoại tải lại danh sách và cuộc chat đang mở mỗi 5 giây dù không có gì đổi. Giờ server báo ngay khi một cuộc chat đổi (tin khách, tin bot, gắn nhãn, ghim, ẩn, đổi tên...) và trang chỉ tải đúng lúc đó, ở mọi kênh: Zalo, Zalo OA, Messenger, Threads, Telegram, Slack, WhatsApp, WeChat, Lark và API. Vẫn có một lần làm mới dự phòng mỗi phút, và khi mất kết nối thì quay về nhịp 5 giây như cũ.
- **Ô Kiểm tra page trong form kênh gọn và đẹp hơn:** ô chọn page cùng kiểu, cùng chiều cao với các ô nhập; bấm Kiểm tra page mà ra đúng một page thì tự chọn luôn. Trên điện thoại tên page hiện đủ, nút Kiểm tra page nằm trên ô chọn.
- **Đoạn hướng dẫn dài của form kênh từ gói** gập vào nút (i) cạnh tiêu đề, không còn nằm dưới các ô.

## [1.88.0] - 2026-12-02
### Sửa lỗi
- **Việc Auto chạy được khi bộ não việc nền là ChatGPT (Codex).** Trước đây mục tiêu dừng ngay với lý do "còn công cụ native" và chưa gọi model lượt nào. Giờ NAOSO chạy Codex ở chế độ chỉ chữ: tắt công cụ chạy lệnh, web, ghi file, không MCP, sandbox chỉ đọc. Lời khuyên trên thẻ việc cũng nêu ChatGPT là một lựa chọn chạy được.
- **Nút thu khung chat khi đang mở file bấm được trở lại.** Trước đây dải mục lục ở mép phải phủ lên nút này, nên rê chuột vào là mục lục bung ra và bấm không trúng nút. Giờ nút nằm trên dải mục lục, rê vào không còn mở mục lục.
- **Ô tìm hội thoại không còn bị trình duyệt tự điền.** Trước đây Chrome có thể tự điền tên đăng nhập đã lưu vào ô tìm ở cột trái, nên danh sách bị lọc và mỗi dòng hiện một đoạn trích thay cho tên hội thoại. Giờ ô tìm luôn để trống khi mở trang, danh sách hiện đủ tên như thường.
### Cải thiện
- **Thẻ việc Auto kẹt vì bộ não việc nền giờ nói rõ cách gỡ.** Thẻ ghi cần đổi sang Claude Code hoặc một API, có nút **Đổi bộ não** mở thẳng trang Models và nút **Thử lại** chạy lại việc thật.
- **Việc kẹt không gỡ được thì NAOSO tự đóng sau 3 ngày**, kèm một tin báo trong chat. Thẻ ghi trước điều này để bạn biết.
- **"Giao kiểm chứng" đổi thành "Nhờ kiểm tra lại".** Nút vẫn có trên mọi việc như trước.
### Bảo mật
- **Các lượt chỉ chữ chạy trên Codex không còn giữ shell.** Lượt phán xử nhóm, chính sách trả lời và các lượt đọc chữ người lạ chạy trên Codex trước đây chỉ bị gỡ MCP. Giờ chúng dùng chung công thức chỉ chữ đã kiểm của lượt nhóm.

## [1.87.0] - 2026-12-01
### Thêm mới
- **Bàn với Agent ngay trong cuộc chat.** Cột phải trang Hội thoại có thêm tab "Bàn với Agent" (và nút mở nhanh ở đầu cuộc chat): hỏi Agent đứng sau bot cách xử lý khách, nhờ soạn tin, hoặc dạy bot. Agent đã đọc sẵn cuộc chat và hồ sơ khách, khách không thấy phần này.
- **Một chạm đưa tin Agent soạn vào ô trả lời**, bạn vẫn là người bấm Gửi. Bài học bạn dạy lưu cho mọi khách (bot làm theo từ tin sau, hiện ở mục Đã học của Agent) hoặc chỉ khách này (bot chỉ dùng ở cuộc chat đó, xem và bỏ ở bảng Thông tin), có Hoàn tác.
- Mỗi khách có một cuộc bàn riêng, mở lại khách là thấy lại, và Agent tự học từ các cuộc bàn này như mọi cuộc chat riêng.
- **Hộp thư hiện đúng logo và tên của từng sàn.** Cuộc chat đi qua một kênh của gói Store giờ mang logo Shopee, Lazada, LINE, Bluesky, Reddit... và tên chuẩn như "TikTok Shop" ở danh sách hội thoại. Logo do gói khai, đã lọc an toàn; mạng có sẵn logo trong NAOSO thì giữ logo gốc.
### Sửa lỗi
- **Nút A.I. trả lời đã quay lại ở khung Nhắn riêng của hội thoại bình luận.** A.I. soạn tin nhắn riêng gửi tới đúng người bình luận (theo lệnh bạn gõ, hoặc tự soạn khi ô trống) và đặt vào ô để bạn xem trước khi gửi; tin không bị viết kiểu trả lời công khai dưới bài.
- **Việc Claude hay ChatGPT gửi qua NAOSO Gate giờ mở hội thoại mới.** Trước đây tool gửi bắt buộc phải chọn một hội thoại có sẵn, nên AI bên ngoài lấy luôn hội thoại mới nhất và tin chen vào khung chat đang mở dù không liên quan. Nay việc mới tự mở một hội thoại riêng có tên; chỉ khi bạn chỉ đúng hội thoại nào thì mới gửi vào hội thoại đó.
- **Hội thoại bình luận mang tên khách**, và mỗi bình luận hiện tên người viết. Mỗi bình luận có nút Trả lời (đáp ngay dưới bình luận đó) và Nhắn riêng (mở chat riêng với khách, không ghi chung vào hội thoại bình luận nữa).
- **Kênh Hộp thư cài từ Store chạy ngay, không cần khởi động lại NAOSO.** Trước đây tin khách của kênh vừa cài bị Hộp thư bỏ qua và bot tạo trên kênh đó bị lưu nhầm thành bot Telegram, cho tới lần khởi động lại.
### Cải thiện
- **Khung Bàn với Agent hiện đúng avatar của agent.** Đầu khung và cạnh mỗi câu trả lời giờ là avatar của agent nối với bot (hình đã chọn hoặc ảnh tự tải lên ở trang Cộng sự), không còn là icon của bot.
- **Hộp thư tốn ít dung lượng mạng hơn khi để mở.** Nhịp tự làm mới 5 giây không tải lại danh sách kênh và logo các mạng nữa, vì chúng chỉ đổi khi cài hay gỡ gói. Mở trang hay đổi bộ lọc vẫn tải đủ.

## [1.86.0] - 2026-12-01
### Thêm mới
- **Trợ lý ở trang Cộng sự tự thả cảm xúc vào tin của bạn**, như người thật bấm giữ tin, khi tin đáng có (cảm ơn, khen, tin vui buồn, câu đùa). Emoji hiện ngay dưới tin của bạn và vẫn còn khi tải lại trang.
- **Cộng sự làm được nhiều project.** Tab Lịch sử của mỗi cộng sự có thanh project y như trang Trò chuyện: lọc, tạo, ghim, đổi tên, sắp xếp, chuyển cuộc chat vào project.
- **Chat mới rơi đúng project đang chọn.** Cộng sự giữ vai và giọng của mình, đồng thời nhận hướng dẫn, tài liệu, repo GitHub và phần đã học của project ngay từ tin đầu. Chip tên project hiện trên khung chat, bấm vào mở khung Hướng dẫn và Tài liệu.
- **Trợ lý trong team tự thả cảm xúc vào tin của bạn và của đồng đội**, như người thật bấm giữ tin. Bộ phán xử quyết định ai thả, thả gì, ngay trong lần chấm nói/chờ/im vốn đã chạy, nên không tốn thêm lượt model.
- **Mỗi tin tối đa 2 trợ lý thả**, chỉnh ở bảng giới hạn của team (0 là tắt). Lịch sử quyết định của từng trợ lý ghi rõ đã thả emoji nào.
- **Chỉ học từ cảm xúc của bạn.** Emoji do trợ lý thả không dạy bộ phán xử, không đánh thức ai, và không hiện như góp ý ở lượt sau của đồng đội.
### Sửa lỗi
- **Popup ở giao diện tối đặc hẳn.** Bảng chọn kênh Chatbot, menu, ngăn kéo và bảng kéo lên không còn để lộ mờ chữ của trang phía sau.
- **Chấm màu tự chọn (vòng cầu vồng) thẳng hàng với các ô màu khác.** Ở bộ chỉnh avatar của trợ lý, chấm này nằm thấp hơn ô đen, ô trắng chừng 10px, và dòng "Mã màu" bên dưới bị vỡ bố cục, chữ nhỏ lại. Nay cả hai giữ đúng chỗ dù bộ chỉnh nằm trong khung nào.
### Cải thiện
- **Số đếm cạnh mỗi project là của đúng danh sách đang xem.** Trang Trò chuyện chỉ đếm chat của NAOSO, lịch sử cộng sự chỉ đếm chat của cộng sự đó. Mỗi nơi nhớ project đã chọn riêng.
- **Dễ nhìn hơn.** Bảng chọn kênh ở trang Chatbot dùng đúng logo Zalo, mỗi kênh có dải tiêu đề riêng tách khỏi danh sách nick. Trên điện thoại, nút mục lục ≡ của cộng sự nằm cùng hàng với tên, không còn đè lên tin nhắn đầu.
- **Cảm xúc trợ lý thả lên tin nhắn hiện như Zalo.** Thay cho chip dài "emoji + tên" dưới bong bóng, giờ là một viên nhỏ trên mép bong bóng gồm emoji và số người thả. Rê chuột (điện thoại: chạm) vào viên là hiện thẻ gọn, mỗi dòng một emoji và tên trợ lý. Áp cho cả trang Trò chuyện và trang Nhóm.

## [1.85.0] - 2026-12-01
### Thêm mới
- **Dòng trạng thái trên cùng.** Viên "đang chạy ngầm" dời từ trên khung nhập lên khoảng trống giữa thanh trên cùng, dài hết dòng, trang nào cũng thấy. Bấm vào thì danh sách việc thả xuống, mỗi việc một dòng. Việc kẹt hiện tam giác vàng kèm nút bật tự vận hành ngay tại chỗ.
- **Tin mới trượt xuống phủ dòng đó vài giây,** chỉ có chữ, bấm vào là mở. Chỉ tin cần bạn mới trượt. Kết quả của hội thoại đang mở thì không trượt, vì nó đã hiện trong khung chat. Từ 3 tin trở lên thì gộp thành một dòng.
- **Đếm ngược lịch hẹn.** Từ lúc nhắc tới lúc bắt đầu, dòng hiện "Họp nhóm K9 · 19:30 · còn 12 phút". Nhắc nhở của Việc của tôi bấm vào là mở đúng việc đó.
### Sửa lỗi
- **Máy Windows đăng nhập Claude Code được trở lại.** Bấm **Kết nối Claude** không còn báo "Máy này không chạy được bước lấy token tự động": trên Windows nút này đăng nhập claude.ai đầy đủ, tài khoản phụ cũng vậy. Token dự phòng vẫn dán được bằng nút **Dán token**.
- **Claude Code cũ tự được cập nhật lúc đăng nhập.** Máy còn Claude Code cũ hơn 2.1.126 thì thẻ báo dòng vàng, và bấm Kết nối Claude là NAOSO cập nhật trước rồi mới đưa link, kể cả khi tắt tự cập nhật mỗi ngày.
- **Thẻ không còn kẹt ở "Chưa đăng nhập" vì Claude Code quá cũ.** Không hỏi được trạng thái thì thẻ nói là chưa kiểm được, không báo nhầm là đã đăng xuất.
- **Bước 1 hỏng thì có lối ra.** Đăng nhập claude.ai không xong thì cạnh lời báo có nút **Dùng token thay**, Claude Code vẫn chạy được.
- **Việc nền chạy bằng ChatGPT đọc ghi được file trên VPS cài thẳng (không Docker).** Ubuntu 24.04 chặn rào sandbox riêng của Codex y như trong Docker, nên mọi lệnh đọc ghi file của nó đều hỏng. `install.sh` nay chạy thử rào đó, và chỉ khi rào hỏng mới ghi `NAOTA_CODEX_SANDBOX=off` vào `.env`, kèm lời nói rõ đánh đổi. Giá trị bạn đã tự đặt thì giữ nguyên.
- **Cài NAOSO trên Windows không còn dừng ở bước 4 với lỗi "Failed building wheel for cryptography".** Thư viện cryptography giờ chỉ có bản dựng sẵn cho Python 64-bit, nên máy có sẵn Python 32-bit hay bản ARM thì bước cài thư viện luôn hỏng, chạy lại Setup cũng vậy. Setup nay chỉ nhận Python 64-bit: máy chỉ có bản khác thì cài thêm Python 3.12 64-bit riêng cho NAOSO (bản cũ để nguyên), và tự dựng lại thư mục `.venv` hỏng từ lần cài trước. Cài thư viện, cả lúc cập nhật, cũng ưu tiên bản dựng sẵn.
- Hộp thư tự lấy tên hiển thị từ hồ sơ Zalo cho chat riêng còn trống tên, kể cả khi khách chưa nhắn lại.
### Cải thiện
- **Chuông thông báo gộp một danh sách, có nút lọc.** Bỏ ba tab Của tôi, Tin tức, Bộ lọc. Tin xếp theo Hôm nay, Hôm qua, Trước đó; bấm "Tất cả" để xem riêng Cần bạn xử lý, Kết quả việc, Nhắc hẹn hoặc Tin từ NAOSO, mỗi loại kèm số tin chưa đọc.
- **Mỗi tin một cột, chữ chạy hết bề ngang,** dễ đọc trên điện thoại. Loại tin chỉ là một chấm màu nhỏ: đỏ cần bạn, xanh lá kết quả, xanh dương nhắc hẹn, tím tin từ NAOSO. Tin cần bạn có nút chính ngay trên thẻ, như "Trả lời khách".
- **Nút ⋯ trên mỗi tin** gom các việc phụ: đánh dấu đã đọc, "Tin này có ích", "Không cần báo loại này" (NAOSO Core vẫn học từ đó), xoá. Tin NAOSO Core đã lọc bớt và cài đặt bộ lọc nằm cuối menu lọc. "Đọc hết" đọc đúng loại đang xem.
- **Thông báo "rào sandbox của Codex không khởi động được" chỉ đúng cách sửa.** Câu cũ chỉ bảo "đặt biến môi trường" và gọi mọi máy là container. Câu mới nói thêm dòng nào vào tệp `.env`, khởi động lại NAOSO, và tắt rào thì đánh đổi gì. Tài liệu cũng bỏ lời dặn sai "chạy ngoài Docker thì để auto".
- **Chuông chỉ còn biểu tượng** ở mọi màn hình, nhường chỗ cho dòng trạng thái.

## [1.84.0] - 2026-11-30
### Thêm mới
- **Biết trước khi kết nối Facebook hết hạn.** Thẻ kết nối Facebook Trang và Meta Ads giờ ghi đăng nhập dùng được tới ngày nào. Còn dưới 7 ngày thì chuông báo một lần và thẻ hiện sẵn nút Kết nối lại, thay vì các công cụ đột nhiên báo lỗi.
- **Thẻ Muse cho gõ thêm tên model.** Muse Gateway có thể chạy model không có trong danh sách nó công bố, ví dụ `muse-wonder-1.0`. Mở menu của thẻ Muse, chọn Muse Gateway, gõ tên model (cách nhau bằng dấu phẩy) rồi lưu: model hiện ngay trong ô chọn model.
### Sửa lỗi
- **Đồng bộ brain lớn với GitHub không còn bị cắt sau 30 giây.** Các bước git chạy cả cây thư mục nay có tới 15 phút, nên lần đồng bộ đầu của brain nhiều file chạy xong được. Nếu vẫn quá giờ, lỗi nói rõ bước nào và cần làm gì.
- **Sao lưu nhẹ hơn.** Thư mục tạm (tmp, temp, node_modules, cache) và bản chép skill trong `.claude/skills` mà NAOSO tự dựng lại từ `skills/` không còn được đẩy lên. Skill cũ chỉ nằm ở `.claude/skills` vẫn được sao lưu.
- **Nhóm cần duyệt không còn bắt bạn duyệt những file NAOSO tự ghi.** Lượt NAOSO tự lưu brain (tự học, đồng bộ GitHub) và cấu hình kết nối của Antigravity, Grok không còn bị tính là thành viên đã sửa file chạy mã. Ai khác sửa vào đó thì vẫn bị chặn như cũ.
- **"Cần bạn" không còn đếm trùng.** Một việc nhóm đang chờ bạn chỉ hiện ở cộng sự mà việc đó thật sự chờ, không nhân lên cho mọi thành viên.
### Cải thiện
- **Sao lưu lỗi hai lần liên tiếp thì báo lên chuông**, mỗi ngày một lần, kèm lỗi gần nhất. Đồng bộ lại được thì thông báo tự đánh dấu đã đọc.
- **ChatGPT tự nhận kết quả NAOSO làm xong lúc nó đã thôi chờ.** Lần tới ChatGPT (hay AI nào nối qua NAOSO Gate) gọi bất kỳ công cụ nào của NAOSO, kết quả còn chưa đọc tự đi kèm, nên chủ không cần nhắn đúng câu "xem kết quả NAOSO" nữa.
- **ChatGPT chờ NAOSO lâu hơn trước khi thôi.** Mỗi lần hỏi kết quả chờ 45 giây thay vì 25 giây, và ChatGPT được dặn chờ tới khoảng 20 phút thay vì 10 phút, nên việc dài ít khi bị bỏ dở giữa chừng.
- **Duyệt một lần cho cả việc khi chỉ là đọc trang web.** Trong nhóm cần chủ duyệt, chủ đã duyệt cho đọc một trang web công khai thì các bước sau của cùng việc đọc lại trang đó không phải hỏi lại. Thẻ duyệt ghi rõ "chỉ đọc, duyệt cho cả việc".
- **Hành động thật vẫn duyệt từng lần.** Gửi tin, đăng bài, đặt đơn, sửa file hay chạy lệnh vẫn chỉ được làm đúng một lần ở đúng bước đã duyệt.
- **Tin báo nghiệm thu trượt nói rõ hơn.** Tin có file kết quả, tối đa ba chỗ chưa đạt và điều bạn cần quyết. Nếu máy đã tự sửa một lần mà vẫn trượt, tin gợi ý gửi lại kèm một câu chỉ dẫn.

## [1.83.0] - 2026-11-30
### Thêm mới
- **Khách nhắn từ quảng cáo Facebook thì Hộp thư hiện thẻ bài quảng cáo.** Đầu cuộc chat có ảnh và chữ của bài quảng cáo khách vừa bấm. Bấm thẻ để mở bài trên Facebook, bấm nút bình luận để xem các bình luận dưới đúng bài đó ngay trong Hộp thư. WhatsApp cũng có thẻ này.
### Sửa lỗi
- **ChatGPT (Codex) thấy lại đủ tool của NAOSO trên máy Windows.** Bản cài Windows đặt Codex ở thư mục riêng, mà NAOSO lại ghi cấu hình kết nối vào chỗ khác nên Codex và việc nhóm chạy bằng Codex không gọi được tool nào.
- **Truy cập từ xa bằng Tailscale trên macOS không còn báo nhầm "chưa đăng nhập".** Khi NAOSO chạy nền, ứng dụng Tailscale nay trả lời đúng trạng thái.
- **Kết nối Facebook Trang không còn hỏng sau vài giờ.** Khi Facebook từ chối cấp mã dài hạn, NAOSO báo rõ lý do ngay lúc kết nối thay vì lặng lẽ dùng mã chỉ sống 1-2 giờ.
- **Bot không còn hỏi lại "anh muốn lấy loại nào" khi khách đến từ quảng cáo.** Trước đây NAOSO chỉ biết tên quảng cáo trong trình quản lý (kiểu "Quảng cáo Lượt tương tác mới"), nay đọc nội dung bài quảng cáo và đưa vào mọi lượt trả lời của cuộc chat đó, kể cả khi bấm A.I. trả lời từ Hộp thư.
- **Thông báo không còn bị biến thành nhiệm vụ trong tab Của tôi.** Webhook (đơn POS mới), bot khách (khách Messenger mới) và việc chạy nền từng "báo" bằng cách thêm việc kiểu "Xử lý đơn mới..." vào tab Của tôi. Nay tab đó chỉ nhận việc khi chính bạn giao trong lúc chat; tin cần báo đi vào chuông thông báo như bình thường.
- **Cộng sự chạy Muse dùng đúng model đã chọn.** Trước đây mọi lượt đều bị ép về `muse-1`, nên cộng sự đặt `muse-wonder-1.0` gọi tool không được và việc nhóm báo lỗi "bỏ qua tool bắt buộc".
- **Muse gọi tool ổn định hơn.** Khi Muse trả lời bằng một khối JSON trần ở cuối câu thay vì khối quy ước, NAOSO vẫn nhận ra lệnh gọi tool, miễn là tên tool nằm trong danh sách được cấp.
- **Danh sách model của thẻ Muse lấy từ gateway**, nên model nào gateway công bố thì chọn được trên trang Model.
- **Bot Zalo mất đăng nhập giờ báo rõ "đăng nhập lại bằng mã QR".** Trước đây thẻ bot chỉ hiện một dòng lỗi bị cắt cụt kết thúc ở chữ "No", vì lý do thật nằm sau một dòng cấu hình dài và bị bỏ mất.
### Cải thiện
- **Mức suy nghĩ mặc định giờ là High.** Thẻ model mới đấu vào, chat chính, việc nền, NAOSO Core và trợ lý chưa chọn mức đều nghĩ ở High, nên câu trả lời tốt hơn ngay từ đầu.
- **Mức Off cũ được nâng lên High một lần.** Off trước đây phần lớn là mặc định chứ không phải bạn chọn. Muốn nhanh hơn thì chọn lại Off ở chip Effort, NAOSO sẽ giữ nguyên lựa chọn đó.

## [1.82.0] - 2026-11-30
### Thêm mới
- **Bot chatbot gửi được ảnh sản phẩm lấy từ POS hoặc công cụ nguồn hàng.** Khách xin ảnh thì bot tra sản phẩm trong công cụ đã nối, rồi gửi ảnh mà công cụ đó trả về. Không có nguồn nào có ảnh thì bot nói thẳng là chưa gửi được ảnh, không hứa gửi sau. Bot chỉ gửi link ảnh do chính công cụ tra cứu hoặc tài liệu của nó đưa ra, không bao giờ tải link mà khách từng gõ.
### Sửa lỗi
- **Tick "Đọc số liệu bài viết" ở Kết nối Meta không còn bị lỗi khó hiểu.** Facebook báo "Invalid Scopes: read_insights" khi app Meta chưa thêm quyền này. Nút (i) nay chỉ đúng từng bước thêm quyền trong app Meta, và NAOSO nhắc ngay dưới nút Đăng nhập khi gặp lỗi đó.
- **Thẻ hiện ra khi rê chuột lên avatar không còn số thừa ở góc dưới.** Số tin chưa đọc vẫn nằm trên avatar ở cột.
- **Thẻ Muse ở trang Model ngăn nắp lại.** Ô tên tài khoản và ô dán cookie kéo hết bề ngang thẻ, nút Kết nối Muse nằm bên phải ngang mép trên ô cookie, giống các thẻ model khác. Trên điện thoại nút xuống dòng dưới.
- **Cuộc chat Zalo bật mã hoá đầu cuối không còn hiện chuỗi ký tự lạ.** Zalo chỉ cho app trên máy đã bật mã hoá đọc những tin này, nên Hộp thư nay hiện "Tin nhắn mã hoá đầu cuối: chỉ xem được trong app Zalo". Bot không trả lời những tin đó nữa và không báo nhầm "có người gọi A.I.". Tin đã lưu từ trước cũng được đổi lại khi NAOSO khởi động.
### Cải thiện
- **Tab Lịch sử và Công việc có chấm đỏ.** Lịch sử có chấm khi cuộc chat khác của cộng sự còn tin chưa đọc, Công việc có chấm khi có việc cần bạn.
- **Kết nối Claude giờ làm 2 bước liền nhau.** Bước 1 đăng nhập claude.ai đầy đủ, nên Gmail, Lịch, Drive... đã thêm trên claude.ai chạy được ngay. Bước 2 tự hiện ra để lấy token dài hạn làm dự phòng, lúc này claude.ai đã đăng nhập sẵn nên chỉ cần bấm Authorize.
- **Bỏ qua bước 2 vẫn được nhắc.** Thẻ hiện dòng vàng "Chưa có token dự phòng" kèm nút lấy token, và chuông nhắc một lần, để phiên đăng nhập hết hạn không làm bot và việc nền dừng.
- Mac và Windows giữ cách cũ: token là đường vào duy nhất.

## [1.81.0] - 2026-11-29
### Thêm mới
- **Trí nhớ cộng sự tìm theo nhu cầu.** Cộng sự có bộ nhớ lớn không còn nạp nguyên file vào mỗi lượt. Luôn nạp: phần mở đầu, mục "Luật chủ dặn", mục tên bắt đầu bằng "Luật" hay "Quy tắc", mục tên kết thúc bằng "(luôn nạp)", kèm một bản đồ những gì có trong trí nhớ. Phần còn lại và tài liệu đính kèm được tìm theo từng tin nhắn (chat riêng mọi engine, Telegram, CLI, bước quy trình, lượt nhóm), và trợ lý tự tra thêm bằng công cụ mới `naota_recall`. Trí nhớ 3 MB vẫn chỉ tốn khoảng 1.500 ký tự trong prompt, mỗi lần tìm dưới 40 mili giây. Bộ nhớ dưới 12.000 ký tự chạy y như cũ.
- **Học lúc ghi.** Mỗi đoạn trí nhớ mới được model nền rẻ đọc ngầm một lần, ghi thêm câu hỏi nó trả lời và các cách gọi khác, nên hỏi bằng từ khác vẫn tìm ra. Có trần số lượt mỗi ngày, tắt được bằng `agent_recall.enrich: false`.
- **Tab "Đã học" của cộng sự** hiện trí nhớ đang được tìm theo nhu cầu, và cảnh báo khi luật luôn nạp đã quá dài cần gộp lại.
### Sửa lỗi
- **Antigravity không còn mất câu hỏi khi ngữ cảnh quá dài.** Cộng sự có bộ nhớ lớn (vài chục KB) chạy bằng Antigravity từng trả lời "yêu cầu bị cắt mất, gửi lại giúp em" dù câu hỏi rất ngắn, vì `agy` cắt phần cuối tin nhắn đầu, đúng chỗ câu hỏi nằm. Nay tin nhắn dài thì câu hỏi mới nhất được chép thêm lên đầu, nên cắt kiểu gì model vẫn thấy và trả lời luôn.
- **Sửa bot thấy đủ mọi kênh đã nối.** Phần chọn kênh khi tạo hoặc sửa chatbot trước đây chỉ hiện kênh của brain đang mở, nên Fanpage hay bot nối ở brain khác không chọn được. Giờ brain nào cũng thấy mọi kênh; kênh đang có bot khác trực vẫn hiện mờ kèm tên bot và brain. Tick một kênh của brain khác vào bot thì kênh đó chuyển sang brain của bot, để hộp thư của brain đó thấy các cuộc chat bot đang trả lời.
- **Brain nào cũng thấy đủ Fanpage đã nối.** Trước đây thẻ Facebook Messenger và Threads ở trang Kết nối chỉ hiện tài khoản của brain đang mở, nên brain này thấy Trang này, brain kia thấy Trang khác. Giờ mọi brain thấy cùng một danh sách Trang, tài khoản Threads và app đã lưu. Trang mới nối vẫn ghi theo brain đang mở.
- **Khung nháp ở Hội thoại gọn hơn.** Khi bạn ra lệnh cho NAOSO soạn câu trả lời, khung nháp trước đây chép lại nguyên văn lệnh ở dòng tiêu đề, trên điện thoại chiếm gần nửa màn hình. Giờ tiêu đề chỉ ghi "NAOSO soạn theo lệnh của bạn", lệnh gốc vẫn xem được khi rê chuột vào dòng này.
### Cải thiện
- **Chỉ mục trí nhớ của NAOSO cập nhật tăng dần.** Thêm hay sửa một ghi nhớ chỉ đọc lại đúng file đó thay vì dựng lại toàn bộ (5.000 ghi nhớ: từ 2,8 giây xuống 0,3 giây), và gõ không dấu cũng tìm ra chữ có "đ".

## [1.80.0] - 2026-11-29
### Thêm mới
- **NAOSO đọc được số liệu Fanpage và từng bài** (lượt xem, người xem, tương tác, lượt theo dõi, click) bằng Trang đã nối ở thẻ Facebook Messenger, không cần kết nối riêng. Cần tick "Đọc số liệu bài viết" khi nối Trang.
- **Supabase ở mức Chỉ đọc chạy được câu SELECT** khi kết nối là máy chủ MCP chính thức của Supabase có `read_only=true`. Câu ghi, nhiều câu một lúc hay hàm có tác dụng phụ vẫn bị chặn.
- **NAOSO trên Windows tự bật lại khi server chết hoặc treo.** Một tác vụ nền kiểm NAOSO mỗi phút, ba lần không trả lời liên tiếp thì khởi động lại, khoảng 3 phút là chạy lại.
- **Tắt chủ động thì watchdog đứng yên.** Sau `stop-naota.bat` nó chờ tới khi bạn bật lại, và cũng không chen ngang lúc đang cập nhật.
- **Không phải gõ lệnh:** máy đang bật "Tự bật NAOSO khi mở máy" tự có watchdog sau khi cập nhật, tắt mục đó thì watchdog cũng tắt theo. Gỡ hẳn bằng `naota-watchdog.bat uninstall`.
### Bảo mật
- **Kết nối MCP tự thêm ở mức Chỉ đọc không còn chạy được tool đổi dữ liệu có tên lạ** như `apply_migration`, `reset_branch`, `pause_project` (trước đây bị nhận nhầm là tool đọc).

## [1.79.0] - 2026-11-29
### Thêm mới
- **Bấm thông báo "bot cần người thật" là mở thẳng cuộc chat của khách** ở trang Hội thoại, không phải tự đi tìm trong lúc khách chờ.
- **Mọi bot đều có ô "Câu khó ở chat riêng: im lặng và báo tôi"**, kể cả bot Messenger và Zalo OA. Trước đây chỉ bot có nhóm mới bật được, và bấm Lưu form còn làm mất thiết lập này.
- **Bot chờ khách nhắn xong rồi mới trả lời một lần** trên mọi kênh (Messenger, Zalo OA, Telegram, WhatsApp...), như Zalo cá nhân đã làm. Khách bấm vài nút trả lời nhanh liền nhau thì nhận một tin gộp. Số giây chỉnh ở form bot, mặc định 5.
- **Tắt được dòng công cụ "⚙ ... · 12s"** dưới câu trả lời trên Telegram, Zalo và mọi kênh chat của bạn, bằng một ô ở trang Kênh.
- **Đổi tên cuộc chat ngay trong Chatbot.** Mục "Đổi tên" ở menu "..." và nút bút chì cạnh tên trong khung Thông tin.
- **Tên đồng bộ hai chiều với Zalo.** Đổi tên nhóm trong NAOSO thì nhóm trên Zalo đổi theo, đổi tên khách thì NAOSO đặt tên gợi nhớ cho người đó trên Zalo. Sửa tên nhóm hay tên gợi nhớ trên Zalo thì NAOSO cũng tự đổi theo.
- **Nhóm Telegram cũng đổi được tên từ NAOSO** khi bot là quản trị viên. Kênh khác (Messenger, Zalo OA, Slack...) không cho đổi tên qua API nên tên chỉ đổi trong NAOSO, và vẫn tự theo khi kênh báo một tên mới.
### Cải thiện
- **Nút "NAOSO soạn" và "Gửi" chỉ còn biểu tượng,** rê chuột vào là hiện tên, cho khung chat gọn hơn.

## [1.78.0] - 2026-11-28
### Thêm mới
- **Kênh của gói có logo riêng.** Gói khai `logo_svg` là kênh hiện đúng logo ở trang Chatbot và Hội thoại. Logo được lọc sạch, chỉ giữ hình vẽ, bỏ script và liên kết ngoài.
- **Form thêm tài khoản theo khai báo của gói.** Gói khai `TOKEN_FORM` (ô chữ, mật khẩu, danh sách chọn tải từ gói) thay cho một ô token trơn, có nút Tạo và Sao chép cho mã bí mật. Ô bí mật không bao giờ được đưa vào đường dẫn webhook. Form hiện ở cả lúc thêm lẫn lúc sửa tài khoản.
- **Cảnh báo trả lời trùng.** Messenger đã trả lời Facebook và Instagram. Kênh của gói nối lại hai mạng đó thì các lựa chọn này để trống sẵn, chọn vào sẽ hiện cảnh báo rõ, và phải tích xác nhận mới lưu được. Máy chủ cũng chặn nếu chưa xác nhận. Tài khoản cũ vẫn lưu lại được, nhưng đổi sang tài khoản khác trên mạng đã có kênh lõi thì cũng phải xác nhận.
### Sửa lỗi
- **Lịch do việc nền tạo không còn chen vào cuộc trò chuyện chẳng liên quan.** Trước đây, khi một luồng việc nền (ví dụ xử lý đơn POSCake) tạo lịch nhắc trong lúc bạn đang chat chuyện khác, khung chat đó hiện các dòng "Đã tạo lịch · Hoàn tác", rồi tới giờ lại nhận cả thẻ "Nhắc hẹn". Giờ dòng "Đã tạo lịch" chỉ ghi những gì chính cuộc trò chuyện đó tạo, còn kết quả của lịch việc nền về hộp thư và NAOSO Core thay vì khung chat đang mở.
- **Lịch tới giờ đã chạy hoặc bị tạm dừng không còn hiện thành "Đã gỡ lịch".** Chỉ lịch mà cuộc trò chuyện huỷ mới có dòng đó.
- **Chấm đỏ chưa đọc của cộng sự khớp với lịch sử hội thoại.** Trước đây mở một hội thoại bất kỳ của cộng sự là số chưa đọc trên thẻ biến mất, trong khi các hội thoại khác của cộng sự đó vẫn còn chấm đỏ, và chấm đỏ ở mục Cộng sự trên menu trái không chỉ ra được cộng sự nào. Nay số trên thẻ đếm đúng các hội thoại còn chấm đỏ, kể cả cộng sự đang mở.
- **Quy trình cũng có số chưa đọc**, và tab Cộng sự hoặc Quy trình có chấm đỏ khi bên trong có hội thoại chưa đọc.
- **Cộng sự có tin chưa đọc được kéo lên nhóm "Chưa đọc"** ngay dưới nhóm đã ghim, không còn bị giấu trong nhóm đang thu gọn hay ở trang sau. Bộ lọc đang ẩn một mục chưa đọc thì nút lọc hiện chấm đỏ.
- Chấm đỏ của mục Cộng sự trên menu trái không còn sáng vì hội thoại của cộng sự đã xoá hay của trang Coding cũ.
### Cải thiện
- **Thêm Fanpage không cần dán lại App secret.** Thẻ Facebook Messenger hiện các app đã dùng cho Trang đang nối. Bấm một app, để trống App secret rồi Đăng nhập Facebook là chọn thêm được Trang khác; NAOSO tự dùng App secret đã lưu. Danh sách chọn đánh dấu Trang đã nối và chỉ tick sẵn Trang mới, kèm hướng dẫn bấm Chỉnh sửa quyền truy cập khi Facebook chỉ trả lại Trang cũ.

## [1.77.0] - 2026-11-28
### Thêm mới
- **Mỗi trợ lý nhớ mức suy nghĩ bạn chọn khi chat.** Đổi mức suy nghĩ ở khung chat với một trợ lý là chat mới, và các chat chưa chọn mức riêng với trợ lý đó, cũng dùng mức này. Cửa sổ nào bạn đã chọn mức riêng thì giữ nguyên. Việc nền của trợ lý vẫn theo mức trong cài đặt.
- **Một chạm về lại cài đặt của trợ lý.** Dòng "Theo model và mức suy nghĩ trong cài đặt của trợ lý" trong bảng chọn model gỡ cả hai ghim cùng lúc.
- **Mỗi trợ lý nhớ model bạn chọn khi chat.** Đổi model ở khung chat với một trợ lý là trợ lý đó ghim luôn model ấy cho chat: mở chat mới hay quay lại chat cũ với trợ lý đều chạy model vừa chọn. Việc nền của trợ lý (nhắc hẹn, loop, Kanban, team, quy trình, bot) vẫn chạy model trong cài đặt. Bảng chọn model có dòng "Theo model trong cài đặt của trợ lý" để gỡ ghim.
- **Trợ lý mới tự được chọn model hợp việc.** Trợ lý tạo trong chat, cài từ Chợ ứng dụng, tạo ở trang Cộng sự hay trong nhóm chat mà để "Mặc định" thì NAOSO chọn trên thẻ đầu tiên trong Thứ tự dùng: việc nặng như code, dữ liệu, tài chính dùng model mạnh; marketing, bán hàng, chăm sóc khách dùng model vừa; dịch, ghi chú, nhắc lịch dùng model nhẹ. Claude chọn giữa Opus, Sonnet, Haiku; ChatGPT, Antigravity và Grok Build chọn trong đúng danh sách model của tài khoản. Dòng báo dưới câu trả lời ghi rõ model đã chọn, đổi lại lúc nào cũng được.
- **Chat dài quay lại sau hơn 1 giờ nghỉ không còn đọc lại cả mạch.** Bộ nhớ đệm của Claude Code và ChatGPT chỉ sống khoảng 1 giờ. Khi nó đã nguội và mạch cũ to gấp đôi trở lên so với một mạch mới mồi từ bản ghi hội thoại, NAOSO mở mạch mới và báo một dòng trong chat, đỡ được phần lớn số token phải ghi lại. Chat đang bật Giữ ấm bộ nhớ đệm thì giữ nguyên mạch.
- **Trang Mức dùng có bảng "Vì sao tốn token (Claude)".** Đếm từ từng lượt gọi Claude Code đã ghi trên máy: số lần và số token mất vì cache nguội, vì đổi model giữa chat, và phần token nằm ở các lượt có ngữ cảnh trên 200k. Cache nguội ngốn từ 5% token vào trở lên thì phần Đề xuất cảnh báo.
### Cải thiện
- **NAOSO thấy đủ mọi skill.** Trước đây danh sách skill trong prompt chỉ chứa khoảng 20 skill (bộ não 44 skill thì 23 skill bị ẩn). Giờ prompt nêu tên mọi skill, gọn và cố định nên không làm mất cache.
- **Chọn skill theo trọn mô tả, không còn cắt 150 ký tự.** Mỗi lượt NAOSO chấm mọi skill theo câu bạn vừa gõ, rồi đưa vài skill khớp nhất kèm mô tả đầy đủ cho model. Đo trên hai bộ thử: chọn đúng 95-96%, cách cũ 23-64%.
- **Mô tả skill được dài tới 1.024 ký tự** (chuẩn Agent Skills), nên skill nhập từ Anthropic hay kho khác dùng nguyên văn. Cảnh báo "Mô tả dài quá" trên trang Kỹ năng chỉ còn hiện khi quá 1.024.
- **NAOSO tự học cách bạn gọi skill.** Câu nào gợi ý bỏ sót mà sau đó skill vẫn được dùng thì lần sau nói tương tự là tìm ra ngay. Model cũng tìm được skill theo việc cần làm qua `naota_use_skill(find=...)`, tìm tool và `naota_code`. Phần thử mô tả skill (Duyệt đề xuất cải tiến skill) cũng chấm theo cách chọn mới.

## [1.76.0] - 2026-11-28
### Thêm mới
- **Muse của Meta có thẻ riêng trên trang Models.** Mở "Kết nối thêm nhà cung cấp", chọn Muse, đặt tên, dán cookie tài khoản, bấm Kết nối Muse. Muse vào Thứ tự dùng như ChatGPT hay Claude, kéo làm dự phòng hoặc chọn làm Model việc nền.
- **Nhiều tài khoản Muse trên một thẻ.** Mỗi tài khoản một dòng: tắt, bật, dán cookie mới khi hết phiên, gỡ. Cần Muse Gateway chạy trên máy bạn hoặc trong Docker cạnh NAOSO.
- **Muse làm được việc nền.** Muse không tự gọi công cụ, nên NAOSO dạy nó gọi bằng chữ: đọc, ghi file trong bộ não và dùng các kết nối như mọi bộ não khác. Đây là đường không chính thức, tài khoản dùng kiểu này có thể bị Muse khoá.
### Sửa lỗi
- **NAOSO lại chạy được trên Windows dùng Python 3.15.** Máy Windows chạy Python 3.15 chết ngay lúc khởi động, nên nút Cập nhật tự lùi về bản cũ. Bản vá giữ cổng mở trên Windows giờ nhận đúng tham số mới của Python 3.15, và gặp một bản Python lạ hơn nữa thì tự đứng ngoài, server vẫn chạy bình thường.
- **Máy nào đã vá tay theo hướng dẫn cũng cập nhật bình thường.** Nếu trình cập nhật báo xung đột ở `server/accept_guard.py`, bỏ sửa đổi riêng ở file đó rồi bấm Cập nhật lại.
### Cải thiện
- **Cập nhật hỏng thì nói rõ vì sao.** Bản mới không khởi động được thì trình cập nhật đọc log của chính lần khởi động đó trước khi lùi về, ghi các dòng cuối vào update.log và hiện dòng lỗi ngay trên màn hình Cập nhật, thay vì chỉ báo "Bản mới lỗi".

## [1.75.0] - 2026-11-27
### Sửa lỗi
- **Kết nối thêm trên claude.ai (Gmail, Lịch, Drive...) dùng lại được khi Claude Code chạy bằng token dài hạn.** Token từ `claude setup-token` chỉ được Claude Code cho quyền gọi model, không kéo được kết nối claude.ai. Nay nếu máy còn phiên đăng nhập claude.ai đầy đủ, NAOSO chạy bằng phiên đó để có đủ kết nối, còn token giữ làm dự phòng: phiên hết thì lượt đó tự chạy lại bằng token, bot và việc nền không dừng. Thẻ Claude Code ở trang Models nói rõ kết nối claude.ai đang bật hay tắt, kèm nút Bật kết nối claude.ai để đăng nhập lại một lần.
- **Đăng nhập ChatGPT bằng trình duyệt xin đủ quyền như Codex.** Trước đây thiếu quyền dùng app và kết nối của ChatGPT nên Codex không thấy chúng. Ai đã đăng nhập theo đường này thì đăng nhập lại một lần để có đủ.
- **Hết lỗi console khi rời trang Việc và trang Kỹ năng.** Bộ tự làm mới của trang Việc không còn chạy tiếp sau khi trang đã đóng, và trang Kỹ năng không còn lỗi khi khung hiển thị chưa có trên màn hình.
- **NotebookLM không còn mất đăng nhập sau vài giờ.** Phiên bạn dán giờ được lưu vào file riêng của kết nối, chỉ máy bạn đọc được, nên cookie Google đổi định kỳ được giữ lại. Kết nối đang có tự chuyển sang cách này ở lần chạy tới, không cần dán lại.

## [1.74.0] - 2026-11-27
### Thêm mới
- **Chọn mic và loa cho cuộc gọi.** Trong Cài đặt, mục Giọng nói, chọn mic và loa ngay cạnh nút Thử mic, Thử loa. Rút thiết bị đã chọn ra thì NAOSO tự dùng cái mặc định của máy. iPhone và Safari tự chọn loa nên chỉ có ô chọn mic.
- **Bot hỏi người phụ trách rồi báo lại khách.** Khách hỏi điều chỉ người thật biết (giá, còn hàng không, lịch trống, ngày giao), bot nhắn câu hỏi kèm một mã ngắn cho người phụ trách và báo khách là đang kiểm tra.
- **Người phụ trách trả lời là khách nhận được ngay.** Trả lời vào tin của bot, hoặc nhắn kèm mã, bot tự báo lại khách đúng cuộc chat bằng giọng của bot và ghi vào Hộp thư. Câu hỏi 24 giờ chưa ai trả lời thì hết hạn.
- **Chọn người phụ trách ở form bot.** Một ô mới, chọn từ các cuộc chat Zalo cá nhân hoặc Telegram mà bot đang trực. Bot cần ở mức Toàn quyền; chưa chọn ai thì bot chạy y như cũ.
- **Bot nhớ mình đang chờ khách trả lời.** Bot hay nhân viên hỏi một khách trong nhóm, khách trả lời sau cả tiếng đồng hồ (kể cả không có dấu hỏi, như "7kg e ơi") thì bot vẫn biết đó là câu trả lời và xét để đáp lại.
- **Bot nhắn nhiều tin ngắn trên Messenger, Zalo OA và Telegram,** như đã làm trên Zalo cá nhân. Bình luận dưới bài đăng vẫn là một câu trả lời.
- **Chỉnh được khoảng cách giữa hai lần báo chuông** ở form bot (chế độ Tự đánh giá): để trống là 10 phút, đặt 0 thì lần nào cũng báo.
### Sửa lỗi
- **Bot nhớ đủ cả cuộc chat.** Tin nhân viên nhắn từ app Zalo OA, hộp thư Fanpage hay Hộp thư của NAOSO giờ bot đều đọc được, kể cả cuộc chat do nhân viên mở lời trước. Trước đây bot trả lời như chưa biết gì.
- **Không còn gửi trùng.** Ảnh, file hay câu trả lời đã gửi qua công cụ trong lượt thì cuối lượt không gửi lại lần nữa, ở mọi kênh.
- **Không còn mất chuông báo chủ.** Khách nhắn thêm câu khó trong lúc chờ thì NAOSO gom lại báo một lần khi hết quãng chờ, kèm số tin và tin mới nhất, trừ khi bạn đã trả lời khách rồi.
- **Việc nền cần bạn thì hỏi bạn, không lặng lẽ chạy lại.** Bước quy trình kiểm mãi không đạt, hay quy trình đang chờ bạn duyệt, giờ thành một câu hỏi ở trang Nhiệm vụ và trên chuông. Bạn trả lời là việc chạy tiếp.
- **Nhắc hẹn và loop tạo trong chat với trợ lý chạy bằng đúng model và mức suy nghĩ của trợ lý đó.** Lượt kiểm chứng của loop vẫn dùng model việc nền.
- **ChatGPT biết các mức suy nghĩ ngay sau khi NAOSO khởi động lại**, không phải đợi mở trang Models.
- **NAOSO trên Windows không ngốn CPU khi cổng nhận kết nối lỗi liên tục.** Mỗi lần lỗi NAOSO đợi một chút rồi mới thử lại.
### Cải thiện
- **Messenger báo khi tin của khách không về.** Page nhắn cho nhiều người mà NAOSO không nhận được tin nào của họ thì thẻ bot hiện cảnh báo: có thể Meta chỉ chuyển tin của người có vai trò trong app, cần xin quyền nâng cao cho pages_messaging. Cảnh báo tự tắt khi tin của một khách thường về tới.

## [1.73.0] - 2026-11-27
### Sửa lỗi
- **Mỗi cửa sổ chat giữ model và mức suy nghĩ riêng.** Đổi ở cửa sổ này không còn kéo cửa sổ khác, trang Models hay file của trợ lý đổi theo. Chat riêng với trợ lý chạy theo mức của chính cửa sổ đó, chưa chọn thì theo cài đặt của trợ lý.
- **Chọn model trong khung chat không còn đảo Thứ tự dùng.** Trước đây thẻ vừa chọn tự nhảy lên đầu thành model chính. Giờ thứ tự chỉ đổi ở trang Models, và việc chỉ chuyển xuống thẻ dự phòng bên dưới khi thẻ trên hết lượt.
- **Việc nền đi đúng Thứ tự dùng.** Bắt đầu từ model việc nền đã cài; hết lượt thì xuống model chính, rồi dự phòng 1, 2... Trước đây model chính bị đẩy xuống cuối.
- **Khi một thẻ hết lượt, thẻ chạy thay dùng đúng mức suy nghĩ đã đặt cho nó** ở trang Models, trong chat, chat trợ lý, team và chatbot.
- **Trợ lý làm việc tự động giữ đúng mức suy nghĩ của mình.** Lượt team trên ChatGPT, Grok Build, Antigravity trước đây bỏ qua mức này; bước workflow chạy model API trước đây tắt hẳn suy nghĩ; chatbot trước đây theo mức của thẻ model thay vì của trợ lý.
- **Việc Kanban giao cho trợ lý chạy bằng model và mức suy nghĩ của trợ lý đó**, không còn chạy model việc nền ở mức "thấp".
- **Chat cũ với trợ lý theo model hiện tại của trợ lý.** Trước đây mỗi cuộc chat giữ model chụp lúc mở, đổi model ở cài đặt trợ lý không ảnh hưởng. Model bạn tự chọn trong một cửa sổ vẫn được giữ.
- **Lượt ChatGPT không còn trả về bong bóng rỗng không lý do.** Codex dừng giữa chừng hay báo lỗi rồi im thì NAOSO nói rõ; model trả lời rỗng thì NAOSO hỏi lại một lần, vẫn rỗng thì gợi ý đổi model.
- **Tài liệu Messenger:** nói đúng dấu hiệu app Meta chưa có quyền nâng cao (chỉ thấy tin Nhân viên, tên khách là dãy số), kèm mẫu hồ sơ xét duyệt `pages_messaging`.
- **Thanh nút trang Cộng sự trên điện thoại gọn còn một dòng.** Bỏ nút "Hội thoại mới" trùng với nút + ở đầu trang, nút "Tài liệu & Đã học" chỉ còn cái ghim, nút thu gọn bên phải không rớt xuống dòng riêng nữa.
- **Nút + ở đầu trang mở cuộc mới của đúng trợ lý đang chọn** khi đang ở trang Cộng sự.
- **NAOSO trên Windows không còn tự "mất kết nối" phải khởi động lại.** Trước đây một kết nối bị rớt giữa chừng, hay gặp lúc máy vừa thức dậy, làm máy chủ ngừng nhận kết nối mới dù vẫn đang chạy.
- **Bớt khựng khi dùng Grok.** Bước hỏi phiên bản Grok không còn làm cả ứng dụng đứng hình vài giây.
- **Giữ lại 5 file log gần nhất** khi khởi động lại trên Windows, để còn dấu vết khi cần tìm lỗi.
- **Hội thoại Zalo OA trong Hộp thư hiện tên khách, không còn chỉ là mã số.** Trước đây chỉ cần một lần hỏi tên Zalo bị từ chối là NAOSO nhớ tên rỗng tới khi khởi động lại. Giờ NAOSO thử lại sau 10 phút, lấy tên từ lịch sử tin nhắn của OA khi Zalo không cho đọc hồ sơ khách, và tự điền tên cho các hội thoại cũ lúc bot khởi động. Tên chủ đã tự đặt thì giữ nguyên.
- **Cuộc chat do Page hoặc OA mở trước (tin trả lời tự động, tin chào, tin từ quảng cáo) hiện tên khách, không còn là dãy số.** Áp dụng cho Messenger và Zalo OA. Các cuộc cũ đang hiện dãy số được tự điền tên khi bot khởi động.

## [1.72.0] - 2026-11-26
### Sửa lỗi
- **Không bao giờ đăng một bài hai lần.** Bài có chữ giống hệt bài vừa lên cùng kênh, cùng trang trong 24 giờ thì NAOSO từ chối đăng lại, dù lệnh đến từ việc lặp, lịch hẹn hay khung chat. Đổi mỗi hashtag cũng vẫn tính là trùng. Bình luận và tin nhắn trả lời khách không bị chặn. Đăng hỏng thì đăng lại được ngay.

## [1.71.0] - 2026-11-26
### Thêm mới
- **Mở thẳng một cuộc trò chuyện trong Hộp thư.** Báo cáo có link `#ht=<mã hội thoại>` thì bấm vào là tới đúng cuộc trò chuyện của khách, không phải tự tìm.

## [1.70.0] - 2026-11-25
### Thêm mới
- **Ghim tin nhắn lên đầu cuộc chat, như Zalo.** Thanh ghim nằm trên khung chat ở trang Chatbot, Cộng sự và Trò chuyện; bấm một tin ghim là nhảy tới đúng tin đó. Trên điện thoại nhấn giữ tin để ghim.
- **Chọn bộ não mặc định cho NAOSO Gate** ở trang Kết nối, để ghi chép từ claude.ai hay ChatGPT không lạc sang bộ não bạn vừa đụng tới. Có nhiều bộ não thì AI bên ngoài hỏi bạn trước khi ghi.

### Sửa lỗi
- **Bấm Dừng là dừng hẳn:** tin gõ thêm trong lúc NAOSO đang trả lời không tự chạy thành lượt mới, tin vẫn nằm đó để gửi lại.
- **Nhiều cộng sự cùng làm chỉ còn một hàng**, và hết dải trống dưới ô nhập trên điện thoại.

## [1.69.0] - 2026-11-25
### Thêm mới
- **Gửi ảnh và file cho khách ngay trong hộp thư** bằng nút + ở ô trả lời, qua đúng kênh của khách (tối đa 25 MB mỗi file). Nhờ NAOSO trong chat "gửi khách bảng giá" là NAOSO lấy file trong bộ não gửi đi.
- **Cuộc bình luận Facebook và Instagram hiện bài viết gốc** ngay dưới đầu khung chat. Gói trong Chợ ứng dụng thêm được kênh hộp thư mới, màn cài nói rõ kênh được làm gì.
- **NAOSO nghe được tin thoại khi đọc lịch sử Zalo cá nhân.**

### Sửa lỗi
- **Bot Zalo bớt lỗi:** không gửi nhầm file làm việc, không im 10 phút sau câu trả lời dài, ảnh và tin thoại không còn thành file rỗng, Zalo OA xem được ảnh khách gửi. Thống kê không tính tin NAOSO tự gửi là trả lời tay, và Codex gọi được công cụ của NAOSO trở lại.

## [1.68.0] - 2026-11-25
### Cải thiện
- **Antigravity trả lời nhanh hơn hẳn.** Mỗi cuộc chat giữ sẵn một tiến trình và nối tiếp đúng mạch, nên từ lượt thứ hai chữ đầu về sau 2 đến 3 giây. Trong lúc chờ, bạn thấy model đang nghĩ gì, và từng bước ghi rõ việc đang làm.
- **Antigravity nhớ trọn cuộc chat dài**, kể cả file đã đọc và lệnh đã chạy ở các lượt trước.

### Sửa lỗi
- **Danh sách model ChatGPT lấy đúng tài khoản đang chạy,** và mở bộ chọn là tải lại danh sách mới.
- **Việc nền trung thực hơn:** kết quả trống không còn tính là xong, thẻ việc trong chat và trang Nhiệm vụ báo vàng khi kết quả chưa được kiểm, việc Team dừng báo lỗi khi kế hoạch ghi sai thẻ giao việc. Claude ít mở luồng mới không cần thiết.

## [1.67.0] - 2026-11-24
### Cải thiện
- **NAOSO khởi động lại nhanh hơn khoảng 13 giây.** Bản cài bằng Docker đã biên dịch sẵn mã, nên sau mỗi lần cập nhật không còn phải chờ lâu mới dùng được.
- **Lượt chat ngay sau khi NAOSO gom gọn một cuộc dài không còn phải chờ khởi động lại từ đầu.** NAOSO mở sẵn phiên mới ngay khi biết lượt kế sẽ cần. Tắt bằng `NAOTA_WARM_NEW_THREAD=0`.
- **Mở dashboard nhẹ hơn.** Mã của trang Cộng sự, trình sửa Skill và thẻ Messenger chỉ tải khi mở tới các trang đó, bớt khoảng 10% mã phải chạy lúc mở. Ba con số đếm ở màn chính cũng thôi tải trọn danh sách agent.
- **NAOSO ghi lại vì sao một lượt chat phải chờ lâu** (cuộc mới, vừa gom gọn, để yên quá lâu, đổi cấu hình), để lần sau sửa đúng chỗ chậm.

## [1.66.0] - 2026-11-24
### Thêm mới
- **Hẹn giờ đăng bài Fanpage ngay trong lịch của Facebook.** Bài chữ, bài một ảnh và album nhiều ảnh nhận thêm giờ hẹn. Bài nằm chờ trong lịch Meta Business Suite của Trang, không còn phải qua hàng đợi của công cụ khác. Giờ không ghi múi giờ được hiểu theo múi giờ của bạn, giờ quá gần (dưới 10 phút) bị chặn kèm lý do trước khi gửi.
- **Công cụ `fb_page_scheduled` xem các bài đang chờ đăng.** Liệt kê bài đã hẹn theo thứ tự giờ đăng, để đối chiếu với Sheet hoặc lấy id bài cần huỷ, cần sửa chữ.
- **Thông báo tự học từ cách bạn dùng.** Mỗi thông báo trên điện thoại được ghi lại là bạn bấm mở hay gạt bỏ. Loại nào bạn bỏ qua 5 lần liền, hoặc mở dưới 20%, NAOSO Core tự thôi cho rung và báo một dòng trong chat của nó. Hoàn tác được ở Bộ lọc của chuông. Tin khẩn không bao giờ bị tắt kiểu này.
- **Giới hạn số lần rung mỗi ngày**, mặc định 8, chỉnh trong Bộ lọc (5, 8, 12, 20 hoặc không giới hạn). Quá mức thì tin không khẩn chờ bản tin, tin khẩn vẫn rung.
- **Bản tin gộp lúc 11:30 và 17:30.** Các tin đáng xem nhưng không gấp được gom thành một lần rung, ví dụ "5 tin đáng xem trong chuông: Kết quả việc 3, Gợi ý của trợ lý 2". Tắt được trong Bộ lọc.
- **Bộ lọc của chuông có số liệu 7 ngày:** rung bao nhiêu lần, bạn mở bao nhiêu phần trăm, loại tin ít được mở nhất.
### Sửa lỗi
- **Lưu được webhook Zalo OA.** Bấm Kiểm tra trên Zalo giờ nhận 200 dù NAOSO chưa có OA secret key (tin chưa ký vẫn bị bỏ, không tới bot), nên hết cảnh kẹt hai đầu: Zalo chỉ hiện khoá sau khi lưu webhook, còn NAOSO cần khoá mới tạo kênh.
- **Form Zalo OA và Messenger cảnh báo địa chỉ .ts.net.** Địa chỉ Tailscale chỉ mở trong tailnet nên Zalo không gọi tới được (lỗi 408). Form nói rõ cần tên miền riêng hoặc Cloudflare Tunnel.
- **Ảnh khách gửi qua Zalo OA không còn thành tệp 0 byte.** NAOSO thử lại kiểu trình duyệt, thử ảnh thu nhỏ, và nếu vẫn không tải được thì giữ nguyên đường dẫn gốc của Zalo trong tin thay vì lưu một tệp rỗng.
- **Link khách chia sẻ qua Zalo OA không còn bị mất.** Thẻ link được đọc cả khi Zalo không để địa chỉ ở trường `url`, kèm tiêu đề và mô tả.
- **Chợ ứng dụng có bản mới thì chuông kêu thật.** Thông báo này trước bị bộ lọc mặc định "chỉ tin khẩn" xếp vào mục Đã lọc. Bấm vào thông báo giờ mở Chợ ứng dụng đúng nhóm "Có bản mới".
### Cải thiện
- **Thông báo hai dòng có ích hơn.** Dòng một là kết quả kèm con số, dòng hai là việc bạn cần làm, không có việc thì để trống. Không còn đoạn báo cáo bị cắt ngang ở dòng hai.
- **Câu trả lời chat mang tên cuộc chat thay cho chữ "NAOSO"**, dòng hai là câu kết luận chứ không phải câu mở đầu. Mỗi cuộc chat chỉ rung một lần trong 10 phút, và có nhóm "Câu trả lời chat" riêng trong Bộ lọc để hạ mức hoặc tắt.
- **Tin khẩn phải có lý do:** lỗi cần sửa, tiền, khách, câu hỏi chờ bạn, hoặc hạn chót. Không có lý do thì hạ xuống mức đáng chú ý. Việc nào khai khẩn quá nửa số lần chạy thì mất quyền khẩn.

## [1.65.0] - 2026-11-24
### Thêm mới
- **Nhắn "chạy lại CI" là NAOSO chạy lại các job đỏ của PR.** NAOSO theo dõi kết quả như mọi lần. Token GitHub cần quyền Actions là Read and write.
### Sửa lỗi
- **Chat bằng Codex không còn bỏ sót MCP bạn tự thêm vào Codex.** Các MCP khai trong `~/.codex/config.toml` (ví dụ Composio, Notion gắn thẳng vào Codex) vốn gọi được, nhưng ô tìm tool và danh sách kết nối của NAOSO không nhắc tới, nên model trả lời là chưa có tool. Giờ cả hai đều nêu tên chúng và chỉ cách gọi thẳng, giống connector của tài khoản Claude.
- **Nút tròn trên thanh Độ sâu suy nghĩ không còn lệch lên trên.** Nút nằm giữa thanh ở mọi cỡ, và thẳng hàng với các chấm mốc.
- **Chat bằng Grok Build hay Antigravity không còn bỏ sót MCP bạn tự thêm vào hai CLI đó.** Các MCP khai trong `~/.grok/config.toml` hoặc `~/.gemini/config/mcp_config.json` (ví dụ Composio, Notion gắn thẳng vào CLI) vốn gọi được, nhưng ô tìm tool và danh sách kết nối của NAOSO không nhắc tới, nên model trả lời là chưa có tool. Giờ cả hai đều nêu tên chúng và nói rõ là gọi thẳng, giống Codex và connector của tài khoản Claude.
- **Đang đọc trên máy tính thì điện thoại không rung nữa.** Trước đây mỗi câu trả lời đều báo sang điện thoại, kể cả khi bạn đang xem đúng đoạn chat đó trên máy tính, nên vừa nói vừa chat là điện thoại báo liên tục. Giờ mỗi tab NAOSO báo cho máy chủ biết bạn đang xem chat nào: còn đang xem ở bất kỳ máy nào thì câu trả lời trong chat đó không đẩy thông báo tới máy nào cả. Bạn rời màn hình (ẩn tab, sang ứng dụng khác, không chạm chuột hay bàn phím 2 phút) thì thông báo hoạt động lại như cũ. Kết quả việc nền, nhắc lịch và tin khẩn vẫn báo bình thường.
- **Dán ảnh vào khung chat lúc đang có lời nhắc không còn bị chữ đè lên ảnh.** Chữ gợi ý màu xám đi theo ô nhập khi dải file đính kèm hiện ra và đẩy ô xuống.
- **Nhóm ở quyền "cần duyệt" chạy được trên ChatGPT (Codex) dù máy có MCP riêng của Codex.** Trước đây chỉ cần `~/.codex/config.toml` có một MCP ngoài NAOSO (ví dụ `node_repl`) là mọi bước Làm bị từ chối và bảo đổi sang Claude Code. Giờ NAOSO tắt riêng các MCP đó cho đúng lượt chạy, file cấu hình của bạn giữ nguyên, giống cách workflow vẫn làm.
- **Lượt chỉ chữ của nhóm trên Codex hết báo "code-mode host is disabled".** Codex bản mới vẫn đưa model công cụ chạy mã dù đã tắt phần host, model gọi rồi báo lên nhóm là chưa đọc được cấu hình. Giờ lượt chỉ chữ tắt hẳn code mode.
- **Tìm tool không còn bỏ sót app nằm sau Composio.** Composio chỉ hiện vài tool chung (tìm, chạy, nối tài khoản), còn hàng trăm tool của Gmail, Notion, Slack, GitHub... nằm ẩn phía sau. Trước đây hỏi "gmail" thì NAOSO trả về Resend, hỏi "gửi tin slack" thì ra Zalo, rồi kết luận là chưa nối app. Giờ NAOSO đọc danh sách app bạn đã nối trong Composio, nhắc tên app nào thì đưa cổng Composio lên đầu kèm hướng dẫn gọi hai bước, và hỏi theo việc ("đọc email mới nhất") cũng được gợi ý app đã nối.
- **Connector gắn tài khoản Claude được tìm thấy theo việc, không chỉ theo tên.** "Đọc email mới nhất" giờ chỉ tới connector Gmail, "lịch hẹn tuần này" tới Google Calendar, và một connector Composio trên tài khoản Claude khớp khi bạn nhắc Notion, Slack, GitHub...
### Cải thiện
- **Job CI đỏ mà GitHub không có log thì NAOSO tự chạy lại một lần.** Repo private hết phút Actions hay chạm hạn mức chi tiêu hay gặp cảnh này. Lượt sửa ghi rõ vì sao không có log, model không còn đoán bừa lỗi trong code.

## [1.64.0] - 2026-11-23
### Sửa lỗi
- **Thông báo có link không còn tràn viền.** Thẻ ở chuông chỉ hiện chữ của link, không in nguyên địa chỉ dài, và chữ dài vẫn xuống dòng trong thẻ.
- **Khung mức suy nghĩ hết lệch.** Chữ "Recommended" lên cùng hàng với mức đang chọn, không còn chừa một dòng trống dưới thanh trượt.
- Danh sách model không còn lộ một dải chữ bị cắt phía trên ô tìm khi cuộn.
### Cải thiện
- **Khung chat trên điện thoại thành hai dòng.** Ô chữ nằm trọn dòng trên, nút cộng, ghi âm và gửi ở dòng dưới. Máy tính giữ một hàng. Áp cho chat chính, Nhóm và Hội thoại.
- **Thư mục đang ghim và repo GitHub lên khay phía trên khung chat**, giống app Claude. Khay có hàng riêng nên trên điện thoại ghim cả hai vẫn thấy đủ tên, không còn chỉ là icon.
- Dưới khung chat giờ chỉ còn model, mức suy nghĩ và vòng hạn mức.
- **Điện thoại: model, mức suy nghĩ và vòng hạn mức tách lại thành 3 nút** như trên máy tính, chữ nhỏ hơn một chút để hiện trọn tên model. Bấm nút nào mở bảng của riêng nút đó.

## [1.63.0] - 2026-11-23
### Thêm mới
- **Claude Code kết nối bằng token dài hạn.** Thẻ Claude Code ở trang Models chỉ còn nút **Kết nối Claude**. NAOSO hiện link, bạn đăng nhập claude.ai rồi dán mã là xong. Token dùng được 1 năm, không bị đăng xuất giữa chừng nên bot và việc nền không còn dừng ngang.
- **Có nút Dán token** cho token tạo ở máy khác. Token được mã hoá khi lưu, không bao giờ gửi ra trình duyệt.
- **Tài khoản Claude phụ cũng dùng token dài hạn.** Nút **Thêm tài khoản** và **Đăng nhập lại** lấy token 1 năm cho riêng tài khoản đó. Mỗi lượt chạy dùng đúng token của tài khoản mình.
- **Nhắc trước khi token hết hạn.** Dòng tài khoản hiện ngày hết hạn. Trước một tuần, chuông nhắc mỗi ngày một lần, bấm **Lấy token mới** là xong.

### Cải thiện
- **Bỏ lựa chọn "Chạy bằng" trên thẻ Claude Code.** Muốn trả theo lượt bằng API key thì dùng thẻ **Anthropic (API)**. Máy đang đăng nhập kiểu cũ vẫn chạy bình thường và có nút **Chuyển sang token dài hạn**.
- **Số ngày còn lại làm tròn lên:** token vừa lấy hiện "còn 365 ngày".

## [1.62.0] - 2026-11-23
### Bảo mật
- **Mất mật khẩu không còn mở cửa cho người lạ tạo tài khoản.** Trang tạo tài khoản chỉ mở trên chính máy chạy NAOSO, hoặc trong 24 giờ sau khi chạy công cụ đặt lại. Lưu cài đặt cũng không còn xoá được mật khẩu của chủ.
- **Nhật ký bảo mật ghi IP thật** của người truy cập qua Cloudflare, và ghi cả mỗi lần kết nối, đổi hay ngắt GitHub.

### Cải thiện
- **Hộp thư hiện rõ tin nào do AI, tin nào do người,** kèm icon và tên agent trên mọi kênh.
- **Kiểm tra GitHub bị lỗi thì hiện "Không kiểm tra được",** không còn báo nhầm "Chưa kết nối".

## [1.61.0] - 2026-11-23
### Sửa lỗi
- **Bot không còn gửi câu lỗi đăng nhập của model vào nhóm khách.** Khi model mất đăng nhập, khách không nhận gì, lượt đó chạy bằng model khác đã kết nối, còn chuông của bạn nhắc vào trang Models đăng nhập lại.
- **Model đăng nhập sau thật sự được dùng làm dự phòng.** Ví dụ Claude Code và ChatGPT cùng mất đăng nhập thì bot, việc nền và workflow chuyển sang Antigravity theo đúng thứ tự trên trang Models.
- **ChatGPT không còn tự đăng xuất** sau khi NAOSO tự làm mới mã đăng nhập.
- **Mic chép lời trên điện thoại ghi âm thật từ lần bấm đầu,** có sóng âm chạy như app ChatGPT.

### Cải thiện
- **Bấm dừng là có chữ gần như ngay,** không còn chờ Claude Code hay Codex viết lại. Khoá Gemini cũng nghe được mic chép lời.

## [1.60.5] - 2026-11-29
### Cải thiện
- **Văn phòng 3D: mỗi nhân viên có chức danh ngay trên bàn** để nhìn là biết ai làm việc gì.
- **Văn phòng 3D: bàn của mỗi việc tự động hiện lần chạy cuối** để biết việc đã chạy khi nào mà không cần mở thẻ.

## [1.60.4] - 2026-11-23
### Sửa lỗi
- **Đổi tên hiển thị NAOSO thành NAOSO ở mọi nơi người dùng thấy:** giao diện, thông báo, bong bóng chat, lệnh xuất, tài liệu, tên trên thông báo trình duyệt và nhãn trợ năng.
- **Tên kỹ thuật được giữ nguyên** để dữ liệu và cấu hình cũ không hỏng: biến môi trường `NAOTA_*`, thư mục `Naota/` trong bộ não, tên công cụ `naota_*`, tên mục khởi động cùng máy.

## [1.60.3] - 2026-11-23
### Sửa lỗi
- **Chân trang giữ đúng tên anh.** Dòng "by Lê Quý Đại" và số Zalo hiện lại, không còn tên tác giả cũ.

## [1.60.2] - 2026-11-23
### Sửa lỗi
- **Thanh số liệu của Văn phòng 3D hiện đúng tiếng Việt.** Trước đó nó hiện chữ thô như `office.st_today`.

## [1.60.1] - 2026-11-22
### Thêm mới
- **Gộp toàn bộ bản NAOSO mới nhất (1.47 đến 1.60) vào NAOSO.** Mọi tính năng của các bản đó đều có trong NAOSO, gồm linh vật mang dáng logo mới.
### Sửa lỗi
- **Nút Cập nhật lấy đúng kho NAOSO.** Mọi chỗ dùng chung một địa chỉ kho duy nhất, không còn gộp từ kho khác rồi báo lỗi xung đột.
- **Bản cài có lịch sử khác kho không còn kẹt.** Khi git không gộp được, app lưu mã cũ vào nhánh `backup/` rồi đồng bộ về bản mới. Dữ liệu và khoá của anh giữ nguyên.
### Cải thiện
- **Tên hiển thị là NAOSO ở mọi nơi**, còn dữ liệu, khoá và tên kỹ thuật của NAOSO giữ nguyên.

## [1.60.0] - 2026-11-22
### Cải thiện
- **Linh vật mang dáng logo NAOSO**: ngôi sao cam của bản cũ thành ô vuông bo góc màu vàng NAOSO, ở trang Việc cần làm, con linh vật nép mép màn hình và thẻ Tặng sao. Máy đang để ngôi sao mặc định tự đổi sang hình mới sau khi cập nhật; ai đã tự chọn hình hay màu khác thì giữ nguyên. Ngôi sao vẫn còn trong Cài đặt > Linh vật nếu muốn chọn lại.

## [1.59.0] - 2026-11-22
### Thêm mới
- **NAOSO bấm nút và điền form được bằng cookie đã cất** (cần kết nối Playwright). Mỗi thẻ ở trang Cookies có công tắc riêng, cookie cũ vẫn chỉ đọc tới khi bạn bật. Chatbot khách không bao giờ dùng được trình duyệt đã đăng nhập.
- **NAOSO chạy được đoạn code chỉ đọc (`naota_code`)** để gọi nối nhiều tool đọc rồi chỉ trả kết quả, đỡ tốn token. Chạy cách ly, tối đa 40 lần gọi, tắt bằng `NAOTA_CODE_MODE=0`.
### Sửa lỗi
- **Việc nền không còn kẹt vì bước chỉ bạn làm được** (nghe kiểm, duyệt, tải file quá lớn). Các bước đó chuyển sang mục **Để lại cho bạn** trên thẻ việc, kèm chuông báo.
- **Bước của Team và việc Kanban tự chạy lại sau khi máy mất mạng chốc lát.** Gọi tool kèm tên nguồn không còn nhảy sang tài khoản khác, và link cài Hostinger gọn hơn để hPanel không từ chối.

## [1.58.0] - 2026-11-22
### Thêm mới
- **Chặn, Rời nhóm, Xoá ngay trong bảng Thông tin của cuộc chat**, giống menu "..." trên danh sách. Rời nhóm Zalo thì cuộc chat cũng được xoá khỏi NAOSO, và cuộc chat đã xoá không tự hiện lại nữa.
- **Bot có thể nhường khi nhân viên trả lời từ app Zalo OA hoặc hộp thư Trang.** Ghi số phút vào ô "Nhường khi bạn nhắn tay" là bot im chừng ấy phút rồi tự trả lời lại. Mặc định không nhường.
### Sửa lỗi
- **Bot Zalo cá nhân không còn nói "chưa có thông tin" sau khi bạn nhắn tay**, và chọn người cho bot trả lời giờ mở ngay danh sách nhắn riêng.
- **Facebook Trang dùng đúng mọi kết nối đang bật**, bỏ qua kết nối đang tắt. Nội dung webhook dài tới 5.000 ký tự, số ảnh bot gửi chỉnh được bằng `NAOTA_BOT_MAX_IMAGES`.

## [1.57.0] - 2026-11-22
### Cải thiện
- **Khung chat gọn một hàng như Claude.** Trong khung chỉ còn nút +, ô chữ, ghi âm và gửi. Model, mức suy nghĩ và vòng hạn mức xuống dưới khung bên phải; thư mục ghim và repo GitHub bên trái. Khung cũng nằm sát đáy màn hình hơn.
### Sửa lỗi
- **Nút X rõ ràng để bỏ repo**, ở khung chat, trong bảng chọn và ở trang Nhóm. Chạm nhầm vào dòng repo không còn bỏ mất nó, và repo vừa chọn không còn "nhảy về" cái cũ.
- **Vòng hạn mức gói hết kẹt đỏ sau khi đổi model.** Một model bị chặn riêng cũng không còn làm đỏ cả gói.
- **Câu trả lời dài lại báo về điện thoại** khi bạn không mở đúng cuộc chat đó.

## [1.56.0] - 2026-11-21
### Thêm mới
- **Kết nối Asana.** Trang Kết nối có thẻ Asana dùng MCP chính chủ bản V2: NAOSO tìm và đọc việc, dự án, hạn chót, tạo và cập nhật việc, thêm bình luận. Đăng nhập ngay trong dashboard, chạy được cả trên VPS.
- Cần tạo một MCP app trong Asana một lần (khoảng 5 phút), thẻ có hướng dẫn từng bước. Mặc định ở mức Chỉ đọc.
- **Đồng bộ brain 2 chiều nối bằng tài khoản GitHub đã đăng nhập.** Ở trang Tự học, bấm Kết nối GitHub rồi Tạo repo riêng tư hoặc Chọn repo có sẵn. Không còn phải tự tạo token và dán URL.
- **Nối xong là đồng bộ ngay và bật tự động.** Máy thứ hai chọn cùng repo là kéo brain về.
- **Ai đang dùng token riêng vẫn chạy như cũ,** và có nút chuyển sang tài khoản GitHub đã đăng nhập để khỏi lo token hết hạn.
- **Trang Tài khoản có dòng "Quên mật khẩu hiện tại?"** ngay dưới nút Đổi mật khẩu. Trên Windows và Mac, bấm vào là NAOSO mở thư mục cài đặt và chọn sẵn file reset, chỉ cần bấm đúp. Trên VPS, Docker, Hostinger thì hiện các bước đặt lại.
- **Mac có file `reset-auth.command`** làm đúng việc của `reset-auth.bat` trên Windows: xoá mật khẩu cũ để đặt lại từ đầu.
- **Hội thoại Claude Code và Codex tự lưu vào NAOSO.** Mỗi lượt xong, câu bạn gõ và câu trả lời cuối hiện trong Lịch sử dưới tên "Từ Claude Code: ..." hay "Từ Codex: ...", và vào vòng tự học.
- **Cài chỉ bằng một câu "ok".** Nối Claude Code hay Codex vào NAOSO Gate là nó hỏi có bật NAOSO Sync không; đồng ý là nó tự cài trên máy, không phải gõ lệnh hay chép token.
- **Không tốn hạn mức, không lo mất.** NAOSO không chạy model cho việc này, API key được che trước khi lưu, NAOSO tắt thì lượt chờ gửi bù sau. Token của nó chỉ lưu được hội thoại, không làm được gì khác.
### Sửa lỗi
- **Nhờ NAOSO tự sửa mã nguồn NAOSO không còn đỏ lỗi "không có quyền ghi vào vuongtex/naota" ở máy người dùng.** Trước đây mọi máy đều tải repo gốc về, sửa cả lượt rồi mới hỏng ở bước đẩy. Giờ máy không có quyền ghi thì NAOSO không tải, không sửa, mà viết sẵn một báo lỗi kèm hướng sửa và đưa link mở trang tạo Issue cho nhà phát triển. Bạn đọc lại, bấm Submit là gửi, không cần token hay quyền gì thêm.
- **Thẻ cookie Facebook đọc được trang trở lại.** Khi mở trang bằng cookie trên trang Cookies, NAOSO giờ gửi kèm các header điều hướng như trình duyệt thật (`Sec-Fetch-*`, `Accept`, `Upgrade-Insecure-Requests`). Trước đó Facebook trả lỗi 400 trước cả khi xét tới cookie, nên thẻ còn sống vẫn báo "lần gần nhất không tải được".
- **File reset không còn mở lại bộ cài đặt lần đầu** (model, kênh, khoá API giữ nguyên), và trên Mac mật khẩu cũ không còn tự quay lại ở lần khởi động sau.
### Cải thiện
- Công tắc Tự động và Đồng bộ cả ảnh có hiệu lực ngay, không cần bấm Lưu.
- **Trang Công cụ (Plugins) làm lại gọn như trang Nhiệm vụ.** Cột trái lọc theo trạng thái và nguồn, mục Tất cả là một danh sách liền xếp theo tên, công cụ của bạn và từ Chợ ứng dụng có tag riêng.
- **Mỗi dòng chỉ còn tên, một dòng mô tả, mức quyền bằng chữ dễ hiểu và công tắc.** Bấm vào dòng để xem lệnh, phiên bản và nút Gỡ. Gỡ hỏi lại ngay trong trang và có Hoàn tác.
- **Nút "Thêm công cụ" gom ba cách thêm:** Chợ ứng dụng, nhờ NAOSO tạo trong chat, cài từ tệp .zip. Nút "Cài từ tệp .zip" vẫn đứng riêng cạnh đó.
- **Trình duyệt và Bộ nghe offline chuyển sang mục "Phần mềm trên máy"**, nút Gỡ không còn tô màu đặc. Trên điện thoại cột trái thành hàng chip, nút + tròn ở góc.

## [1.55.0] - 2026-11-21
### Cải thiện
- **Bot Messenger biết khách tới từ quảng cáo nào.** Khách bấm quảng cáo "Gửi tin nhắn", link m.me có mã, hay khung chat trên website: bot thấy tên quảng cáo hoặc mã link, kể cả khi khách mở lại một cuộc chat cũ từ quảng cáo rồi mới gõ.
- **Bot xem được video khách gửi** (cắt vài khung hình, nghe cả lời nói nếu có key chuyển giọng nói), thay vì chỉ nhận một đường link không mở được.
- **Sticker và nút thích (👍) được hiểu đúng là cảm xúc**, bot không còn tải về rồi tả lại như một bức ảnh. Trên Instagram, khách trả lời story hay nhắc tài khoản trong story thì bot biết.
- **Messenger giới hạn tần suất hoặc tạm lỗi gửi thì bot chờ rồi gửi lại**, không mất câu trả lời.
- **Bot Slack trả lời đúng thread.** Trước đây, đang trả lời câu hỏi ở thread này mà có người nhắn ở thread khác cùng kênh thì câu trả lời có thể rơi nhầm sang thread kia. Giờ mỗi câu trả lời luôn về đúng thread của câu hỏi.
- **Khách nhắn tiếp trong thread cũ vẫn được trả lời sau khi NAOSO khởi động lại**, không bị coi là người khác nói chuyện với nhau.
- **Hộp thư hiện tên kênh Slack** (ví dụ #sales), và bot báo ngay khi được thêm vào hoặc bị gỡ khỏi một kênh, giống Telegram. Chữ khách gõ như `a < b`, `@Kim`, đường link giờ tới NAOSO đúng như khách gõ.
- **Slack đang giới hạn tần suất thì bot chờ rồi gửi lại**, không mất nửa câu trả lời. App tạo theo hướng dẫn cũ vẫn chạy; muốn có tên kênh thì dán lại manifest mới và cài lại app (docs/29-slack-whatsapp.md).
- **Nhóm Telegram có chủ đề (topic): bot trả lời đúng chủ đề người ta hỏi**, thay vì dồn hết về mục General. Trong nhóm, câu trả lời còn trích đúng tin được hỏi, nên đông người vẫn biết bot đang trả lời ai.
- **Khách gửi nhiều ảnh một lúc thì bot trả lời một lần**, xem đủ cả bộ ảnh, không còn trả lời tách thành hai ba lượt.
- **Bot xem được video khách gửi** (cắt vài khung hình, nghe cả lời nói nếu có key chuyển giọng nói). Vị trí, danh bạ, sticker và bình chọn khách gửi cũng tới được bot, trước đây bị bỏ qua.
- **Telegram giới hạn tần suất thì bot chờ rồi gửi lại**, câu trả lời dài được chia đúng chỗ xuống đoạn, video bot gửi đi xem được ngay trong chat.
- **Bot WhatsApp đọc được đơn đặt hàng từ catalog.** Trước đây khách bấm gửi giỏ hàng thì bot bỏ qua cả đơn. Giờ bot thấy từng sản phẩm, số lượng, tổng tiền và lời nhắn kèm theo. Danh bạ khách gửi, biểu mẫu WhatsApp Flow, tên và địa chỉ của vị trí cũng tới được bot.
- **Bot biết khách tới từ quảng cáo nào** (quảng cáo bấm vào nhắn WhatsApp) và khách đang hỏi sản phẩm nào trong catalog, để trả lời đúng ý.
- **Bot đang tạm dừng hoặc bạn đang tiếp quản thì khách không còn thấy "đang soạn tin..." rồi im luôn.** Dòng đó chỉ hiện khi bot thật sự trả lời.
- **WhatsApp giới hạn tần suất thì bot chờ rồi gửi lại**, video gửi đi xem được ngay trong chat, ảnh quá cỡ tự gửi thành tài liệu thay vì báo lỗi.

## [1.54.0] - 2026-11-21
### Thêm mới
- **Rời nhóm Zalo ngay ở menu "..." của trang Hội thoại.** Lịch sử chat vẫn giữ trong NAOSO, ở bộ lọc Đã ẩn.
- **Nút Chặn có ở mọi kênh.** Messenger và Zalo chặn thật trên nền tảng; kênh khác chặn trong NAOSO: bot im, chat ẩn đi, tin mới không làm nó hiện lại.
- **Thêm Bỏ chặn** cho cuộc chat đã chặn, trả lại đúng chế độ trả lời trước đó.
### Sửa lỗi
- **Hội thoại của bot Telegram (và mọi kênh bot khác) hiện lại trong lịch sử của cộng sự nối với bot.** Bot nào được lưu brain theo một cách viết khác của cùng brain đó (đường dẫn đầy đủ từ bản cũ, có dấu `/` ở cuối, hay thư mục brain đã dời chỗ) vẫn trả lời bình thường, nhưng cuộc chat của nó không bao giờ lên cột Lịch sử của cộng sự. Giờ NAOSO so theo brain mà hội thoại thực sự được lưu, và tên cộng sự có dấu tiếng Việt cũng khớp dù file tạo trên macOS.
- **Chấm đỏ ở thư mục hội thoại chỉ hiện khi chat đã xong mà chưa đọc.** Chat còn đang chạy hiện vòng xoay chứ không làm sáng chấm đỏ ở thư mục, ở dòng "Chưa xếp nhóm", ở chính dòng chat và ở menu bên trái. Chat đang mở trên màn hình cũng không bị tính. Lượt chạy xong mà chưa được xem thì chấm đỏ mới hiện.
- **Mở lại hội thoại không còn lặng lẽ hiện bản cũ.** Máy chủ trả lời chậm hoặc lỗi thì khung chat báo rõ đang hiện bản lưu trên máy, kèm nút Thử lại, thay vì để tin cũ nằm đó như thể đã mới nhất.
- **Hội thoại tải mãi không mở được nay có lời báo.** Sau vài giây chờ, NAOSO nói cuộc trò chuyện đang tải lâu và cho bấm Thử lại.
- **Một tin hiển thị lỗi không còn làm mất các tin sau nó.** Tin đó hiện dạng chữ thường, các tin còn lại vẫn đủ, và lỗi được ghi vào trang Sức khoẻ để dễ tìm nguyên nhân.
- **Hồ sơ tự học không còn ghi "chủ cửa hàng".** Hồ sơ giờ gọi người đang chat là "đối tượng" và lấy họ làm chủ thể, ví dụ "đối tượng được gọi là anh Việt, đối tượng xưng anh", hợp cả khi bot không dùng cho kinh doanh. Hồ sơ cũ đổi theo ở lần cập nhật kế tiếp.
- **Kết nối nick Zalo thứ hai không còn làm nick thứ nhất mất kết nối.** Hai người báo ngày 19 và 20/11/2026: mỗi nick một bot ở hai brain, vừa quét QR nick thứ hai thì thẻ bot của nick thứ nhất báo "Một phiên khác của cùng nick đang giành kết nối Zalo" và bot lỡ phần lớn tin, dù không ai mở Zalo Web.
- **Quét QR bằng nick đã kết nối thì NAOSO báo ngay, không tạo kết nối thứ hai.** Câu báo nêu tên kết nối đang giữ nick đó. Muốn nối nick khác, mở app Zalo bằng nick đó rồi quét lại.
- **Bot Zalo cá nhân đọc được tin dạng thẻ link.** Trước đây một link người khác gửi (Zalo hiện thành thẻ có tiêu đề và ảnh) bị xếp vào loại "khác" nên bot bỏ qua, kể cả khi người gửi tag bot. Giờ thẻ link được đọc như tin chữ, gồm tiêu đề, mô tả và địa chỉ link.
- **Hộp thư và lịch sử giữ lại địa chỉ link.** Tin thẻ link không còn chỉ hiện dòng mô tả của trang mà có cả link để bấm, kể cả tin nhập lại từ lịch sử.
### Cải thiện
- **"Chưa xếp nhóm" cũng có chấm đỏ.** Cuộc chat chưa thuộc dự án nào mà có câu trả lời chưa đọc thì mục Chưa xếp nhóm trong ô chọn dự án hiện chấm đỏ, giống các dự án. Đọc xong hoặc xếp cuộc đó vào một dự án thì chấm tự tắt.
- **Đánh dấu chưa đọc được cả hội thoại đang mở.** Menu "..." của hội thoại đang xem giờ cũng có nút này. Bấm xong chấm đỏ hiện ngay và giữ nguyên, tới khi bạn mở hội thoại khác rồi quay lại, nên dễ đánh dấu những việc chưa xong để quay lại sau.

## [1.53.0] - 2026-11-20
### Thêm mới
- **Nhờ NAOSO đặt lịch chạy script ngay trong chat.** Ví dụ "mỗi phút chạy check_shop.py": job chạy thẳng script, không gọi model nên rẻ, và chạy được mỗi phút.
- **Việc "Chờ bạn" của nhóm giờ trả lời được, không chỉ Thử lại.** Bấm **Trả lời** cạnh Thử lại: chọn "Làm tiếp" để thành viên làm lại bước đó kèm câu trả lời của bạn, hoặc "Hỏi lại" để hỏi rõ trước, việc vẫn chờ bạn.
- Câu trả lời và câu hỏi đều hiện trong khung chat của nhóm, có trích lý do việc dừng ở trên, nên đọc lại vẫn biết đang trả lời chuyện gì.
- **Tab Thông tin của team gọn lại như Zalo.** Ảnh, File, Link mỗi mục chỉ hiện vài cái mới nhất, kèm nút **Xem tất cả**.
- **Kho lưu trữ:** bấm Xem tất cả là mở ngay trong bảng bên, có ba tab Ảnh, File, Link, ô tìm không cần dấu, xếp theo ngày và phân trang 20 mục một trang.
- Mỗi file có ô màu ghi đuôi file, dung lượng, và báo **File không còn** khi file đã bị xoá hay dời đi. Team có hơn 200 file giờ xem được hết.
### Sửa lỗi
- **Danh sách model Codex nhận đủ bản mới hơn đã cài.** NAOSO so phiên bản Codex trên `PATH` với bản cài trong thư mục người dùng để không bỏ sót model mới.
- **Duyệt một mốc của quy trình ở trang Nhiệm vụ thì quy trình chạy tiếp, không hỏi duyệt lại.** Trước đây mỗi lần trả lời, quy trình chạy lại từ bước đầu nên lại dừng đúng mốc cũ. Giờ trả lời "Duyệt", "ok" hay "đồng ý" là chạy tiếp từ mốc đó. Câu yêu cầu sửa vẫn cho quy trình làm lại kèm lời sửa như cũ.
- **Việc chạy quy trình trên trang Nhiệm vụ biết đợi gói mở lại.** Trước đây bước nào vấp gói thuê bao hết lượt là việc thử lại ngay, đốt hết 3 lần thử trong vài giây rồi kẹt. Giờ việc tự hẹn chạy lại đúng giờ gói mở và không tính vào số lần thử.
- **NAOSO không còn bị kẹt cảnh mất kết nối vì một bản chạy thừa giữ cổng.** Trên Mac, bản launchd quản lý giờ tự tắt bản NAOSO chạy lạc rồi tiếp quản; bản thừa khác thì thoát ngay, không chạy phần khởi động.
- **Cập nhật trên Mac luôn đổi ca qua launchd**, kể cả khi lệnh kiểm tra của launchd lỗi, nên không còn sinh ra bản chạy ngoài launchd.
- **NAOSO Store không còn trống trơn khi máy chưa đặt mật khẩu.** Cài gói cần đăng nhập thật, nên trước đây Store bị chặn mà không nói vì sao. Giờ trang nói rõ cần đặt mật khẩu và có nút Đặt mật khẩu dẫn thẳng tới trang Tài khoản.
### Cải thiện
- **Kết quả của lịch được lưu đủ, không còn cắt ở 2.000 ký tự.** Lần chạy sau vẫn chỉ đọc phần đầu cho gọn, nhưng giờ biết rõ là đã bị cắt.
- **Lịch lặp bị lỡ lượt thì trang Nhiệm vụ ghi "lỡ N lần".** Trước đây khi một lượt chạy trễ hay chạy lâu, các lượt kế bị bỏ qua mà không ai biết.

## [1.52.0] - 2026-11-20
### Thêm mới
- **Đăng video lên Trang có ảnh bìa.** Công cụ đăng video nhận thêm ảnh .jpg/.png làm thumbnail mặc định, và có chế độ đăng dạng Reels. Kết quả ghi rõ ảnh bìa đã gắn hay chưa.
- **NAOSO nhắn khách được ngay từ khung chat.** Bảo NAOSO "trả lời chị Lan là còn size M", nó tìm cuộc chat trên trang Hội thoại rồi gửi đúng Page Messenger, Instagram, bot Telegram hay Zalo của cuộc đó, như bạn gõ ở Hộp thư. Trước đây NAOSO báo thiếu công cụ gửi Messenger và bắt bạn tự dán tin.
- **Tin gửi đi ghi là của bạn, bot của cuộc đó vẫn chạy như cũ.** Chỉ bạn ra lệnh được việc này: khách nhắn bot không đọc hay nhắn được cho khách khác, và NAOSO chỉ thấy cuộc chat của brain đang dùng.
- **Link NAOSO gửi trên WhatsApp hiện thẻ xem trước** với tiêu đề và ảnh của trang, không còn là link trần.
- **Bot học từ câu bạn xác nhận.** Trên bản nháp ở Hộp thư có ô tick "Bot học câu này", bật sẵn. Gửi một câu có lệnh của bạn, hoặc câu bạn đã tự sửa, thì câu đó được ghi vào tài liệu của Agent (file `tri-thuc-chatbot/<tên-agent>.md`). Lần sau khách khác hỏi chuyện tương tự, bot trả lời theo đúng câu bạn đã xác nhận. Chuyện riêng của một khách thì bỏ tick.
### Sửa lỗi
- **Thẻ bot hiện tên Fanpage thay vì Page ID dạng số.** Trang gắn bằng cách dán token trước đây chỉ lưu ID nên chip kênh hiện một dãy số, khó biết là Trang nào. Nay mỗi lần bot khởi động, NAOSO lưu tên thật của Trang và chip hiện tên đó. Nhãn bạn tự đặt (tên viết tắt) vẫn được ưu tiên, còn ID xem được khi rê chuột vào chip.
- **Nút soạn trả lời khách làm đúng lệnh của chủ.** Gõ "lịch đã xác nhận 20h ngày 21 và 22" rồi bấm soạn, câu trả lời báo đúng lịch đó, không còn viết "em chưa có lịch xác nhận" chỉ vì tài liệu chưa có hay trước đó bot từng nói "đang kiểm tra". Lệnh của chủ là lời mới nhất, đứng trên tài liệu và lịch sử cuộc chat, không kèm danh sách câu cấm nào. Bấm Viết lại cũng theo lệnh đó.
### Cải thiện
- **"A.I. soạn" đổi tên thành "NAOSO soạn"** ở nút trong ô nhập, chế độ trên đầu cuộc chat và các dòng của bản nháp.

## [1.51.0] - 2026-11-20
### Thêm mới
- **Khung chat vẽ được công thức toán.** Công thức viết dạng `$...$`, `$$...$$`, `\(...\)` hoặc `\[...\]` giờ hiện thành phân số, căn, mũ như trong sách thay vì nguyên mã. Thư viện KaTeX chỉ tải lần đầu có công thức; mất mạng thì vẫn thấy mã gốc. Số tiền kiểu "$5 và $10" không bị nhận nhầm.
- **Link mở thẳng một việc.** Địa chỉ dạng `#task=<mã>` mở trang Nhiệm vụ rồi mở đúng việc đó: việc của bạn (`m:`), nhắc hẹn (`r:`) hoặc việc NAOSO làm (`k:`). Trang ngoài như bảng điều hành tự làm có thể dẫn thẳng tới một việc thay vì chỉ tới trang Nhiệm vụ.
### Sửa lỗi
- **Gọi `naota_team` không còn báo "không tồn tại" khi hub bật chế độ lazy.** Khi có nhiều công cụ, hub giấu bớt sau ô tìm kiếm, nhưng trợ lý quen gọi thẳng tên nên bị báo lỗi. Giờ gọi thẳng tên vẫn chạy đúng công cụ, vẫn qua cùng lớp quyền. Lối tắt huỷ lịch nhắc cũng chạy lại được khi lazy bật.
- **/goal và /plan gõ ở cuối hay giữa câu giờ chạy được.** Trước đây chỉ ăn khi đứng đầu tin, gõ "...làm luôn giúp anh /goal" thì NAOSO chỉ chat thường. Phần chữ còn lại thành nội dung của mục tiêu.
- **Skill, agent, workflow vừa cài giữa cuộc trò chuyện gọi được ngay bằng "/" ở giữa câu.** Trang nạp lại danh sách trước khi gửi nếu gặp tên lạ, không còn coi là chữ thường.
- **Gõ tên agent hay workflow không cần tiền tố.** "/seo-pro" mở thẳng agent seo-pro, như "/agent-seo-pro".
- **Dấu câu ngay sau lệnh không làm hụt lệnh.** "/viet-email," hay "/goal." vẫn được nhận.
- **Phóng to ảnh trong chat không còn dạt sang trái.** Bấm vào ảnh để xem cỡ thật, ảnh nhỏ hơn màn hình giờ nằm giữa, ảnh lớn hơn thì mở đúng chỗ vừa bấm.
### Cải thiện
- **Chuông thông báo gọn hẳn.** Câu trả lời của trò chuyện, trợ lý và team không còn đẩy lên chuông. Thay vào đó là **chấm đỏ** ở mục Trò chuyện, Trợ lý, Team trên menu, như chấm đỏ đang có ở từng cuộc chat.
- **Việc chạy theo lịch không còn kêu mỗi lần chạy.** Kết quả vẫn về đúng khung chat hoặc Telegram, chuông chỉ kêu khi việc lỗi hẳn, hoặc khi chính lần chạy thấy có chuyện anh cần ra tay.
- **Tiêu đề thông báo dễ đọc hơn.** Mỗi lần chạy tự viết một dòng tiêu đề ngắn nói kết quả, không còn kiểu "Em kiểm tra..." và không lặp lại tiêu đề ở dòng dưới.
- **Hội thoại chưa đọc lên đầu danh sách.** Các cuộc có chấm đỏ giờ gom thành nhóm **Chưa đọc** ngay dưới nhóm Đã ghim, kể cả cuộc cũ nằm tận trang sau. Đọc xong thì cuộc đó về lại đúng chỗ theo ngày.
- **Gõ thêm lúc NAOSO đang làm, nút Dừng tự đổi thành nút Gửi** ngay tại chỗ, đỡ tốn chỗ. Xoá hết chữ trong ô thì nút Dừng quay lại.
- **Tab Đã học và Tài liệu chia trang, mỗi trang 20 mục.** Danh sách dài có ô tìm (gõ không dấu vẫn ra) và nút Thêm đứng ngay trên đầu, khỏi phải cuộn hết danh sách.
- **Ghi chú Đã học dễ nhìn hơn.** Lọc nhanh theo Sự thật, Quyết định, Thuật ngữ; mỗi loại một màu; ghi chú của bạn có vạch cam bên trái.
- **Sửa ghi chú, bài học, mô tả tài liệu trong một khung rộng.** Thay cho ô nhập một dòng của trình duyệt: chữ hiện trọn, có đếm ký tự, đổi được loại ghi chú, Ctrl+Enter để lưu. Trên điện thoại khung kéo từ dưới lên.
- **NAOSO tìm đúng tool hơn hẳn khi có nhiều nguồn.** Câu hỏi đời thường như "doanh thu hôm nay trên POS", "lịch sử tin nhắn Zalo", "chi phí Google Ads" giờ ra đúng tool, kể cả khi mô tả tool viết tiếng Anh. Trên bộ 55 câu thử thật, tỉ lệ tìm trúng từ 20 lên 55.
- **Nêu tên nguồn là ra danh sách tool của nguồn đó**, và nhiều tài khoản cùng loại (ba shop POS, hai Zalo) được gộp một dòng, không còn chiếm chỗ của tool khác.
- **Gọi tool thiếu tiền tố hay gõ sai tên vẫn chạy** nếu chỉ có một tool khớp, nhiều tool khớp thì NAOSO nêu tên để chọn. Kết quả tìm cũng ngắn hơn để vẫn tiết kiệm token.

## [1.50.0] - 2026-11-19
### Thêm mới
- **Bot đọc được file nhân viên gửi cho khách trên Zalo OA và Fanpage.** Báo giá PDF, Word, Excel hay ảnh nhân viên gửi từ app OA hoặc hộp thư Trang giờ hiện trong Hộp thư (nhãn Nhân viên), và bot biết nội dung để trả lời khi khách hỏi lại. Ảnh được một bộ não đã kết nối có mắt đọc hộ.
- **Bot đọc được file PDF, Word, Excel khách gửi**, không chỉ biết là "có file" như trước.
- **Trang Cộng sự có tab Đã học cho từng trợ lý.** Nút trên thanh đầu đổi thành "Tài liệu & Đã học". Tab mới liệt kê những bài học trợ lý tự rút ra khi làm việc, đúng những bài nó đang dùng, kèm nơi áp dụng (chat riêng, trong nhóm, mọi nơi). Bạn sửa, xoá hay thêm bài học ngay ở đó, giống tab Đã học của project.
- Bài học bạn thêm dùng ở mọi nơi. Bài học bạn sửa thành của bạn và không bị thay khi danh sách đầy. Xoá thì trợ lý thôi dùng và không tự học lại đúng câu đó.
- **NAOSO Store có tab Tất cả.** Tab đứng đầu hàng, gom mọi trợ lý, kỹ năng, quy trình, công cụ và kết nối vào một lưới, và kho mở ra ở tab này. Ô tìm ở đây tìm trên cả kho, mỗi thẻ ghi rõ nó thuộc loại nào.
- **Tìm ở một tab mà không thấy thì có nút tìm trong Tất cả.** Nút ghi sẵn số mục khớp ở các tab khác và giữ nguyên chữ bạn đã gõ.
### Sửa lỗi
- **Tab Công việc của cộng sự ghi lại từng lần cộng sự tự làm.** Trước đây phần Auto báo "Hôm nay đã tự làm 1 lần" mà tab Công việc vẫn trống, vì tab chỉ đọc mục tiêu, việc team, việc chat và quy trình. Giờ mỗi lần cộng sự tự nhìn quanh hay tự xem lại là một thẻ ở nguồn Auto, kèm kết quả: đã tự làm gì, đã nhắn bạn, đề xuất việc gì, hay không thấy việc gì cần làm. Số lần hôm nay và số thẻ luôn khớp nhau vì đọc cùng một sổ.
- **Biểu tượng chờ ở trang Chatbot giờ quay thật.** Trước đây nút "A.I. đang viết...", nút Gửi bản nháp, mic lúc đang chép lời và thẻ hồ sơ khách đều đứng im.
- **Playwright không còn báo "chưa cài trình duyệt" sau khi NAOSO vừa tải xong.** NAOSO giờ chỉ thẳng cho Playwright file trình duyệt nó đã tải, nên hai bên lệch phiên bản cũng chạy được. Ai đã tự chọn trình duyệt riêng thì NAOSO giữ nguyên.
- **Bảng chọn repository trong dự án và trong team không còn bị cắt.** Mục "Đã chọn" trước đây chỉ hiện một dải mỏng, và danh sách bên dưới không cuộn được tới các repository ở cuối. Giờ từng dòng hiện đủ và danh sách cuộn bình thường, ở cả tài liệu của dự án, của cộng sự, ô tạo team và khung chat của team.
- **Một gói trong Kho cài được vào nhiều brain.** Trước đây gói đã cài ở brain này thì sang brain khác chỉ hiện "đã cài" kèm nút Tắt và Gỡ, không cách nào đưa trợ lý và skill của gói vào brain đó. Giờ thẻ gói hiện nút "Cài vào brain này". Cập nhật gói thì mọi brain đã cài cùng lên bản mới, phần bạn đã tự sửa vẫn giữ nguyên. Gỡ gói thì gỡ ở mọi brain, và hộp xác nhận nêu tên từng brain.
- **Ô chọn nhóm của Chatbot không còn hiện id trần.** Nhóm đã tick mà ô tìm lọc mất, hoặc cũ hơn 80 cuộc chat gần nhất, trước đây hiện thành dãy số dài. Giờ nhóm nào cũng mang tên thật lấy từ Hộp thư, nhóm chưa rõ tên thì hiện "Nhóm …" kèm đuôi id.
### Cải thiện
- **Cần bật thêm một lần:** Zalo OA bật sự kiện `oa_send_text`, `oa_send_image`, `oa_send_file` ở mục Webhook của app. Fanpage bấm **Sửa tự động** ở bảng kiểm tra để NAOSO bật `message_echoes`.
- Trong ngăn tài liệu của trang Cộng sự, tab nằm trên công tắc "Của trợ lý / Chỉ cuộc này", vì công tắc chỉ là lựa chọn của tab Tài liệu.
- **Dùng lại key Google cho mọi dịch vụ Google.** Hàng "Dùng lại key này" giờ nằm ngay đầu form, có cả ở Google Ads, Analytics, Merchant Center, Search Console, và mượn được key (kể cả service account) đã lưu ở bất kỳ dịch vụ Google nào. Google chỉ cho xem Client Secret đúng một lần lúc tạo, nên key trong NAOSO thường là bản duy nhất còn lại.
- **Đổi key ngay trên kết nối.** Mục "Kết nối lại (đăng nhập / đổi key)" của Gmail, Lịch, Analytics, Ads... giờ mở form đổi key: chọn key đã lưu ở dịch vụ khác, hoặc dán key mới, rồi đăng nhập lại.
- **Báo trước khi mất key.** Xoá kết nối cuối cùng còn giữ một key Google thì hộp xác nhận nói rõ, kèm cách giữ lại.
- **Bấm "A.I. viết" hay "Viết lại" ở Hộp thư giờ thấy ngay A.I. đang làm gì.** Chỗ bản nháp sẽ hiện ra có một khung "A.I. đang viết": biểu tượng nhấp nháy, dòng chữ nói bước hiện tại (đọc cuộc chat, tra tài liệu, xem ảnh khách gửi, viết câu trả lời), số giây đã chờ và ba vạch chạy. Quá 25 giây thì khung nói nhẹ nhàng là A.I. vẫn đang viết, để không ai tưởng bị lỗi.
- **Soạn nháp nhanh hơn một chút:** tra tài liệu, lấy ngữ cảnh plugin và xem ảnh khách gửi giờ chạy cùng lúc thay vì lần lượt.

## [1.49.0] - 2026-11-19
### Sửa lỗi
- **Số tiết kiệm ước tính trên trang Mức dùng nay đúng với thứ thật sự được gửi.** Mức Tối ưu trước đây chỉ tính bản luật rút gọn và quên phần nền vẫn gửi kèm (có khối luật kênh chat), nên trang báo bớt 84% cho mọi bộ não. Nay: bộ não dùng API key thấy con số thật, còn gói thuê bao (Claude Code, ChatGPT...) thấy rõ là bộ luật được giữ nguyên, chỉ bộ nhớ và skill nạp phần liên quan.
- **Số token đã tiết kiệm cộng dồn không còn tính mọi lượt ở mức Siêu tiết kiệm như lượt đi đường tắt.** Chỉ câu hỏi đơn giản đi đường tắt, nên phần cộng dồn tính theo giá mức Tối ưu; phần "đo được" của trang vẫn cho thấy đường tắt bớt thật bao nhiêu.
### Cải thiện
- **Việc chạy nền trên bộ não dùng khóa API gửi ít token hơn khoảng 60%.** Việc Kanban, việc lặp và nhắc hẹn có làm việc mang bộ luật việc nền ngắn thay cho toàn bộ bộ luật chat, ở mỗi lần gọi công cụ. Mọi luật về hành động được giữ nguyên: làm đúng việc trong mức quyền, không bịa số, báo kết quả về đúng người giao, không hứa suông, không tự tạo thêm việc, plugin mới luôn tắt. Thử bằng model thật trên 7 loại việc nền mẫu, kết quả ngang bản đầy đủ.
- **Gói thuê bao không đổi.** Claude Code, ChatGPT, Grok, Antigravity vẫn mang bộ luật đầy đủ. Bật thử cho khoảng 10% việc chạy nền, tắt theo mức Tắt.
- **Skill dài nạp có chọn lọc, NAOSO chọn trước khi nạp.** Với skill kiểu thực đơn như trình tạo agent/loop/plugin, NAOSO chỉ nạp phần yêu cầu cần cùng mọi mục luật (và phần nó dặn tạo trước, như workflow kéo theo mẫu agent), nhẹ hơn khoảng 47-63%. Đo bằng model thật trên 7 loại yêu cầu, câu trả lời đủ ý như khi nạp cả skill.
- **Mọi ngôn ngữ như nhau.** Cách chọn không dựa vào tiếng Việt hay tiếng Anh: tách chữ được mọi hệ chữ (kể cả Trung, Nhật, Hàn, Thái), nhận cả từ có đuôi biến đổi (tiếng Nga, Đức, Thổ, Hàn), và tự tìm từ thừa ngay trong skill. Người hỏi bằng ngôn ngữ khác skill thì model tóm việc bằng ngôn ngữ của skill để NAOSO chọn đúng phần. Không chắc là nạp cả skill như cũ, và skill dạng quy trình liền mạch luôn nạp đủ.
- **Học từ cách dùng.** Phần nào model hay phải lấy thêm thì lần sau NAOSO nạp sẵn. Bật thử cho khoảng 10% phiên chat trước, tắt theo mức Tắt.
- **Lượt dài tốn ít token hơn, với mọi bộ não.** Model gọi lại đúng công cụ với đúng tham số mà kết quả y hệt lần trước thì nhận một dòng tham chiếu thay vì cả khối chữ lần nữa. Công cụ vẫn chạy lại thật, nên dữ liệu đổi là model nhận bản mới đầy đủ. Với Claude Code và Codex, việc này làm ở cổng hub, và NAOSO quên sổ của lượt đó mỗi khi chúng nén hội thoại.
- **JSON gọn hơn.** Kết quả JSON thụt lề hay có chữ Việt bị mã hoá được viết gọn lại, cùng nội dung. Tệp, terminal, trang web và skill thì giữ nguyên từng ký tự.
- Chọn mức **Tắt** trên trang Mức dùng là tắt luôn hai cách tiết kiệm này. Số ký tự bớt được hiện chung ở dòng kết quả tool trên trang đó.

## [1.48.0] - 2026-11-19
### Thêm mới
- **Nút @ trong khung chat nhóm.** Khi trợ lý tag bạn mà tin đã trôi khỏi màn hình, góc dưới bên phải hiện nút tròn có chữ @ và số tin đang chờ. Bấm là cuộn tới đúng tin đó, bấm tiếp tới tin sau; đọc hết hay bạn đã trả lời thì nút tự ẩn.
- **Tab Team hiện model của từng thành viên.** Dưới tên mỗi trợ lý có dòng engine và model nó đang chạy, ghi rõ "Model chính" khi trợ lý chưa chọn model riêng, để dễ kiểm soát cả nhóm.
- **Trả lời được thẻ Xin duyệt trong chat team.** Thẻ còn hai nút lớn có icon: Duyệt và Trả lời. Trả lời mở một khung ngay trong thẻ với ba lựa chọn: Hỏi thêm (câu hỏi vào chat kèm trích dẫn, gọi đúng cộng sự đã xin, thẻ vẫn chờ bạn), Sửa (gửi yêu cầu sửa như trước) và Từ chối. Mỗi lựa chọn có vài câu gợi ý bấm nhanh. Bấm icon trích ở một dòng (Sẽ làm, Ảnh hưởng) để hỏi đúng dòng đó. Ctrl hoặc Cmd + Enter để gửi, Esc để đóng. Không còn hộp hỏi xám của trình duyệt.
### Sửa lỗi
- **Mở một team không còn kẹt lâu ở "Đang tải tin nhắn của nhóm".** Mỗi lần mở, máy chủ từng cộng lại chi phí model của cả team từ trước tới nay, team càng lâu càng chậm, trong khi màn hình không còn hiện con số đó. Giờ bỏ hẳn bước này khi mở team.
- **Tab Thông tin của team không còn "Đang tải..." mãi.** Team mở ở tab Việc rồi bấm sang Thông tin thì giờ hiện ngay ảnh, tài liệu và link của team.
- **Danh sách skill khi gõ / trong Team không còn chồng chữ.** Mỗi skill một dòng tên, một dòng mô tả, tên dài được cắt bằng dấu ba chấm, danh sách cuộn khi dài.
- **Thanh "Đang xem tin của việc" gọn còn một dòng** trên điện thoại: tên việc, một icon mở nghiệm thu và mức dùng, một dấu X để xem lại mọi tin. Trước đây nó chiếm ba dòng và đẩy khung chat xuống.
- **Bấm tên việc hay "Mở tab Việc" trong khung chi tiết của viên thuốc giờ mở đúng thứ đó,** trước đây khung chỉ đóng lại.
- **Việc bạn đã trả lời không hiện lại trên viên thuốc** khi bạn đang xem tin của một việc khác. Việc chưa có tin nào thì khung chat nói đúng như vậy.
- **Câu gợi ý trả lời không còn đè lên dòng "đang gõ"** khi dòng đó hiện ra phía trên ô nhập, ở cả trang Team lẫn chat chính.
### Cải thiện
- **Tab cài đặt của team gọn hẳn và tự lưu.** Bỏ mục Nâng cao (nghiệm thu, mức dùng, các con số giới hạn, quyền chi tiết của phó nhóm, bảng giới hạn, sổ lần trả lời): NAOSO tự lo theo mặc định, còn quyền của phó nhóm theo ba mức đã chọn. Tên và mô tả tự lưu khi rời ô, tạm dừng là một công tắc, không còn nút Lưu. Lưu trữ và Xoá team đứng riêng ở cuối, viền đỏ. Hai lựa chọn "Hành động ra ngoài của nhóm" là thẻ chọn giống ba mức tự quyết.
- **Tin hết lượt không còn nút "Mở giới hạn của team"**, vì không còn con số nào để mở; nút Thử lại vẫn còn.
- **Team không còn giới hạn số lần trả lời mỗi ngày.** Trước đây một team dùng hết 100 lần trả lời trong ngày thì mọi cộng sự dừng với "Team đã hết số lần trả lời cho phép", và "Mở giới hạn của team" chỉ nâng thêm từng nấc. Nay không còn trần theo ngày, kể cả với team đã lưu một con số trước đây, với nút "Cho thêm lượt" hay quyền tự quyết của phó nhóm. Giới hạn của từng việc giữ nguyên. Việc đang dừng vì hết lượt ngày thì bấm "Cho thêm lượt" hay "Thử lại" để chạy tiếp.
- **Nút tới tin được tag giờ nằm ở góc trên.** Nút tròn có mũi tên hướng lên, dưới là @ kèm số tin đang chờ, giống Zalo, vì tin được tag thường nằm phía trên. Nút hiện hay ẩn không làm xô lệch tin đang đọc.
- **Team chỉ tải các tin gần nhất, cuộn lên mới tải tiếp tin cũ.** Gần tới đầu khung chat là tự tải thêm một trang, giữ nguyên chỗ đang đọc, giống khung chat chính và trang Chatbot. Lúc đang tải hiện dòng "Đang tải tin cũ...".
- **Việc của team chạy song song.** Mọi việc giao cho team bắt đầu ngay, kể cả việc giao chung cho cả team (trước đây việc chung phải chờ nhau vì cùng tính là của phó nhóm).
- **Chỉ chờ khi cần kết quả của người khác:** các phần trong một việc có thứ tự trước sau vẫn chờ nhau, và việc anh viết kiểu "sau khi … xong", "lần lượt" vẫn chờ việc trước nó. Mỗi cộng sự làm lần lượt các phần được giao, đúng thứ tự giao.
- **Bỏ giới hạn số việc mỗi team (trước là 3) và số team làm việc cùng lúc (trước là 4).** Một bước chờ cộng sự đang bận ở việc khác trong cùng team giờ cứ chờ tới lượt, không còn bị báo dừng "bận quá lâu".
- **Tab Việc của team làm lại theo kiểu trang Nhiệm vụ.** Mỗi việc là một thẻ, ngay dưới là từng thành viên đang làm gì: xong, đang làm hay chờ lượt, kèm lời giao. Việc đang chờ bạn đứng trên cùng.
- **Nút chữ đổi thành icon.** Sửa yêu cầu, nghiệm thu, huỷ, ưu tiên và cất vào Lưu trữ đều là icon; chỉ còn một nút có chữ cho việc đang chờ bạn. Ba tab Thông tin, Việc, Team có icon, tab Việc kèm số việc đang mở.
- **Bấm một việc đã hoàn thành để xem tóm tắt:** xong lúc nào, kết quả, ai đã làm gì. Việc đã hoàn thành và Lưu trữ đều lật trang, 5 việc một trang.
- **Lưu trữ không còn bị cắt ở 30 việc** và có ô tìm khi dài hơn một trang. Nút "Xoá tất cả" đứng riêng ở cuối.
- **Nhắn thêm trong team là cộng sự đọc ngay.** Cộng sự đang soạn câu trả lời cho tin trước thì dừng lại và trả lời gộp cả hai tin, tin mới nhất được ưu tiên. Không còn cảnh phải chờ trả lời xong câu trên mới đọc câu dưới.
- **Phó nhóm đang làm một bước việc cũng đọc tin mới ở bước kế tiếp,** nên đổi được cách làm ngay giữa chừng. Dòng trạng thái ghi rõ "Đã đọc giữa chừng".
- **Thẻ xin duyệt đã trả lời thì thông báo tự tắt.** Bấm Duyệt, Sửa, Từ chối, hay Trả lời hỏi lại trên thẻ, thông báo của nó trong chuông chuyển thành đã đọc. Yêu cầu hết hạn hay bị huỷ cũng vậy.
- **Phó nhóm nổi bật trong cài đặt team:** đứng ngay dưới chủ nhóm, có nền màu, viền nhấn và huy hiệu ngôi sao.
- **Việc của team gọn thành một viên thuốc ngay trên khung nhập,** giống việc nền ở chat chính. Bấm vào mới mở chi tiết: lý do dừng, nút xử lý, ai đang làm.
- **Việc chờ bạn tự ẩn khỏi viên thuốc khi bạn đã nhắn trong khung chat sau lúc nó dừng.** Việc vẫn còn ở tab Việc cho tới khi xử lý xong.
- **Đổi tên vai trong team:** bạn, người tạo team, là Trưởng nhóm; cộng sự dẫn team là Phó nhóm (trước là "Điều phối"). Nhãn vai luôn nằm trên một dòng, và "Chia việc", "Làm" ở từng bước thành tag gọn.
- **Tab Việc đứng đầu ngăn bên** (Việc, Thông tin, Team). Mở team đang có việc thì vào thẳng tab Việc, chưa có việc thì vào tab Thông tin.
- **Thẻ Xin duyệt gọn hơn.** Hạn duyệt hiện "còn 5 giờ" ở đầu thẻ cạnh nhãn "Chờ bạn"; bằng chứng và lời gọi thu vào một dòng có số, đường dẫn dài chỉ hiện tên tệp (rê chuột xem đủ). Thẻ nghiệm thu và cơ hội dùng chung khung nền đặc, bo 16px.

## [1.47.0] - 2026-11-19
### Thêm mới
- **Giao việc nền kèm điều kiện hoàn thành cố định.** Việc do script hay quy trình giao mỗi ngày giữ nguyên lời giao và được chấm đúng theo các điều kiện đó, không còn hôm đạt hôm kẹt.
- **Báo mỗi câu trả lời khi bạn không xem hội thoại đó.** Bật ô mới trong phần Thông báo đẩy của chuông: NAOSO trả lời xong là điện thoại kêu, nếu bạn đã chuyển sang app khác hoặc đang mở một hội thoại khác. Đang xem đúng hội thoại đó thì im. Bấm thông báo là mở thẳng hội thoại.
### Sửa lỗi
- **Khoá màn hình rồi mở lại vẫn thấy câu trả lời.** Hỏi trên điện thoại, khoá máy, lúc mở lại NAOSO tự kéo câu trả lời đã xong trong lúc vắng mặt, không phải hỏi lại hay treo màn hình chờ.
- **App trên màn hình chính bị tắt hẳn rồi mở lại cũng đủ câu trả lời.** Trước đây khung chat chỉ hiện bản lưu cũ trên máy, phải vào Lịch sử bấm lại mới thấy.
- **Việc nền trả lời `[SILENT]` thì xong lặng lẽ**, như nhắc hẹn: không còn tin "không có gì" mỗi lần chạy, cũng không bị máy tự kiểm chấm trượt.
- **Sửa lịch đổi được mức quyền, nơi nhận kết quả và giọng đọc.** Trước đây NAOSO báo "Đã sửa" mà lịch vẫn giữ mức cũ.
- **Wikilink tên ngắn như `[[log]]` mở được** cả khi brain có nhiều file nhắc tới chữ đó. Team cần duyệt chạy ChatGPT trên Docker bị từ chối thì câu báo chỉ luôn cách bật sandbox.
- **Chữ NAOSO viết trước và sau mỗi lần gọi công cụ không còn dính liền nhau** (kiểu "cần đăng nhập.Xong mục 3"). Mỗi đoạn mới bắt đầu ở một dòng mới, với Claude Code, Codex, Grok Build và Antigravity.
- **Ghi chú NAOSO viết trong lúc đang làm cũng theo đúng thứ tiếng bạn dùng**, không còn trôi sang tiếng Anh giữa chừng khi đọc code hay log.
- **Ảnh chụp màn hình của Playwright hiện ngay trong khung chat.** Trước đây khi NAOSO chụp màn hình một trang bằng Playwright, ảnh bị đổi thành một chuỗi ký tự dài gửi cho model, nên bạn không thấy gì trong khung chat. Giờ ảnh được lưu vào bộ não ở `attachments/tool-images/` và NAOSO nhúng nó vào câu trả lời để bạn xem trước. Ảnh do công cụ khác trả về (biểu đồ, thiết kế) cũng được xử lý giống vậy.
### Cải thiện
- **Gõ thêm lúc đang theo đuổi mục tiêu không còn làm mục tiêu tạm dừng.** Tin bạn gửi được gộp vào mục tiêu: vòng đang chạy đọc nó ở bước kế tiếp, các vòng sau đều mang theo, nên bạn chỉnh hay mở rộng mục tiêu ngay khi NAOSO đang làm. Mỗi tin như vậy cho thêm một vòng (tối đa 10). Vòng nào báo đạt mà chưa kịp đọc tin của bạn thì NAOSO vẫn làm thêm một vòng cho tin đó. Nút Dừng vẫn tạm dừng mục tiêu như trước.
- Thanh chọn dự án và danh sách dự án có chấm đỏ khi dự án khác có câu trả lời chưa đọc. Dự án đang xem chỉ báo trên từng cuộc chat, tránh báo trùng.
- Mở dự án vẫn giữ dấu chưa đọc cho đến khi mở đúng cuộc chat. Dấu báo cập nhật khi có câu trả lời mới hoặc khi đọc ở tab khác.
- **Cập nhật xong, việc đang dở tự chạy tiếp.** Việc team bị cắt giữa chừng tự làm tiếp đúng bước đang dở, câu team đang trả lời tự trả lời lại; không còn phải bấm "Làm tiếp" hay "Thử lại".
- **Câu chat đang trả lời dở cũng được trả lời lại** khi trang mở lại sau khi máy chủ khởi động, cho cả chat chính lẫn chat với cộng sự.
- **Việc nền quay lại hàng đợi ngay** thay vì chờ 90 giây, và lần bị cắt không còn bị tính là một lần thử hỏng.
- **Không làm trùng việc ra ngoài.** Bước nào đã kịp gửi tin, đăng bài hay tạo đơn trước khi máy chủ dừng thì NAOSO dừng lại báo bạn, không tự làm lại. Lượt workflow bị cắt không còn treo "đang chạy" mãi.
- **Số tin chưa đọc của cộng sự nằm ở góc dưới trái avatar.** Giờ chat có chỗ riêng ở góc dưới phải, dòng thoáng hơn trên điện thoại, và dải avatar thu gọn trên máy tính giờ cũng thấy ai có tin mới.
- **Lời nhắc "Thêm NAOSO vào Màn hình chính" không bung ngay lúc vừa đăng nhập nữa.** Trước đây nó hiện 12 giây sau khi mở trang, đè lên cả màn đăng nhập và bộ cài đặt lần đầu. Nay nó chỉ hiện khi bạn đã dùng NAOSO thật khoảng 3 phút (cộng dồn qua các lần mở), không lúc nào có màn đăng nhập, bộ cài đặt hay hộp khác đang mở, và không giữa lúc bạn đang gõ. Nút "Cài lên điện thoại" trong menu vẫn mở hướng dẫn bất cứ lúc nào.
- **Thông báo lượt chạy lâu không còn bị nuốt khi bạn đang ở hội thoại khác.** Trước đây cứ mở NAOSO là im, nay chỉ im khi màn hình đang hiện đúng hội thoại đó.

## [1.46.2] - 2026-11-17
### Sửa lỗi
- **Lệnh chạy nền hiện đúng dấu nháy.** Ở trang Văn phòng và dải việc nền, lệnh có dấu nháy đơn (như `<<'EOF'`) từng hiện thành một dãy dấu ngoặc khó đọc. Giờ lệnh hiện y như lúc gõ.

## [1.46.1] - 2026-11-17
### Sửa lỗi
- **Trang Chatbot mở lại được.** Bản 1.46.0 sót một dòng thừa trong mã trang Chatbot nên tab Bot trắng trơn, không tạo được bot. Đã bỏ dòng đó và thêm bài kiểm để lỗi này không lọt ra bản phát hành nữa.
### Cải thiện
- **Đổi tiếng Việt hay tiếng Anh ngay ở thanh bên trái.** Ô chọn ngôn ngữ giao diện trở lại chỗ cũ, trên dòng số phiên bản, khỏi phải vào Cài đặt. Ô trong Cài đặt vẫn còn, hai ô luôn khớp nhau.

## [1.46.0] - 2026-11-16
### Thêm mới
- **Kết nối API tuỳ chỉnh.** Dịch vụ nào có REST API và API key mà chưa có MCP (POS, CRM, vận chuyển, hoá đơn điện tử...) giờ nối được ở trang Kết nối: dán địa chỉ gốc và key, mọi bộ não gọi được API đó.
- **Key không bao giờ tới tay model.** Key được mã hoá, server tự gắn vào lời gọi và chỉ gửi tới đúng máy chủ đã khai; key có lọt trong kết quả cũng bị che.
- **Mặc định chỉ đọc.** Ở mức Chỉ đọc NAOSO chỉ gọi GET; muốn tạo, sửa, xoá trên dịch vụ đó thì nâng kết nối lên Toàn quyền.
- **Sửa được webhook sau khi tạo.** Phần Cấu hình của mỗi webhook có nút Sửa: đổi tên, đổi quy trình hoặc việc viết tay, ghi chú và mức quyền ngay trong cửa sổ đó. Link và khoá giữ nguyên, nơi đang gửi sự kiện tới không phải đổi gì.
### Cải thiện
- **Thêm repo GitHub mới ngay ở project, trợ lý và hộp tạo team.** Danh sách chọn repo ở ba chỗ này nay có dòng "+ Thêm repository trên GitHub" như trong hội thoại. Cấp thêm repo trên GitHub xong quay lại là danh sách tự hiện repo mới, không cần tải lại trang.

## [1.45.0] - 2026-11-16
### Sửa lỗi
- **Chat với NAOSO qua Zalo không còn mặc định trả lời tiếng Việt.** Ai nhắn tiếng gì thì NAOSO trả lời tiếng đó.
- **Nhắc hẹn tạo qua Telegram nói đúng múi giờ bạn đặt trong Cài đặt**, không còn ghi "giờ Việt Nam" cho mọi người.
- **Mức nghĩ (Effort) giờ có tác dụng với Gemini 4.** Chạy Gemini 4 Hydrogen, Argon hay Carbon bằng API key Gemini thì trước đây chọn mức nghĩ nào cũng như không, model luôn chạy theo mức mặc định của nó. Giờ mức bạn chọn được gửi đi, và mọi đời Gemini sau này cũng tự được nhận.
- **Trang Mức dùng tính đúng tiền Gemini mới.** Gemini 4 trước đây bị tính theo giá Gemini cũ nên hiện rẻ hơn thực tế nhiều lần, còn Gemini 3.5 Flash-Lite lại bị tính theo giá bản Pro. Giờ mỗi model có giá riêng.
### Cải thiện
- **Luật lõi NAOSO gửi cho model nay viết bằng tiếng Anh, một bản cho mọi ngôn ngữ.** Gồm luật từng kênh chat, chế độ tiết kiệm token, vai NAOSO Core, đường dẫn agent và skill. Trước đây khoảng một phần tư lời dặn là tiếng Việt và nó kéo câu trả lời về tiếng Việt; nay NAOSO giữ đúng thứ tiếng bạn viết. Bạn vẫn chat tiếng Việt như cũ, NAOSO vẫn trả lời tiếng Việt.
- **Lời dặn ngắn hơn về số token**, nên mỗi lượt chat nhẹ hơn một chút.

## [1.44.0] - 2026-11-15
### Sửa lỗi
- **Loop tự đặt nhiệm vụ giờ làm trọn nhiệm vụ trong một vòng, không còn dừng sau bước đầu.** Trước đây lời dặn "thực hiện 1 bước cụ thể" khiến loop nhiều bước (ví dụ đăng bài lên đủ các kênh) chỉ làm bước đầu rồi báo xong. Nay mỗi vòng làm đủ các bước nhiệm vụ ghi, bước nào lỗi thì ghi chú rồi làm tiếp bước sau.

## [1.43.0] - 2026-11-15
### Sửa lỗi
- **NAOSO không còn trả lời tiếng Việt khi bạn đang chat tiếng Anh.** Lời dặn ngôn ngữ viết lại bằng tiếng Anh, nói rõ ngôn ngữ bạn đã dặn thắng, và phần tiếng Việt xung quanh không phải gợi ý.
- **Việc chạy nền (Kanban, nhắc hẹn, loop) không còn luôn báo bằng tiếng Việt.** Nó theo ngôn ngữ của chính đầu việc.
- **Câu trả lời tiếng Nhật, Hàn, Trung, Thái được đọc bằng giọng bản xứ**, và tin nhắn tiếng Anh kèm file không còn bị hiểu là tiếng Việt.
### Cải thiện
- **NAOSO trả lời bằng đúng thứ tiếng bạn viết, với mọi ngôn ngữ, giống Claude hay ChatGPT.** Ô ngôn ngữ ở Cài đặt nay chỉ đổi giao diện, chatbot cũng luôn trả lời khách bằng tiếng của khách. Muốn luôn nhận một thứ tiếng thì dặn NAOSO một lần; ai đã ghim ngôn ngữ trả lời từ trước được chuyển thành một câu trong hồ sơ, không mất.

## [1.42.0] - 2026-11-15
### Thêm mới
- **ChatGPT và Claude đổi được model và effort ngay trong câu lệnh gửi qua NAOSO Gate.** Bảo ChatGPT "bảo NAOSO làm việc này bằng Opus, effort cao" là xong: model được ghim cho hội thoại đó như khi bạn chọn trên thanh model (chip hiện đúng, đổi lại lúc nào cũng được), còn effort chỉ áp cho đúng tin đó, không đổi cài đặt chung. Công cụ mới `naota_chat_models` cho AI bên ngoài xem NAOSO có những model nào.
- **Việc ChatGPT giao xong mà nó đã thôi chờ thì chuông NAOSO báo về điện thoại**, kèm câu trả lời và câu cần nhắn sang ChatGPT ("xem kết quả NAOSO"). ChatGPT và Claude chưa cho máy ngoài đánh thức một cuộc chat, nên đây là đường ngắn nhất: nhắn một câu, công cụ mới `naota_chat_updates` trả mọi kết quả chưa đọc, kể cả ở một cuộc chat mới bên ChatGPT.
- **Gắn repository GitHub vào Project.** Mở khung project, tab Tài liệu, bấm Thêm tài liệu rồi chọn Repository GitHub. Mọi cuộc chat trong project tự có repository đó ngay từ tin đầu, mỗi cuộc làm trên một nhánh riêng.
- **Gắn repository vào tài liệu của Cộng sự.** Mỗi cuộc chat riêng với trợ lý đó cũng tự có repository, NAOSO vẫn tự commit, đẩy lên GitHub và mở PR như thường.
- **Chọn repository ngay lúc tạo Nhóm.** Trong mục tài liệu của hộp Tạo nhóm có nút Gắn repository GitHub, nhóm tạo xong là repository đã sẵn.
### Sửa lỗi
- **Chọn nhiều ảnh một lần trong chat Nhóm trên iPhone giờ đính kèm và gửi được.** Trước đây chọn xong vài ảnh thì không ảnh nào hiện lên ô nhập, chỉ một ảnh mới lọt qua. Thêm tài liệu cho nhóm và nhập file nhóm cũng dùng chung cách chọn file đã sửa.
### Cải thiện
- **ChatGPT chờ NAOSO lâu hơn trong cùng một lượt trả lời** (tới khoảng 10 phút) thay vì bỏ cuộc sau nửa phút, và biết NAOSO đã làm bao lâu.

## [1.41.0] - 2026-11-15
### Thêm mới
- **Bật Auto là trợ lý tự nhìn quanh với toàn quyền.** Ở chat riêng, mỗi lần tự thức trợ lý dùng đủ công cụ đã kết nối (email, lịch, bán hàng, tra web...) và được tự làm việc thật trong vai của mình. Việc nào đã làm cũng luôn được báo lại cho bạn.
- **Trợ lý tự hẹn giờ kiểm lại.** Thấy việc có ngày giờ (giải chạy, cuộc hẹn, hạn nộp) thì nó tự đặt mốc, ví dụ sáng hôm trước hay tối hôm trước. Tới giờ nó tự thức, kiểm lại nguồn rồi mới quyết có nhắn hay không.
- **Gợi ý và nhắc nhở, không phải thông báo.** Trợ lý chỉ nhắn khi điều đó mới, đúng lúc và làm được ngay: tối đa hai đoạn ngắn, một lời khuyên cụ thể, kèm link nguồn thật. Lời nhắc vào nhóm Nhắc lịch, gợi ý vào nhóm mới "Gợi ý của trợ lý" (mặc định vẫn tới tay bạn, hạ hay tắt ở trang Thông báo).
- **Bảo cải tiến là làm được, có hoàn tác.** Nói "cải tiến chính em" hay "sửa lại skill này", trợ lý tự sửa vai trò, hướng dẫn, skill, model của nó, trợ lý khác, skill, workflow, vòng lặp, bộ nhớ. Mỗi lần sửa có mã và sao lưu, nói "hoàn tác #12" là về bản cũ.
- **NAOSO sửa được chính mã nguồn của nó.** Khi GitHub đã kết nối với repo mã nguồn NAOSO (`vuongtex/naota`), trợ lý tự gắn repo vào chat, sửa trên nhánh riêng; NAOSO tự kiểm, mở PR và merge khi CI xanh.
- **Tự cập nhật lên bản vừa phát hành.** Bảo "cập nhật đi", NAOSO chờ lượt chat xong rồi chạy đúng quy trình của nút Cập nhật, bản mới lỗi thì tự lùi.
### Sửa lỗi
- **Bấm vào file team vừa ghi là mở ra đọc được.** Trước đây bấm link file trong chat nhóm không thấy gì xảy ra. Nay file mở ngay trong khung chat của nhóm, bấm X để quay lại cuộc trò chuyện, chữ đang gõ dở vẫn còn.
- **Trang nào chưa có chỗ cho trình sửa thì file mở dạng bảng nổi**, ví dụ link file ở trang Việc, nên không còn chỗ nào bấm mà không thấy gì.
### Cải thiện
- **Bật Auto hỏi lại một lần**, nói rõ là trao toàn quyền. Câu cũ "Auto không phải Toàn quyền" đã thay bằng câu đúng với cách chạy mới.
- **Chỉ bạn ra lệnh mới sửa được.** Lượt tự thức của Auto và bot nói với khách chỉ được đề xuất. Các câu dặn cũ mâu thuẫn trong prompt đã được thay cho khớp.

## [1.40.0] - 2026-11-15
### Thêm mới
- **Link mở thẳng một trang của dashboard.** Link dạng `#p=tasks` (hay tên trang khác) mở đúng trang đó, kể cả khi tab NAOSO đang mở sẵn.
- **Huỷ việc nền ngay trong chat.** Bảo NAOSO huỷ một việc là việc rời hàng đợi, việc đang chạy dừng luôn, lý do được ghi vào nhật ký. Khi trả một việc chưa đạt về làm lại, có thể dặn thêm cách sửa và lần làm lại sẽ theo lời dặn đó.
- **Nối Fanpage có thêm ô "Đọc số liệu bài viết".** Ô tuỳ chọn này xin quyền đọc lượt tiếp cận, lượt lưu của bài. Bảng kiểm tra Messenger báo Trang đã có quyền này chưa.
### Sửa lỗi
- **Việc chạy nền NAOSO tự bật khi chat bằng API key báo xong đúng lúc.** Trước đây việc kẹt ở trạng thái "đang chạy" tới khi khởi động lại máy chủ.
- **Cuộc chat đã ghim model giữ nguyên model đó.** Khi model ghim tạm hết lượt hoặc mất đăng nhập, lượt chat chạy tạm bằng model chính, rồi tự quay lại model đã ghim khi dùng được lại.
- **Link file kèm số dòng (kiểu `agents/x.md#L66-L75`) mở đúng file.** Câu trả lời không còn bị gắn cảnh báo sai "không tìm thấy file trong brain".
- **Hội thoại Messenger hiện tên khách thay vì một dãy số.** Khi Meta không cho đọc hồ sơ, NAOSO lấy tên từ cuộc trò chuyện của Trang, và tự thử lại sau 10 phút nếu lần trước không lấy được.
- **Cúp máy khi NAOSO còn đang làm việc được giao trong cuộc gọi thì việc không bị bỏ.** NAOSO làm nốt rồi gửi kết quả vào khung chat của cuộc gọi, kèm thông báo.
- **Đường gọi Tự động không tự chuyển sang ChatGPT Live chỉ vì máy có sẵn phiên Codex.** ChatGPT Live chỉ được chọn khi ChatGPT là model chính hoặc đã kết nối ở trang Models.
### Cải thiện
- **Các dòng hệ thống NAOSO gắn dưới câu trả lời không còn xưng cứng "mình".** Dòng theo dõi việc chạy nền, đính chính lời hẹn, nhắc trí nhớ, link không thấy file viết không đại từ, nên không lệch với cách xưng hô đã chọn.

## [1.39.0] - 2026-11-15
### Thêm mới
- **Ô "Ghi nhớ đăng nhập trên máy này" ở màn đăng nhập.** Để tích như cũ thì máy này giữ đăng nhập 30 ngày. Bỏ tích khi dùng máy của người khác: đóng trình duyệt là thoát, để yên 4 giờ hoặc quá 24 giờ NAOSO cũng tự đăng xuất.
- Trang Bảo mật đánh dấu thiết bị nào đăng nhập kiểu không ghi nhớ.
- **Bấm vào đoạn trích là cuộn về đúng câu gốc.** Trích một câu trong câu trả lời dài để hỏi tiếp, sau này chạm vào đoạn trích đó trong tin của bạn là khung chat tự cuộn lên đúng câu ấy và tô sáng nó vài giây.
- Câu gốc nằm ở phần tin cũ chưa tải thì NAOSO tự tải thêm để tìm. Chạy ở cả khung chat chính lẫn trang Nhóm.
### Sửa lỗi
- **Bảng chọn model mở ngay trên nút model.** Trước đây khung soạn tin cao (có file đính kèm, gõ nhiều dòng) thì bảng bị đẩy lên xa nút, và danh sách dài còn bị cắt mất mấy dòng đầu. Giờ bảng chọn model, mức suy nghĩ, hạn mức gói và menu "+" đều mở sát hàng nút, và luôn nằm trọn trong màn hình.
- **Menu "+" ở trang Nhóm cũng vậy**, kể cả bảng chọn thư mục và GitHub mở từ menu đó.
- **Nút "Đẩy lại" và dấu chấm than ở thẻ GitHub không còn kẹt mãi.** Việc đã lỡ lưu một tên nhánh bị trùng trên GitHub (từ trước bản sửa trước) vẫn cứ đẩy vào đúng tên đó, nên lần thử lại nào cũng báo "có commit mà máy này không có". Giờ khi chưa đẩy lên được lần nào, NAOSO chọn lại tên nhánh còn trống (hoặc theo nhánh đang mở ở máy), đẩy lên và mở PR, dấu chấm than tự tắt.
- **Việc GitHub thứ hai trong một khung chat không còn kẹt ở bước đẩy lên.** Tên PR và tên nhánh giờ lấy từ chính câu yêu cầu, bỏ qua các dòng ngữ cảnh như "[NGỮ CẢNH GIAO DIỆN: ...]", nên mỗi việc có tên riêng. Nếu tên đã có người dùng ở máy hay trên GitHub, NAOSO tự thêm -2, -3 rồi đẩy lên, không còn dừng với câu "có commit mà máy này không có, NAOSO không ghi đè".
- **Kết nối Google Workspace làm được việc thật trên Form, Drive và Sheets.** Trước đây thẻ chỉ bật bộ công cụ rút gọn, nên NAOSO không sửa được câu hỏi Form, không đọc câu trả lời, không xem thư mục Drive, không đổi tên hay chép file, không thêm tab hay ghi nối dòng vào Sheets. Giờ đủ cả, không phải đăng nhập Google lại.
- Kết nối đã tạo từ trước tự lên bộ công cụ đầy đủ sau khi cập nhật.
- **Sửa compose trong hPanel rồi bấm Deploy không còn bị chặn.** Bản 1.37.0 làm file Hostinger dài 33.167 ký tự, quá trần 32.768 của hPanel. File giờ còn chưa tới 30.000 ký tự, phần bảo vệ cập nhật vẫn chạy y như cũ.
- Mở NAOSO lần đầu trên một trình duyệt mới không còn hiện nhầm dòng đỏ "Phiên đăng nhập đã hết hạn".
- **Lịch nhắc ở mức chỉ đọc xem được Việc của tôi.** Trước đây lịch nhắc kiểm tra tiến độ báo "không kiểm tra được"; giờ nó đọc được danh sách, còn thêm, sửa, xoá, tích vẫn cần quyền ghi.
### Bảo mật
- **Chia sẻ file hay lịch cho người khác cần Toàn quyền.** Cũng vậy với xoá cả một tab, danh sách việc hay nhóm danh bạ, tạo bộ lọc Gmail và xuất bản Apps Script. Ở mức Chỉ đọc, NAOSO không chép được file Drive hay ghi dòng vào Sheets.

## [1.38.0] - 2026-11-14
### Thêm mới
- **Gửi tin Zalo dạng trả lời có trích dẫn.** Khi bạn bảo NAOSO trả lời đúng một tin cụ thể, tin gửi đi hiện kèm khung trích tin gốc, giống bấm "Trả lời" trong Zalo. Chỉ trích được tin chữ. Kết nối Zalo tự chuyển sang naota-zalo 1.11.0 ở lần chạy tới.

## [1.37.0] - 2026-11-13
### Thêm mới
- **Model Claude mới tự hiện trong trình chọn model.** NAOSO đọc thêm danh mục model mà Claude Code tải về từ Anthropic, nên model vừa ra (bản CLI đang cài chưa ghi sẵn tên) cũng hiện ngay, không phải chờ bản NAOSO mới ghi thêm tên.
- **Chọn được cả thư mục làm tài liệu.** Ô tìm ở phần Thêm file của dự án, cộng sự, cuộc trò chuyện và nhóm (lúc tạo nhóm lẫn tab Thông tin) giờ hiện cả thư mục khớp tên, có icon thư mục riêng. Bấm Thêm là gắn cả thư mục, không phải chọn từng file.
- **NAOSO biết trong thư mục có gì.** Thư mục chưa ghim thì NAOSO thấy đường dẫn và tự mở file bên trong khi cần. Ghim thì danh sách file trong thư mục được nạp sẵn vào mỗi lượt. Thư mục thêm vào nhóm được ghim sẵn.
- **An toàn hơn cho thư mục.** Hàng thư mục không có nút xoá khỏi bộ não, chỉ có gỡ khỏi danh sách. Bấm vào tên thư mục là mở nó ở trang Tệp tin.
- **Project tự học ngữ cảnh.** Trong lúc làm việc ở một project, NAOSO tự ghi lại điều bền và riêng của project (sự thật, quyết định đã chốt, thuật ngữ) và dùng lại ở mọi cuộc sau trong project. Xem, sửa, xoá ở tab mới "Đã học". Ô Hướng dẫn vẫn là của bạn: NAOSO chỉ sửa khi bạn bảo thẳng.
- **Thả tài liệu vào chat là đủ.** File hay link dùng lâu dài được NAOSO tự gắn vào project kèm một dòng nói nó chứa gì, nên nó mở đúng tài liệu mà không cần ghim cả file.
- **Cộng sự và nhóm cũng có mô tả tài liệu.** Chat riêng với một cộng sự, nó tự gắn và mô tả tài liệu của mình; tài liệu nhóm có dòng mô tả cho mọi thành viên đọc.
### Sửa lỗi
- **Gắn repo riêng tư vào chat không còn hỏng khi nhánh chính có file mới.** Trước đây repo riêng tư chỉ gắn được lần đầu; hễ nhánh chính có thêm hoặc đổi file là chat mới báo `could not fetch ... from promisor remote`.
- **Đổi nhánh gốc của chat cũng chạy với repo riêng tư.** Cùng lỗi đó làm nút Đổi nhánh và việc tạo lại nhánh sau khi merge thất bại; cả hai đã được sửa.
- **PR của repo riêng tư bị xung đột giờ được NAOSO tự gộp lại.** Trước đây vòng sửa xung đột dừng ngay ở bước tải nhánh chính, vì phần chạy lệnh của AI không có quyền vào GitHub. Giờ NAOSO tự tải nhánh chính về trước, AI chỉ còn việc gộp và giải quyết xung đột.
- **Mất mạng lúc đó thì NAOSO chờ rồi thử lại.** Vòng sửa không còn bị tiêu mất vào một lần gộp chắc chắn hỏng; thẻ repo ghi rõ lý do đang chờ.
- **Bộ kiểm tra tự động xanh trở lại.** Hai bản cập nhật GitHub vừa rồi vào cùng lúc làm một bài kiểm tra báo đỏ sai; bài đó đã được viết lại. Cách NAOSO chạy không đổi gì.
- **Vòng sửa xung đột chạy được trên máy chưa khai tên và email cho git.** Trên máy chủ mới hoặc trong Docker, lệnh gộp nhánh của AI dừng ngay với lỗi `empty ident name`. Giờ mỗi repo gắn vào chat có sẵn danh tính, là tài khoản GitHub bạn đã kết nối.
- **Commit do AI tự tạo trong repo đó giờ đứng tên giống commit của NAOSO.** Nếu bạn đã tự khai tên và email riêng cho repo thì NAOSO giữ nguyên.
- **Dùng lâu không còn ì dần.** Mỗi lần mở trang Trò chuyện, trình duyệt giữ lại cả trang cũ trong bộ nhớ, đổi trang càng nhiều máy càng nặng. Giờ trang cũ được dọn sạch.
- **Màn Đồ thị hết khựng.** Đồ thị nhớ chỗ các chấm đã nằm nên lần mở sau hiện ngay, không tính lại từ đầu (bộ não 2.600 ghi chú: quãng đứng hình dài nhất từ hơn 1 giây xuống khoảng 0,2 giây). Chấm vừa rê qua cũng không còn sáng mãi và vẽ liên tục sau khi chuột đã rời đi.
- **Bộ cài Windows không còn bị thay file mới vô cớ.** File `Naota-Setup.exe` chưa ký số nên trình duyệt và trình diệt virus chỉ nhận ra nó qua mã băm. Trước đây cứ sửa script cài (kể cả script của Linux) là file bị thay, và mỗi lần thay thì Edge lại báo "isn't commonly downloaded" từ đầu. Giờ file chỉ đổi khi chính bộ cài thay đổi.
- **Hướng dẫn cài nhanh có thêm cách gỡ khi bị chặn.** Thêm bước bấm **Keep anyway** khi Edge hoặc Chrome không chịu lưu file, và một dòng lệnh cài không cần file exe cho máy bị trình diệt virus hoặc Smart App Control chặn.
- **Dùng Team nhiều không còn làm rớt kết nối tới máy chủ.** Team càng chạy nhiều lượt thì mỗi lần mở team NAOSO càng lâu mới cộng xong mức dùng của nó: team vài nghìn lượt mất cả phút, trang chờ quá 30 giây thì báo mất kết nối rồi gọi lại, và cả máy chủ đứng theo. Giờ việc này nhanh hơn khoảng 100 lần và không bao giờ chạy chồng lên nhau.
- **Mỗi lần gọi model không còn làm máy chủ khựng.** Sổ mức dùng từng giữ một dòng cho mỗi lần Team gọi model suốt 30 ngày và bị ghi lại toàn bộ sau mỗi lần gọi, nên file phình tới hàng chục MB, chat thường cũng chậm theo. NAOSO tự dọn file này lúc khởi động, số liệu mức dùng giữ nguyên.
- **Đang xem trang Nhiệm vụ không còn bị khựng định kỳ.** Cứ 30 giây (5 giây khi có việc đang chạy) trang lại vẽ lại toàn bộ danh sách dù không có gì mới, làm màn hình đứng một nhịp và mất chỗ đang rê chuột. Giờ không có gì đổi thì không vẽ lại.
- **NAOSO không còn đứng hình khi đĩa của máy chủ trả lời chậm.** Trên VPS, mỗi lần đĩa chậm vài giây là mọi trang, bot và kết nối cùng đứng theo, có lúc máy chủ bị coi là sập. Nặng nhất ngay sau khi cập nhật. Giờ các việc chạy liên tục (kiểm tra đăng nhập, hub MCP, bot, link chia sẻ) không còn phải chờ đĩa.
- **Cập nhật bản Docker xong, các nguồn MCP không phải tải và cài lại từ đầu.** Phần đã cài được giữ trên ổ dữ liệu, nên máy chủ không bị dồn việc lúc vừa khởi động lại. Riêng lần cập nhật lên bản này vẫn cài lại một lần cuối.
- **Lúc khởi động, NAOSO mở các nguồn MCP theo từng nhóm nhỏ** thay vì tất cả cùng lúc, để máy chủ nhỏ không bị quá tải.
- **Nhóm không còn hiện hồ sơ của một người.** Trước đây ô ghi chú của một nhóm Zalo hiện hồ sơ của người nhắn đầu tiên trong nhóm, như thể cả nhóm là một khách. Giờ nhóm có ghi chú riêng của nhóm, sửa ở đó không đụng tới hồ sơ của ai.
- **Bình luận Facebook, Instagram, Threads không được ghi hồ sơ.** Người bình luận không nhắn tin cho shop, nên A.I. không ghi hồ sơ từ các luồng bình luận nữa, và bot trả lời công khai cũng không mang theo hồ sơ học từ chat riêng.
- **Thẻ OpenAI Compatible và Claude Compatible không còn báo "Chưa lấy được danh sách model" oan.** NAOSO đọc được danh sách model của nhiều kiểu cổng hơn, và Base URL gõ thiếu `/v1` thì tự tìm đúng địa chỉ. Máy nâng cấp từ bản cũ cũng tự hiện lại model.
- **Tên model bạn tự gõ luôn nằm trong bảng chọn**, kể cả khi cổng có danh sách riêng hoặc tạm thời không trả danh sách.
- **Khi thật sự không có danh sách, bảng chọn nói rõ vì sao** (sai địa chỉ, key bị từ chối, cổng không báo model) và có lối bấm sang trang Models để sửa. Sửa xong mở lại là thấy ngay, không phải chờ vài phút.
- **Key vừa kết nối không còn tự biến mất** nếu đúng lúc đó NAOSO đang tải danh sách model của một thẻ khác.
- **Bấm dừng ghi âm phản hồi ngay.** Thanh ghi chuyển sang "Đang viết lại câu cho đúng" ngay khi bấm, và đoạn ghi âm được gửi đi nghe lại luôn chứ không chờ trình duyệt đóng mic xong.
- **Bước viết lại câu nhanh hơn nhiều.** Lớp sửa từ trước đó có lúc tốn vài giây, nay chỉ vài phần trăm giây. Model nhanh không còn "nghĩ" hết lượt rồi trả câu rỗng, máy chạy gói đăng ký thì model chính nghĩ ở mức thấp nhất cho việc này.
- **Đọc dài không còn mất chữ.** Câu dài hơn khoảng 2.000 ký tự trước đây bị cắt cụt sau bước viết lại, nay giữ đủ từng chữ.
- **Bớt đổi nhầm chữ thường thành tên riêng.** "đã viết" không còn thành "NAOSO", "cần và" không còn thành "Canva".
- **Lấy câu gợi ý rồi xóa bớt thì gợi ý không còn mất.** Trước đây nhấn Tab lấy cả câu (hoặc lấy hết từng chữ) rồi xóa vài chữ là phần gợi ý biến mất luôn. Giờ xóa đến đâu, phần còn lại hiện xám lại đến đó. Xóa hết ô chat thì câu gợi ý hiện lại nguyên vẹn. Gợi ý chỉ mất khi bạn gửi tin.
- **Máy tính cũng có dấu > sau câu gợi ý.** Trước đây dấu này chỉ hiện trên điện thoại. Giờ trên máy tính bấm chuột vào dấu **>** ngay sau chữ cuối là lấy cả câu.
- **NAOSO không còn biến mất (lỗi 404) sau khi cập nhật.** Trên VPS ổ đĩa chậm, Watchtower hết giờ đúng lúc đang xoá container cũ, bỏ dở mà không dựng bản mới, nên NAOSO mất hẳn khỏi Docker cho tới khi Redeploy.
- Thêm container canh gác `naota-guard`: thấy NAOSO biến mất hay bị dừng giữa chừng quá 2 phút là tự dựng lại (lên đúng bản mới) hoặc bật lại. NAOSO bạn tự bấm dừng thì nó để yên.
- Mỗi lần cập nhật bằng nút bấm có 30 phút thay vì 10. Cần Redeploy một lần để nhận file compose mới.
### Cải thiện
- **Mở NAOSO nhanh hơn rõ rệt.** Màn "Đang khởi động NAOSO…" trước đây luôn đứng đủ 4 giây trên máy có hơn một trang cuộc chat, dù dữ liệu đã về sau khoảng 1 giây. Giờ dữ liệu về là app hiện ngay. Đồ thị bộ não cũng không còn được dựng ngầm khi bạn mở thẳng vào Trò chuyện hay Cộng sự.
- **Để yên thì NAOSO gần như không tốn máy.** Vành của linh vật, nền sao và đồ thị không còn bắt trình duyệt làm việc 60 lần mỗi giây khi không có gì thay đổi, nên cuộn và gõ mượt hơn, máy đỡ nóng.
- **Trang Nhiệm vụ mở mượt hơn hẳn.** Trước đây mỗi lần mở, trang vẽ lại toàn bộ danh sách hai lần và dựng cả bản máy tính lẫn bản điện thoại. Giờ chỉ vẽ một lần, đúng bản đang hiện. Với 170 việc trên máy chậm: quãng đứng hình từ 0,45 giây xuống khoảng 0,1 giây, trên điện thoại gần như không còn.
- **Trang Cộng sự mở nhanh hơn.** Danh sách trợ lý trước đây bị vẽ lại năm lần mỗi lần mở trang, nay chỉ một lần, nên rê chuột và cuộn không còn bị giật lúc trang vừa hiện.
- **Gõ tìm việc không còn trễ chữ.** Danh sách lọc theo sau khi bạn ngừng gõ một nhịp ngắn, thay vì vẽ lại sau từng chữ.
- **Câu gợi ý không còn biến mất khi bạn gõ chữ đầu tiên.** Gõ theo câu gợi ý thì phần còn lại vẫn hiện màu xám ngay sau chữ bạn gõ, kể cả khi gõ không dấu hay đang gõ dở một chữ. Nhấn **Tab** để lấy hết phần còn lại, nhấn **mũi tên phải** để lấy từng chữ. Trên điện thoại không còn nút Tab ở hàng nút: có một dấu **>** nhỏ ngay sau chữ cuối của câu gợi ý, chạm vào là lấy câu đó.
- **Gõ khác đi thì NAOSO đoán nốt câu.** Dừng gõ một nhịp, NAOSO viết tiếp phần còn lại của câu bạn đang gõ theo ý mới của bạn, giống gợi ý chữ trên iPhone. Máy có key API (Groq, OpenAI...) thì gần như tức thì. Chỉ dùng gói thuê bao thì chậm vài giây và tối đa 5 lần mỗi lượt, để không ăn vào hạn mức.
- **Câu gợi ý dài hiện đủ.** Ô chat tự cao lên để thấy cả câu, trên điện thoại không còn bị cắt giữa dòng. Áp dụng cho chat chính và trang Nhóm.
- **Duyệt nhiều nhóm chờ cho bot bằng một lần bấm.** Trong bảng Tình trạng của bot, mỗi nhóm hay người đang chờ là một ô tích, có **Chọn tất cả** và một thanh nút **Cho phép** / **Bỏ qua** chung. Trước đây chín nhóm chờ là chín lần mở bảng rồi bấm.
- **Bảng không tự đóng sau mỗi lần bấm.** Duyệt xong một loạt, bảng ở lại với những dòng còn chờ. Nút ghi sẵn số dòng đang tích, ví dụ "Cho phép (9)".
- **Dễ đọc hơn trên điện thoại.** Tên nhóm chữ to, cả dòng bấm được, thanh nút luôn nằm trong tầm ngón tay dù danh sách dài.
- **Bỏ nút chữ "Tab" ở hàng nút dưới ô chat.** Dấu **>** đã làm việc đó, nên hàng nút chỉ còn các nút vốn có (thêm file, model, mức suy nghĩ, mic, gửi). Phím Tab trên bàn phím vẫn lấy câu gợi ý như cũ.
- **File, thư mục và link gộp một tab "Tài liệu".** Phân biệt bằng biểu tượng, nút Thêm tài liệu có cả dán link, khung gọn hơn một tab.
### Bảo mật
- **Hook và cấu hình git trong repo không còn đọc được token GitHub.** Trước đây một hook nằm trong bản clone (ví dụ do `npm install` kiểu husky cài, hoặc do model tạo) chạy đúng lúc NAOSO tải về hay đẩy code và thấy được token. Giờ các lệnh git có mang token của NAOSO bỏ qua mọi hook của repo.
- **Token chỉ đi tới đúng repo trên GitHub.** Nếu cấu hình git của bản clone bị sửa để lái kết nối sang nơi khác (đổi `origin`, `insteadOf`, proxy), NAOSO dừng lại và nói rõ dòng nào cần gỡ, thay vì gửi token đi.
- **Thay đổi cần biết:** hook `pre-push` của repo không còn chạy khi NAOSO đẩy code (bộ kiểm tra của NAOSO và CI vẫn chạy như cũ). Repo dùng Git LFS: file LFS mới tạo trong chat chưa được tải lên theo lần đẩy.

## [1.36.0] - 2026-11-13
### Thêm mới
- **Agent chọn ChatGPT giờ chạy đúng bằng ChatGPT trong workflow nền giới hạn công cụ.** Trước đây các bước đó luôn chạy bằng Claude Code dù bạn chọn ChatGPT. Bước chỉ được gọi đúng danh sách công cụ của nó, giữ mức quyền của việc, không có lệnh máy, web hay tác tử con.
- Máy chưa cài Codex thì bước đó vẫn chạy bằng Claude Code như trước, không báo lỗi.
- **Tạo team kèm tài liệu ngay từ đầu.** Hộp Tạo team có thêm mục "Thêm tài liệu cho team (file, link)": tìm file có sẵn trong brain theo tên, tải file từ máy, hoặc dán link. Cộng sự trong team đọc được các tài liệu này từ tin đầu tiên.
- **Không phải tải lại file đã có trong brain.** Tab Thông tin của mỗi team có ô tìm file trong brain, bấm Thêm là xong. File vẫn nằm nguyên chỗ cũ, không tạo bản sao.
- **Một team chạy được nhiều việc cùng lúc.** Trước đây mỗi team chỉ chạy một việc tại một thời điểm, nên việc của cộng sự này phải chờ việc của cộng sự kia xong. Giờ tối đa 3 việc chạy song song khi chúng thuộc các cộng sự khác nhau.
- **Việc của cùng một cộng sự vẫn chạy lần lượt** theo đúng thứ tự trong hàng chờ. Các việc do người điều phối lên kế hoạch cũng vậy.
- **Muốn việc sau chờ kết quả việc trước thì nói rõ trong yêu cầu.** Việc có câu như "sau khi ... xong", "lần lượt" hay "theo thứ tự" sẽ chờ mọi việc đứng trước nó xong rồi mới chạy, và không việc nào phía sau chen lên trước.
- **Team mới chạy việc tới khi xong.** Team tạo từ bản này không còn trần số lần trả lời và số bước của mỗi việc, nên việc không dừng giữa chừng để chờ bấm "Cho thêm lượt". Đổi lại một việc khó có thể tốn nhiều token hơn. Trần số lần trả lời mỗi ngày của team vẫn giữ nguyên, và việc vẫn tự dừng khi ra hai kết quả giống hệt nhau.
- Team đã có từ trước giữ nguyên giới hạn cũ. Muốn đổi thì vào Nâng cao, mục Giới hạn của team, tích "Không giới hạn" hoặc nhập lại con số.
### Sửa lỗi
- **Tạo ảnh ChatGPT không báo "không có tài khoản" khi mọi tài khoản đang nghỉ vì hết lượt chat.** NAOSO vẫn thử tài khoản đang bật đầu tiên, như trước khi có xoay tài khoản. Tài khoản đã tắt thì vẫn không được dùng.
- **Mở một Team đã chat nhiều giờ không còn làm cả app chậm lại.** Trước đây, mỗi lần mở Team trên màn hình rộng là tab Thông tin tự mở, và máy chủ đọc lại toàn bộ tin nhắn của nhóm để dò file và link. Nhóm càng dài càng chậm, và trong lúc đó tải tin nhắn, chuyển nhóm, gửi tin đều phải chờ. Giờ máy chủ nhớ kết quả, lần sau chỉ đọc tin mới. Đo với nhóm 3.000 tin: từ 1,5 giây mỗi lần mở còn 0,003 giây.
- Mục Tài liệu của một cuộc trò chuyện dài cũng nhanh theo, vì dùng chung cách đọc này.
- **Mở phiên chat mới với Claude Code không còn ghi lại toàn bộ cache khi bật tiết kiệm token.** Trước đây một dòng giờ đổi theo từng phút, cùng phần ký ức chọn theo câu hỏi, nằm trong phần prompt được cache, nên mỗi phiên mới phải ghi lại khoảng 25 nghìn token. Nay phần đó đi kèm tin nhắn đầu của phiên, còn prompt giữ nguyên giữa các phiên.
- **Quy ước ghi ở trang Hồ sơ giờ tới được model cả khi bật tiết kiệm token.** Trước đây ở các mức tiết kiệm (kể cả mức mặc định) hồ sơ bị bỏ cùng với mục lục ký ức, nên cách xưng hô hay cách trình bày bạn đặt một lần cho mọi brain chỉ có tác dụng khi tắt tiết kiệm.
- **Kiểm tra Messenger phát hiện được webhook không truy cập được.** Trước đây mọi dòng đều báo ổn trong khi đường HTTPS đã chết, nên bot không trả lời mà không rõ vì sao.
- **Link nhanh đổi địa chỉ thì Sửa tự động trỏ lại đúng địa chỉ đang chạy**, giữ nguyên đường dẫn nhận tin, và chỉ lưu sau khi Meta xác minh thành công.
- **Vòng hạn mức hết đỏ ngay khi gói dùng lại được.** Trước đây bạn đặt lại gói trên trang nhà cung cấp rồi mà vòng vẫn đỏ 100% và việc NAOSO tự làm vẫn nghỉ, cho tới giờ làm mới cũ.
- **Đọc được giờ mở lại có ghi cả năm.** Câu báo kiểu "try again at Nov 13th, 2026 3:32 PM" trước đây bị coi là không rõ lúc nào mở lại, nay hiện đúng giờ.
- **Việc nền bị từ chối vì hết lượt cũng làm vòng hạn mức đỏ.** Trước đây chỉ lượt chat mới ghi nhận, nên việc nền dùng cạn gói mà vòng vẫn xanh.
- **Lỗi "SDK engine: ProcessError... Check stderr output for details" giờ nói rõ lý do.** Khi Claude Code thoát trước khi trả lời, khung chat hiện đúng câu nó in ra thay vì một dòng không biết làm gì tiếp.
- **Ba ca hay gặp có luôn cách xử lý:** NAOSO chạy bằng tài khoản root, cấu hình nguồn dữ liệu (MCP) hỏng, và Claude Code trên máy quá cũ.
- **Việc nền chạy dự phòng bằng đúng model bạn chọn trên thẻ.** Trước đây lựa chọn đó bị bỏ qua: khi model việc nền hết lượt và việc rơi sang Claude Code, nó chạy model mặc định của CLI, thường là model tốn hạn mức nhất. Thẻ chưa chọn model thì vẫn chạy như cũ.
- **ChatGPT (hay Claude, Grok) mất đăng nhập thì NAOSO tự chuyển sang model khác đã kết nối.** Trước đây chỉ khi hết lượt mới chuyển, còn mất đăng nhập thì lượt nào cũng báo lỗi cho tới khi bạn đăng nhập lại.
- **Áp dụng cho cả bot trả lời khách và trợ lý có model riêng.** Bot hay trợ lý đặt model ChatGPT sẽ trả lời bằng model chính trong lúc ChatGPT chưa đăng nhập lại, khách không còn gặp lượt hỏng.
- **Có báo rõ để bạn biết.** Khung chat hiện dòng "Đang dùng ... vì ChatGPT mất đăng nhập", ô chọn model gắn nhãn "Mất đăng nhập", và chuông có một thông báo nhắc đăng nhập lại ở trang Models. Đăng nhập xong là dùng lại model cũ ngay.
- **Quy ước ở trang Hồ sơ giờ có tác dụng cả với câu trả lời đi đường tắt.** Trước đây còn sót: lời chào, lời cảm ơn (ở mọi mức) và câu hỏi đơn giản ở mức Siêu tiết kiệm vẫn được trả lời mà không có hồ sơ, nên NAOSO có thể xưng hô sai ngay ở câu chào đầu tiên.
- Câu trả lời tổng hợp từ dữ liệu vừa đọc (trên bộ não dùng API key) cũng theo hồ sơ.
- Hồ sơ trống thì không có gì thay đổi. Hồ sơ dài nhất (4.000 ký tự) làm một lượt đi đường tắt nặng thêm khoảng 1.400 token.
- **Mục Bộ phán xử luôn có trong menu "..." của thẻ bot.** Trước đây nó chỉ hiện khi bot ở chế độ Tự đánh giá, nên nhiều người tìm không thấy.
- **Bot chưa bật Tự đánh giá thì bảng nói rõ bộ phán xử đang nghỉ**, kèm nút Sửa để bật, thay vì một danh sách trống.
### Cải thiện
- **Màn "Đang khởi động NAOSO…" nhường chỗ cho app nhanh hơn.** Dữ liệu trang đầu về xong là màn này tắt gần như ngay.
- **Máy tải dữ liệu chậm không còn bị che tới 12 giây.** Trang đầu đã mở mà danh sách còn tải thì sau 4 giây app hiện ra, phần nào chưa xong tự hiện dòng "Đang tải" của nó như mọi trang khác.
- **Tìm file theo tên dễ trúng hơn.** Gõ nhiều từ như "bảng giá" sẽ ra cả `bang-gia-dich-vu.md`: tên file chỉ cần chứa đủ các từ, không cần đúng dấu gạch hay thứ tự. Áp dụng cho mọi ô tìm file theo tên, gồm ngăn Tài liệu của cuộc trò chuyện.
- **Dải việc đầu khung chat hiện đủ các việc đang chạy**, không chỉ một việc.
- Cần quay về kiểu từng việc một thì đặt biến môi trường `NAOTA_TEAM_JOBS=1`.
- **Tab cài đặt của Team gọn hơn.** Phần hiện sẵn chỉ còn những gì bạn cần quyết cho một team: thành viên, mục tiêu, người điều phối tự quyết đến đâu, hành động ra ngoài có cần duyệt không, tên và trạng thái team.
- **Nghiệm thu và mức dùng chuyển vào mục Nâng cao**, cùng chỗ với các con số giới hạn và quyền chi tiết. Không có gì bị bỏ đi, mở Nâng cao là thấy đủ như trước.
- **Mục tiêu của team được đưa lên ngay dưới danh sách thành viên.**
### Bảo mật
- **Công cụ Facebook và Meta Ads không còn đưa token cho AI.** Link "trang sau" và thông báo lỗi của Facebook có kèm token truy cập; nay NAOSO gỡ token trước khi trả kết quả cho model. Dữ liệu bài viết, bình luận và con trỏ phân trang giữ nguyên.

## [1.35.0] - 2026-11-13
### Thêm mới
- **Ô chat tự nhảy số thứ tự.** Dòng trên là `1. ...` thì xuống dòng sẽ có sẵn `2. `, giống trong Claude. Xuống dòng là Enter trên điện thoại, Shift+Enter trên máy tính (Enter trên máy tính vẫn là gửi). Có ở chat chính, Nhóm, Hội thoại và ô chạy thử chatbot.
- Xuống dòng lần nữa ở mục còn trống thì số tự mất để kết thúc danh sách. Chèn một dòng vào giữa thì các số bên dưới tự tăng theo.
- **Ghim thư mục lên đầu cây Vault.** Bấm nút ba chấm của thư mục rồi chọn "Ghim lên đầu". Thư mục nằm sâu bên trong cũng ghim được, không phải mở từng tầng để tới nó nữa.
- **Thư mục luôn mở sẵn.** Cũng trong menu đó, chọn "Luôn mở sẵn" thì mỗi lần mở NAOSO thư mục ấy đã xổ ra, ví dụ thư mục wiki.
- **Lưu theo từng brain, trên máy chủ.** Điện thoại và máy tính thấy cùng một cây, bản chạy trên VPS cũng dùng được. Đổi tên thư mục trong NAOSO thì ghim vẫn đi theo.
- **Bot Zalo chính thức nhận được file.** Khi Zalo chuyển file cho bot, NAOSO tải về và đọc luôn PDF, Word, Excel và file chữ, gửi kèm câu hỏi là trả lời theo file.
- **Không còn im lặng.** Zalo chưa có loại tin file riêng cho bot, nên khi Zalo không kèm nội dung thì bot nói thẳng là chưa nhận được và nhờ gửi ảnh chụp hoặc dán chữ. Trước đây bot im.
- **Chatbot trả lời được trên WeChat.** Ở Chatbot, Thêm kênh có thêm **WeChat**: bot chuyên trách trả lời người theo dõi WeChat Official Account của bạn, mọi cuộc chat vào chung Hộp thư và bạn tiếp quản được như các kênh khác.
- **Cài đặt gọn.** Form hiện sẵn địa chỉ webhook và Token để dán sang WeChat; bên NAOSO chỉ cần dán AppID và AppSecret. Bấm Kiểm tra là biết ngay IP nào cần thêm vào whitelist.
- **Cần biết:** WeChat chỉ cho tài khoản đã xác minh (hoặc tài khoản thử nghiệm) trả lời qua API, chỉ trong 48 giờ sau tin cuối của khách, gửi được chữ và ảnh. Hướng dẫn từng bước ở tài liệu 36.
- **Hồ sơ khách hàng.** Sau khi một cuộc chat riêng im khoảng 15 phút, model chạy nền tự ghi lại những gì cần nhớ về khách: tên, cách xưng hô, liên hệ, đang quan tâm gì, đã chốt gì, việc còn dang dở. Lần sau bot đọc hồ sơ này cùng 30 tin gần nhất nên không phải hỏi lại, kể cả khi khách quay lại sau vài tháng.
- **Ô ghi chú về khách thành mục Hồ sơ khách hàng** trong khung Thông tin của trang Hội thoại, dài tới 4.000 ký tự. Bạn vẫn sửa, ghi thêm hay xoá trắng được, phần bạn viết được giữ lại ở lần cập nhật sau.
### Sửa lỗi
- **NAOSO Store hiện gói "Trọn bộ".** Gói gồm nhiều loại trong một, như Quản lý khách hàng (CRM), trước đây không nằm ở tab nào nên không tìm và không cài được từ trang Store. Giờ có tab "Trọn bộ" ở cuối hàng tab.
- **Bộ cài Windows hết đứng im.** Trước đây lỗi nằm chờ bấm Enter trong cửa sổ đen bị che, hoặc một trình cài phụ (winget, npm, Grok, Antigravity) không chịu kết thúc là cả bộ cài treo. Giờ mỗi bước có giới hạn thời gian, quá giờ thì bỏ qua và đi tiếp.
- **Tải Git, Python, Node nhanh hơn nhiều** trên máy không có winget.
- **Đọc tiếng Anh vào mic không còn bị tự dịch sang tiếng Việt.** Sau khi bấm dừng, NAOSO nhờ mô hình viết lại câu cho đúng chính tả, và mô hình đôi khi trả về bản dịch tiếng Việt thay vì câu tiếng Anh đã nói (hay gặp ở câu dài, lần đọc thứ hai). Giờ câu nói bằng tiếng nào thì giữ đúng tiếng đó. Nếu mô hình vẫn dịch, NAOSO bỏ bản dịch và giữ nguyên lời đã nghe. Áp dụng cho mic ở chat chính, Nhóm, Hội thoại và trình sửa ghi chú.
- **Bot không còn quên khách sau mỗi lần cập nhật.** Trước đây lịch sử chat riêng của bot chỉ nằm trong bộ nhớ tạm, nên NAOSO khởi động lại là bot gặp khách cũ như người lạ. Giờ bot đọc lại cuộc chat từ Hộp thư, gồm cả câu bạn tự trả lời tay.
- **Đăng nhập được MCP có thông tin OAuth đặt ở máy chủ khác (impact.com).** Trước đây thẻ kết nối báo máy chủ không khai OAuth chuẩn MCP. Nay NAOSO đọc thông tin đó khi nó nằm trên https công khai, do chính địa chỉ MCP đã khai trả về, và đúng là của địa chỉ đó.
- **Tắt riêng bản tổng hợp Việc của tôi lúc 07:30 khi đã có Morning Brief.** Đặt `agenda_enabled: false` trong `Naota/my-tasks.json` của brain cần tắt. Không thay đổi task, nhắc deadline, lịch hẹn hay thông báo thói quen của brain đó. Mặc định các brain khác vẫn có bản tổng hợp như cũ.
- **Tag bot Zalo trong nhóm không còn bị nhầm là tag người khác sau khi NAOSO khởi động lại.** Lưu Zalo ID đã xác minh từ tin do chính tài khoản gửi, dùng lại khi khởi động lại và từ chối ID không khớp.
- **Tạo ảnh ChatGPT không mắc kẹt ở tài khoản hết lượt.** Khi tài khoản đang dùng báo lỗi hạn mức, NAOSO thử tài khoản ChatGPT đã đăng nhập tiếp theo theo thứ tự trong Models. Lỗi khác không tự gửi lại yêu cầu tạo ảnh và tài khoản bị tắt không được sử dụng.
### Cải thiện
- **Mỗi dòng trong cây Vault chỉ còn một nút ba chấm.** Tạo file, tạo thư mục, ghim, tải về, đổi tên, xoá đều nằm trong menu bấm ra, nên tên file không còn bị các nút che mất, nhất là trên điện thoại.
- **Cài trên Windows không còn cửa sổ đen riêng.** Tiến trình cài hiện ngay trong cửa sổ Setup: dòng "Bước 2/5", thanh chạy liên tục và một khung ghi từng việc đang làm.
- **Lỗi hiện ngay trong Setup.** Bước nào hỏng thì Setup nói rõ thiếu gì kèm đường dẫn nhật ký, trang cuối không còn báo "đã cài xong" khi chưa xong.
- **Bot xem lại 30 tin gần nhất của chat riêng thay vì 20.** Áp cho mọi kênh bot (Zalo Bot, Zalo cá nhân, Telegram, Messenger...). Cuộc chat có tin rất dài thì bot bớt từ tin cũ nhất. Nhóm vẫn xem 30 tin trước tin đang hỏi như cũ.
- **Chỉ chat riêng mà bot đã trả lời mới có hồ sơ.** Nhóm và các cuộc chat của bạn bè, người nhà trên nick Zalo cá nhân thì không. Mỗi 5 phút NAOSO làm tối đa 5 hồ sơ nên không tốn hạn mức dồn dập.
### Bảo mật
- **Bot của chủ không tải gì của người lạ.** Ảnh, tin thoại và file chỉ được tải về khi chat đã được bấm Cho phép.
- **Tin WeChat giả bị chặn từ cửa.** NAOSO kiểm chữ ký từng tin, từ chối yêu cầu cũ quá 15 phút, và tài khoản bật Chế độ an toàn thì chỉ nhận tin đã mã hoá.
- **Kết nối Chỉ đọc không còn xin phạm vi dạng `mcp:write`.** Khi đăng nhập theo kiểu NAOSO tự dò và máy chủ có sẵn phạm vi đọc (vd `mcp:read`), kết nối đặt Chỉ đọc bỏ các phạm vi có tên kết thúc bằng `write`. Kiểm tra tên tool của hub vẫn là lớp chặn chính. Nâng mức quyền sau đó thì phải đăng nhập lại.

## [1.33.0] - 2026-11-11
### Cải thiện
- **Khung chat trên điện thoại gọn hơn.** Vòng hạn mức, tên model và mức suy nghĩ gộp thành một viên duy nhất (ví dụ "Opus 5.5 Medium"), tên model không còn bị cắt thành "Op...".
- **Bấm vào viên đó là mở một bảng từ dưới lên**, có đủ ba thứ: hạn mức gói (mỗi khung một dòng), thanh mức suy nghĩ kèm Fast mode, và danh sách model có ô tìm. Chọn model xong bảng tự đóng; bấm X, bấm vùng mờ hoặc kéo xuống cũng đóng.
- Bản máy tính giữ nguyên ba nút và ba bảng nhỏ như trước.
- **Điện thoại: nút chọn model về khung nhập, đứng ngay cạnh nút mức suy nghĩ** y như bản máy tính. Bấm vào thì bảng chọn model mở ngay phía trên khung nhập, vừa khít bề ngang màn hình.
- **Thanh trên cùng gọn hơn:** chỉ còn nút menu, chuông thông báo và nút + hội thoại mới.

## [1.32.0] - 2026-11-11
### Thêm mới
- **Nút "Đúng trợ lý cũ, xác nhận tất cả" theo gói** trên trang Cộng sự. Khi NAOSO vẫn phải hỏi về nhiều trợ lý của cùng một gói, bấm một lần là xong, không phải mở từng thẻ.
- **Bấm tên file NAOSO tạo ngoài brain để mở ngay.** Ví dụ một bài giảng nằm trong ~/Documents. Trước đây khung chat chỉ hiện tên file như chữ thường. Giờ đường dẫn đầy đủ thành link, bấm vào là file mở bằng ứng dụng mặc định trên máy, như khi nhấp đúp trong Finder.
- Link chỉ hiện khi bạn dùng NAOSO ngay trên máy đang chạy nó. Trên VPS, qua tên miền hoặc trong Docker, đường dẫn vẫn là chữ như cũ để bạn sao chép. Link chỉ mở file trong thư mục người dùng. Chương trình và script không được chạy, NAOSO chỉ mở thư mục chứa chúng.
### Sửa lỗi
- **Cài lại gói Store không còn bắt xác nhận Auto từng trợ lý.** Gỡ rồi cài lại một gói, NAOSO tự nhận các trợ lý của gói là trợ lý cũ: công tắc Auto, mục tiêu và cuộc trò chuyện giữ nguyên. File bạn tự tạo trùng tên một trợ lý cũ thì vẫn được hỏi như trước.
- **Trợ lý chưa bật Auto và không có mục tiêu đang mở không còn báo "Cần xác nhận"** khi file của nó mất rồi có lại.
### Cải thiện
- **Màn chào mừng: nhập mật khẩu hai lần.** Hai ô không giống nhau thì NAOSO báo ngay và đưa bạn tới đúng ô cần sửa, chưa tạo tài khoản. Gõ nhầm một ký tự không còn làm mất quyền vào máy mới cài.
- **Có nút con mắt để xem mật khẩu.** Bấm là hiện cả hai ô cùng lúc để so cho dễ, bấm lần nữa là ẩn lại.

## [1.31.0] - 2026-11-11
### Thêm mới
- **Hộp thư báo khi câu bot trả lời chưa tới khách trên Zalo cá nhân.** Trước đây câu bot soạn xong là hiện trong Hộp thư như đã gửi, dù Zalo từ chối hay gửi hết giờ. Giờ tin gửi được thì không hiện gì thêm. Tin chưa gửi được, tin chưa rõ kết quả hoặc tin bị bỏ vì khách nhắn thêm sẽ có một dòng nhỏ ngay dưới, kèm lý do. Tin kẹt ở trạng thái đang gửi quá 5 phút tự chuyển thành chưa rõ kết quả.
- **Kết quả tool lớn không còn bị cắt mất phần giữa.** NAOSO cất bản đầy đủ, đưa cho model phần gọn kèm mã tham chiếu, và model đọc lại đúng phần nó cần. Báo cáo hết thiếu đơn, lại tốn ít token hơn trên mọi bộ não.
- **Tính bằng code, không nhẩm.** Tool `naota_query` tự lật hết các trang rồi cộng, đếm, xếp hạng bằng SQL chỉ đọc. Model lớn hay nhỏ đều ra cùng một con số.
- **Trinh sát bằng model nền.** Việc đọc nhiều nguồn có thể giao cho model việc nền (`naota_scout`), chỉ kết luận quay về khung chat. Trinh sát chỉ đọc, không gửi hay tạo gì.
- **Việc định kỳ nhớ cách lấy số.** Sau hai lần chạy giống nhau ở hai ngày khác nhau, NAOSO tự lấy sẵn dữ liệu cho lần sau. Chưa chắc về ngày tháng thì chạy như cũ.
### Sửa lỗi
- **Trình kết nối không khởi động được không còn bị báo nhầm là "hết phiên đăng nhập".** NAOSO nhận lỗi đăng nhập bằng cách tìm số 401 trong câu lỗi, nên khi đường dẫn cài đặt tình cờ có chứa 401, lỗi "không tìm thấy file" hiện thành lời mời bấm Kết nối lại. Giờ 401 (và 502, 503, 504) chỉ được tính khi đứng riêng như một mã lỗi.
- **Gỡ gói ở Store nay nói rõ đồ của gói nằm ở brain nào.** Cộng sự và skill của một gói chỉ được đặt vào brain đang mở lúc cài. Trước đây đứng ở brain khác bấm gỡ là mất đồ ở brain kia mà màn xác nhận không nói đó là brain nào.
- Thẻ gói cũng ghi rõ khi đồ của gói nằm ở một brain khác với brain đang mở, thay vì chỉ ghi "Đã cài".
### Cải thiện
- **Tìm tool gọn hơn**, và mục Đề xuất ở trang Mức dùng cho biết kết quả tool đã giữ được bao nhiêu ngoài hội thoại.

## [1.30.0] - 2026-11-11
### Thêm mới
- **Công cụ hay dùng được ghim sẵn theo từng brain.** Khi brain đấu nhiều nguồn, công cụ phải "tìm rồi mới gọi", tốn thêm một vòng mỗi lần dùng. Giờ NAOSO tự đếm công cụ nào mỗi brain gọi nhiều nhất và ghim sẵn vài cái (mặc định tối đa 4, NAOSO Core tự nới tới 8 khi cần): công cụ đã ghim được gọi thẳng. Việc nền như loop được lợi nhiều nhất vì trước đây lần nào cũng phải tìm lại. Không phải cài gì, có thông báo ở chuông khi ghim.
- **Xem và tắt bằng lời.** Hỏi NAOSO "đang ghim công cụ nào" để xem danh sách kèm số lượt gọi thẳng và số lượt còn phải tìm. Nói "đừng ghim công cụ nữa" để tắt.
- **Model việc nền có chế độ Tự động, và là mặc định.** Trước đây việc nền chạy bằng model mặc định của nhà cung cấp, trên gói thuê bao thường là model mạnh và tốn nhất. Giờ NAOSO dùng nhà cung cấp của MAIN và chọn sẵn hai model từ danh sách của chính nhà đó: model nhẹ cho việc NAOSO tự làm (tự học, gợi ý câu tiếp theo, chấm điểm), model bậc giữa cho việc bạn giao chạy nền (nhắc hẹn, loop, Kanban). Trang Models ghi rõ hai model đang dùng. NAOSO chỉ chọn lại khi danh sách model của nhà đó thay đổi, và báo ở chuông mỗi lần chọn.
- **Mỗi việc nền tự tìm model vừa đủ cho nó.** Hai model trên chỉ là điểm xuất phát. Từng nhắc hẹn, từng loop, từng loại việc Kanban và tự học có một bậc riêng: hỏng vì model yếu thì lần chạy sau leo một bậc, chạy tốt nhiều lần liền thì thử xuống một bậc, không được thì quay lại. Lỗi do hết hạn mức, mất đăng nhập hay đứt kết nối không làm đổi model. Mỗi lần đổi có thông báo ở chuông kèm lý do.
- **Chỉnh việc nền bằng lời, không có ô cài đặt.** Nói "tiết kiệm token giúp anh", "việc gửi báo cáo phải thật chắc", "báo cáo sáng nay sai rồi" hay "việc nền đang chạy model gì": NAOSO ghi ý định của bạn cho mọi việc hoặc riêng một việc, điều chỉnh theo, và hoàn lại được một lần đổi model khi bạn bảo.
- **Model bạn tự chọn thì NAOSO không bao giờ đổi.** Bấm Đổi model ở khối Model việc nền và chọn một model: nó giữ nguyên. Muốn về Tự động thì chọn dòng "Tự động (khuyên dùng)" ở đầu danh sách. Máy đã cài: model nền còn nguyên cấu hình mặc định thì chuyển sang Tự động, bạn từng chọn model khác thì giữ nguyên.
- **Việc NAOSO tự làm tự nghỉ khi gói sắp hết hạn mức.** Cửa sổ 5 giờ của gói đã dùng từ 80% thì tự học và gợi ý câu tiếp theo chờ tới lúc hạn mức mở lại, phần còn lại để dành cho chat của bạn.
- **NAOSO Core giữ một vòng cải tiến chung.** Phần nào của NAOSO muốn tự điều chỉnh thì đăng ký một "núm chỉnh" với NAOSO Core. Vòng dời núm theo cùng một cách: mỗi lần một bước, trong khoảng cho phép, nhiều nhất một lần mỗi ngày, có ghi lý do, có thông báo ở chuông và hoàn lại được bằng lời. Vòng này chỉ là mã, không gọi model và không chạm vào lượt chat.
- **Tự học tự chỉnh ngưỡng mở mẻ.** Khi phần lớn các mẻ học gần đây không rút ra được gì (thường gặp khi bạn hay hỏi nhanh một hai câu), NAOSO Core tự nâng số lượt cần có trước khi mở một mẻ; các mẻ có ích trở lại thì tự hạ xuống. Lượt chưa đủ ngưỡng vẫn nằm chờ và được học cùng các lượt sau.
- **Dặn NAOSO nên học thế nào, bằng lời.** Nói "đừng ghi doanh thu từng ngày thành ghi nhớ" hay "chỉ ghi nhớ quyết định đã chốt": NAOSO Core giữ thành một bài học và mọi mẻ tự học đọc nó trước. Xem và thu hồi như bài học của mọi trợ lý.
### Cải thiện
- **Danh sách ghim tự theo thói quen.** Công cụ lâu không dùng tự rời danh sách, công cụ mới dùng nhiều tự vào. Danh sách của một brain đổi nhiều nhất một lần mỗi ngày và có giới hạn kích thước, nên prompt không phình và phần lưu đệm của nhà cung cấp ít bị làm mới.
- **Điều bạn dặn NAOSO Core được giữ nguyên.** Một giá trị bạn đặt bằng lời cho bất kỳ núm tự chỉnh nào thì NAOSO Core không tự đổi lại trong 30 ngày, kể cả sau khi khởi động lại.
- **Tự học mặc định chỉ học ký ức và wiki.** Học skill mở thêm một lượt phản biện mỗi mẻ và kéo theo cả phần chấm điểm skill chạy ngầm, là chỗ tốn hạn mức nhất khi bạn không gõ gì. Máy đã cài cũng được tắt một lần; cần thì bật lại công tắc Kỹ năng ở trang Tự học.
- **Tự học chạy 15 phút sau sự kiện cuối cùng, một lần cho cả cuộc trò chuyện.** Trước đây cứ 3 lượt chat là một mẻ học, nên một cuộc 12 lượt mở 4 mẻ đọc lại gần như cùng một đoạn. Giờ NAOSO chờ brain yên 15 phút (bạn hỏi thêm, việc nền chạy xong hay khách đang nhắn với chatbot đều tính lại từ đầu) rồi học một mẻ, mỗi tin nhắn chỉ đọc một lần. Cả ngày không có sự kiện nào thì không học và không tốn gì. Câu "ghi nhớ giúp" vẫn được học sau 30 giây, và brain bận liên tục (chatbot có khách suốt ngày) thì vẫn học sau tối đa 2 giờ.
- **Bỏ trần ngày của tự học.** Trần 40 mẻ và 15 triệu token mỗi ngày không hợp cho cả người dùng nhiều lẫn người dùng ít, và chạm trần thì NAOSO vẫn chạy mẻ học rồi chỉ không ghi file. Nhịp mới đã giữ số mẻ theo đúng số cuộc trò chuyện.
- **Gợi ý câu tiếp theo và các lượt chỉ cần chữ nhẹ đi nhiều.** Những lượt này (gợi ý câu tiếp theo sau mỗi lượt chat, bộ phán xử, phân loại sự cố, câu nhắc thói quen) không dùng công cụ nào nhưng vẫn gửi kèm cả bộ luật và mô tả công cụ của Claude Code. Phép đo sẵn có trong mã cho cùng một câu: 27.665 token khi gửi kèm, 183 token khi không. Giờ chúng không gửi kèm nữa.
- **Ghi nhớ học sai được tính vào kết quả.** Một ghi nhớ NAOSO tự học mà bạn bảo xoá được tính là một lần học sai, nên mẻ học sau tự dùng model mạnh hơn một bậc. Ghi nhớ do bạn tự viết bị xoá thì không ảnh hưởng gì.
- **Một chỗ để xem và hoàn lại.** Hỏi NAOSO "việc nền và tự học đang chỉnh gì": một câu trả lời gồm model của từng việc nền, các núm đang tự chỉnh, các thay đổi gần đây và bài học về cách học.

## [1.29.0] - 2026-11-11
### Cải thiện
- **Zalo cá nhân: có tin là NAOSO đọc ngay, không còn quét 20 giây một lần.** Trước đây NAOSO hỏi Zalo đều đặn cả ngày kể cả khi không có tin nào, và tin trong nhóm phải chờ tới 20 giây bot mới thấy. Giờ tin tới lúc nào NAOSO đọc lúc đó; ngày không có tin thì không đọc lần nào.
- Không có tin thì NAOSO không chạy nhịp nào cho Zalo. Tiến trình Zalo bị tắt thì NAOSO dựng lại ngay và đọc bù. Máy chưa lên bản Zalo mới vẫn chạy theo nhịp cũ, không mất tin.

## [1.28.0] - 2026-11-11
### Thêm mới
- **Lịch nhắc chạy việc nay gửi kèm ảnh nó vừa tạo.** Báo cáo định kỳ dạng ảnh (quảng cáo, doanh số theo mẫu cố định) trước đây chỉ tới Zalo Bot và Telegram phần chữ, còn ảnh nằm lại trong brain. Giờ ảnh có trong câu trả lời và được tạo trong đúng lượt chạy đó sẽ đi cùng, tối đa 4 ảnh mỗi lượt.
- Zalo Bot chỉ nhận ảnh, nên PDF hay bảng tính vẫn như cũ. Ảnh gửi lỗi không làm hỏng lượt nhắc: phần chữ vẫn tới.
### Sửa lỗi
- **Trợ lý tạo lại đúng tên cũ đã xác nhận được Auto.** Thẻ báo "Auto: Cần xác nhận" nhưng bấm vào thì cột phải không có hai nút "Đúng trợ lý cũ" và "Đây là trợ lý mới", nên không cách nào bật lại Auto. Nay hai nút hiện ra ngay dưới phần cài đặt của trợ lý.
- **Trang Models không còn làm app ì dần.** Mỗi lần mở trang để lại một lớp theo dõi thao tác kéo thả không bao giờ gỡ. Nay chỉ còn một lớp dùng chung.
- **Chatbot dùng gói ChatGPT nay tự chuyển tài khoản khi hết lượt.** Trước đây bot riêng luôn gọi bằng tài khoản 1, bỏ qua thứ tự tài khoản ở trang Models, nên tài khoản 1 hết lượt là bot báo lỗi 429 dù tài khoản khác còn dùng được.
- Bot chỉ đổi tài khoản khi chưa nói chữ nào và chưa gọi công cụ nào, nên khách không nhận tin trùng.
- **Claude trả lời lại trên máy Windows cài bằng npm.** Sau khi cập nhật, mọi lượt chat Claude báo "Refusing to execute batch script ...claude.CMD". NAOSO giờ tự tìm `claude.exe` thật nằm cạnh file đó (hoặc bản cài native, hoặc bản đi kèm SDK) nên không cần cài lại gì. Codex không dính lỗi này.
- **Codex chạy đúng mức suy luận đã chọn ngay sau khi NAOSO khởi động lại.** Trước đây, cho tới khi có người mở trang Models, bot và việc nền chạy bằng Codex rơi về mức mặc định của Codex (thường là cao) dù đã chọn thấp hay trung bình, nên chậm và tốn lượt hơn.
- **Việc nền chạy bằng Codex không còn bị bỏ cả lượt vì cổng công cụ lên chậm.** Trước đây cổng trả lời chậm hơn 20 giây là lượt nhắc hẹn hay lịch định kỳ đó hỏng luôn, phải chờ tới lần chạy kế tiếp. Giờ NAOSO chờ cổng tới 45 giây và tự thử lại một lần sau 30 giây. Lỗi này xảy ra trước khi gọi model nên thử lại không tốn lượt và không lặp hành động nào.
- Hiện lại mục Sửa cấu hình cho MCP tự thêm đã đăng nhập OAuth. Khi sửa URL, biểu mẫu giữ đăng nhập và chặn chuyển thông tin OAuth sang máy chủ khác.
- **Claude Fable 5.2 đã có trong ô chọn model.** Trước đây danh sách model Claude chỉ lấy từ bản Claude Code đang cài, nên máy nào Claude Code chưa lên bản mới thì không thấy model mới dù đã cập nhật NAOSO. Nay danh sách gộp cả model mà bản NAOSO biết, bản mới nhất đứng trên.
- **Thêm Claude Haiku 5.5 vào danh sách dự phòng và sửa giá quy đổi** của Fable 5.2, Opus 5.5, Sonnet 5.5, Haiku 5.5 trên trang Mức dùng.
- Công cụ được tìm qua Hub có thêm cách nhận tham số bằng chuỗi JSON, tránh mất các trường dữ liệu trên một số cổng tương thích. Tham số sai định dạng bị từ chối trước khi gọi công cụ; quyền truy cập vẫn giữ nguyên.
- **Bot nhóm tự gỡ các nhãn "bỏ lỡ" sai đã học trước đây.** Bản 1.28.0 chặn nhãn sai mới, còn nhãn cũ vẫn nằm trong kho và tiếp tục đẩy bot nói nhiều. Lần mở kho đầu tiên sau khi cập nhật, NAOSO gỡ nhãn "bỏ lỡ" gắn trên lượt thả cảm xúc, trả lại ngưỡng cho các nhóm bị kéo lệch, và thôi coi nhãn tự suy ra từ tin của chủ là lời chủ dạy.
- Lời chủ dạy thật (bấm 👍/👎, bảo bot im, dạy trong chat) giữ nguyên.
- **Bot nhóm không còn tự học sai rằng phải trả lời lượt thả cảm xúc.** Chủ thả tim vào tin của khách, hay một người thả hai cảm xúc liền nhau, từng bị tính là bot "bỏ lỡ" tin trước đó, khiến bot nói nhiều dần lên ở đúng những nhóm nó im là đúng.
- Chữ "up" trong câu thường như "up ảnh giúp em" và "hỏi lại" trong một câu dặn dài không còn bị hiểu là khách hỏi lại vì không ai trả lời.
- Nhãn bot tự suy ra từ tin của chủ không còn được tính nặng như lời chủ dạy trực tiếp.
- **Nhóm (Team) không còn kẹt ở tài khoản đã hết lượt.** Thẻ Claude Code, ChatGPT hay Grok Build có nhiều tài khoản thì lượt của cộng sự trong nhóm giờ chạy trên tài khoản còn hạn mức, giống chat và việc nền. Trước đây nhóm luôn chạy tài khoản 1, nên tài khoản 1 hết lượt tuần là cả nhóm báo "You've hit your weekly limit" dù tài khoản kia vẫn còn.
- **Hết lượt giữa lượt nhóm thì tự chạy lại bằng tài khoản kế.** Tài khoản báo hết lượt trước khi gọi công cụ nào: NAOSO cho nó nghỉ và chạy lại ngay, tin trả lời ghi rõ đang dùng tài khoản nào. Bước đã gọi công cụ thì không chạy lại, để không gửi hay đăng hai lần.
- **Câu báo hết lượt không còn bị đăng thành câu trả lời của cộng sự.** Claude Code đôi khi in câu đó như một câu trả lời thường, nhóm giờ nhận ra và xử lý như lỗi hết lượt.
- **Workflow cũng xoay tài khoản.** Bước workflow chạy bằng Claude Code hay ChatGPT bắt đầu trên tài khoản còn lượt; tài khoản hết lượt khi bước chưa làm gì thì bước đó tự chạy lại bằng tài khoản kế và lần chạy đi tiếp. Trước đây cả lần chạy dừng với câu "gói hết lượt" dù tài khoản kia vẫn còn.
- **Thẻ ở trang Models ghi đúng tài khoản đang dùng.** Dòng đầu thẻ hiện tên, email và gói của tài khoản đang chạy. Trước đây nó luôn ghi tài khoản 1, nên thẻ đang chạy tài khoản Max vẫn đề "Pro".
- **Bước quy trình nay chạy đúng mức suy luận của trợ lý.** Trước đây mức suy luận đặt cho một trợ lý chỉ có tác dụng khi chat và trong nhóm; bước quy trình, kể cả việc Kanban giao theo quy trình, luôn chạy ở mức mặc định của model. Trợ lý chưa đặt mức thì bước vẫn chạy như cũ.
### Cải thiện
- **Câu trả lời dài chảy ra không còn khựng.** Trong lúc chữ đang về, NAOSO chỉ vẽ lại đoạn đang viết dở, các đoạn đã xong giữ nguyên. Đo với một câu trả lời 20.000 ký tự trên điện thoại yếu: thời gian vẽ từ 5,4 giây xuống 1 giây, hết hẳn các lần đứng hình.
- **Màn chính lúc rảnh nhẹ máy hơn.** Nền sao sau quả cầu vẽ thưa lại khi không ai nói và NAOSO không nghĩ, nhìn vẫn như cũ. Điện thoại đỡ nóng và đỡ hao pin khi để mở.

## [1.27.0] - 2026-11-11
### Thêm mới
- **Claude Agent SDK tự cập nhật.** Cùng công tắc "Tự cập nhật Claude Code mỗi ngày" ở trang Models nay giữ luôn gói Claude Agent SDK ở bản mới nhất trong dòng của nó. NAOSO chỉ lấy bản đã ra ít nhất ba ngày, chạy thử trước khi giữ, lỗi thì tự lùi về bản cũ. Bản mới dùng từ lần khởi động lại kế tiếp. Bản Docker vẫn nhận theo ảnh NAOSO mới.
### Sửa lỗi
- **Kết nối Google Ads không còn đòi developer token.** Ô này giờ là tuỳ chọn và hướng dẫn đi theo đường Google Cloud: bật Google Ads API, bấm xin mức Explorer ngay trong project, rồi tạo OAuth client. Người mới không còn kẹt ở bước xin một token mà Google không còn yêu cầu.
- **Ảnh trong chat không còn tự thành ô trống sau 30 ngày.** Trước đây phiên đăng nhập hết hạn đúng 30 ngày sau lần đăng nhập dù ngày nào cũng dùng, chat vẫn chạy nhưng ảnh và danh sách tải không được mà không báo gì. Giờ còn dùng là phiên tự gia hạn.
- **Phiên hết hạn giữa chừng thì hiện ngay màn đăng nhập** thay vì để trang hỏng lặng lẽ.
### Cải thiện
- **Chat nhẹ đĩa hơn, và một kết nối hỏng không còn kéo chậm mọi lượt.** Mỗi lượt chat bớt hàng chục lần ép ghi đĩa (đỡ rõ trên VPS). Nguồn dữ liệu đứng hình hai lần liền thì NAOSO trả lời ngay bằng danh sách công cụ đang có và dò lại ở nền.
### Bảo mật
- **Tool sửa nhãn của Google Ads không còn chạy được ở mức Chỉ đọc.** Bản MCP mới của Google có thêm tool tạo, sửa, xoá nhãn và tải video lên YouTube; hai tool nhãn từng bị xếp nhầm vào nhóm đọc. Giờ chúng chỉ chạy ở mức Toàn quyền, tạo asset ở mức Ghi nháp, và thẻ kết nối nói rõ mỗi mức sửa được gì.
- **Siết khung chat, trung tâm công cụ và việc chạy nền.** Chữ trong tin nhắn không còn chen được mã vào trang điều khiển. Trung tâm công cụ chỉ trả lời chính máy đang chạy NAOSO. Việc chạy ở mức Ghi nháp chỉ ghi được file thường trong bộ não.
- **Chatbot trả lời khách dưới mức Toàn quyền không còn giao được việc cho AI chạy sau.** Nó vẫn tạo được lời nhắc chỉ nhắc bằng chữ. Cần bot tự giao việc thì nâng bot lên Toàn quyền.
- **Bộ não nhập từ tệp về luôn ở trạng thái nghỉ.** Vòng lặp, plugin và nhắc việc đều tắt dù tệp viết kiểu nào; cấu hình chạy lệnh của các engine không được nhập theo. Thư viện đọc PDF lên bản đã vá.

## [1.25.6] - 2026-11-10
### Sửa lỗi
- **Ô Chi phí AI ở trang Văn phòng chỉ còn tính tiền thật.** Trước đây ô này cộng cả giá quy đổi của các lượt chạy bằng gói tháng (Claude Code, Grok), nên dùng gói Pro hay Max vẫn hiện vài chục đô dù không bị trừ thêm đồng nào. Giờ ô chỉ cộng tiền trả theo khoá API, lượt chạy bằng gói tháng vẫn được đếm nhưng tính 0 đô.

## [1.25.5] - 2026-11-10
### Sửa lỗi
- **Logo không còn vỡ khi mạng máy chủ chập chờn.** Trình duyệt trước chỉ giữ logo 1 phút, nên tải lại trang đúng lúc mạng rớt là màn khởi động và thanh bên hiện ảnh hỏng. Giờ logo được giữ lâu, đổi logo thì tự lấy ảnh mới.

## [1.25.4] - 2026-11-10
### Sửa lỗi
- **Mở hay tải lại trang nhanh trở lại, chừng 1 đến 2 giây.** Màn "Đang khởi động NAOSO..." từng đứng đủ 12 giây mỗi lần vì chờ dòng "Đang tải thêm..." ở cuối danh sách hội thoại, dòng này không bao giờ mất. Giờ màn khởi động bỏ qua dòng đó.

## [1.25.3] - 2026-11-10
### Sửa lỗi
- **Không còn chỗ nào hiện mã kiểu `page.chat.label` hay `app.pin_meta` thay cho chữ.** Chú thích khi rê chuột vào menu trái, nút trong cây file, dòng dưới file đang ghim ở ô chat từng kẹt ở mã vì được vẽ trước khi bộ chữ tải xong. Giờ bộ chữ tải xong là các chỗ đó tự đổi thành chữ.

## [1.25.2] - 2026-11-10
### Cải thiện
- **Số node và liên kết chuyển vào góc trên bên trái bản đồ bộ não**, rời thanh đầu trang cho gọn. Nút con mắt ẩn nó cùng nhãn thư mục.
- **Ô chọn bộ não ghi số node và liên kết trên một dòng**, không còn bị gãy làm hai.

## [1.25.1] - 2026-11-10
### Cải thiện
- Dọn dữ liệu mẫu trong bộ kiểm thử và từ điển phát âm.

## [1.25.0] - 2026-11-09
### Thêm mới
- **Mỗi hội thoại trong cột lịch sử có một nút ⋯** thay cho bốn icon rời (ghim, chuyển project, đổi tên, xoá). Menu có: Ghim lên đầu, Chuyển vào project, Đổi tên (sửa ngay tại dòng), Chia sẻ link, Xuất ra file .md, Đánh dấu chưa đọc, Lưu trữ và Xoá. Bấm chuột phải, hoặc nhấn giữ trên điện thoại, cũng mở menu này.
- **Lưu trữ hội thoại:** hội thoại lưu trữ rời khỏi danh sách nhưng giữ nguyên nội dung, NAOSO vẫn nhớ và ô tìm kiếm vẫn tìm thấy. Mục "Đã lưu trữ" ở đáy cột mở danh sách này. Nhắn tiếp vào hội thoại đã lưu trữ thì nó tự trở lại danh sách.
- **Chọn bộ não nào làm mặc định.** Trong bảng chọn bộ não, bấm ngôi sao ở một bộ não để đặt nó làm mặc định. Đổi xong thì bộ não mặc định cũ thành bộ não thường và xoá được (vẫn vào thùng rác 30 ngày).
- **Ô xoá bộ não nói rõ trước** bao nhiêu vòng lặp, nhắc việc sẽ dừng theo, và bot nào đang trả lời từ bộ não đó.
- **Bấm Kết nối GitHub, NAOSO kiểm tra máy có git chưa, thiếu thì tự cài** rồi mới mở bước đăng nhập. Cài không được thì hiện đúng lệnh để cài tay, nút Thử lại và nút Bỏ qua.
### Sửa lỗi
- **Giờ trong thông báo khớp múi giờ trong Cài đặt.** Trên VPS, cảnh báo bảo mật, thông báo hệ thống, giờ đồng bộ sao lưu và giờ sự kiện webhook từng in giờ máy chủ (UTC), lệch 7 tiếng.
- **Quy trình chạy bằng agent Claude dùng được mọi kết nối của NAOSO**, không còn báo "thiếu công cụ" khi cần Gmail, Sheet, Zalo hay MCP khác.
- **Trang Chatbot, mục Hội thoại chỉ hiện hội thoại của bộ não đang mở**, kể cả số đếm.
- **Git vừa cài xong được nhận ngay**, không phải khởi động lại NAOSO.
- **Nút cài app ở chân menu trái không còn tràn ra ngoài** trên máy tính bảng và laptop cảm ứng.
### Cải thiện
- **Đổi mật khẩu có thêm ô "Nhập lại mật khẩu mới"**, hai lần gõ phải khớp mới lưu.
- **Màn mạng nơ-ron và danh sách công cụ MCP không còn làm app khựng vài phút một lần.**
- **Xoá hội thoại hỏi lại ngay trong menu**, kèm gợi ý Lưu trữ nếu chỉ muốn cho gọn.
- **Bỏ nút "Xem thêm":** cuộn tới cuối danh sách là tự tải thêm.
- **Dòng hội thoại gọn hơn:** tin ghim có dấu ghim nhỏ trước tiêu đề.

## [1.24.0] - 2026-11-09
### Cải thiện
- **Trang Tài khoản gọn hơn.** Bỏ thanh tiêu đề trang, hai tab Tài khoản và Bảo mật nằm ngay trên cùng.
- **Token API cho CLI chuyển sang trang Tích hợp** (nhóm Việc, trước là Webhook), tab Token API. Cả hai đều là cửa để chương trình khác gọi vào NAOSO nên giờ nằm chung một chỗ. Token đã tạo vẫn dùng như cũ.

## [1.23.0] - 2026-11-09
### Thêm mới
- **Trình sửa file tự lưu như Google Docs.** Ngừng gõ khoảng một giây là file được lưu, nút Lưu báo "Đang lưu…" rồi "Đã lưu". Đóng file, chuyển file, tải lại hay lỡ vuốt lùi trang cũng không mất chữ đã gõ.
- **Mất mạng giữa chừng vẫn giữ chữ.** Phần chưa lưu được giữ trong trình duyệt và tự khôi phục ở lần mở file sau.
- **Nút mic đọc chữ trong trình sửa file .md và .txt.** Bấm, nói, chữ hiện đúng chỗ con trỏ và được viết lại cho đúng ngữ cảnh, giống mic ở khung chat.
- **Xuất và tải lên cả bộ não bằng một file .zip:** mỗi dòng trong hộp chọn bộ não có nút Xuất. File mang theo ghi chú, ảnh, agent, skill, workflow và bộ nhớ, không mang theo token, khoá, chat thô hay lịch sử git. Nút "Tải lên bộ não (.zip)" luôn tạo một bộ não mới, không đè bộ não đang có. Plugin, vòng lặp và nhắc việc đi kèm file đều được tắt sẵn, bật lại ở trang tương ứng nếu cần. Không có trần dung lượng cố định: máy chủ còn đủ chỗ trống là nhận, tới một triệu file. Nén và giải nén chạy nền có hiện tiến độ, file tải lên được gửi từng phần 32MB, nên bộ não lớn vẫn đi qua được Cloudflare Tunnel.
- **Đổi tên và xoá ngay trên từng dòng của hộp chọn bộ não**, cuối hộp có ba nút Tạo bộ não, Tải lên bộ não và Mở thư mục ngoài. Bốn nút rời cạnh hộp chọn trên thanh trên cùng đã gộp vào hộp này.
### Sửa lỗi
- **Khối chữ (như khối TEXT của email nháp) tự xuống dòng** thay vì kéo dài sang phải. Lúc đang sửa, vuốt ngang bàn di chuột không còn làm trình duyệt lùi trang.
### Cải thiện
- **Màn hình khởi động:** mở NAOSO là thấy logo cùng dòng "Đang khởi động NAOSO…" cho tới khi trang đầu tiên đã có đủ dữ liệu. NAOSO vừa cập nhật hay khởi động lại thì màn này báo thêm lần mở đầu có thể lâu hơn một chút.
- **Mọi màn đang chờ tải dùng chung một hiệu ứng** như trang Cộng sự: vòng xoay nhỏ kèm chữ "Đang tải", trang lớn thì vòng xoay ở giữa. Trang đang nạp không còn hiện nhầm câu "đang phát triển".
- **Số node và liên kết trên thanh trên cùng chỉ hiện ở màn mạng nơ-ron**, các trang khác gọn hơn.
- **Hộp chọn bộ não ghi số node và số liên kết của từng bộ não**, đúng như đồ thị đếm. Số chỉ được đếm khi mở hộp, nên không làm chậm lúc tải trang.
- **Trang Cộng sự và Team hiện dòng "Đang tải…"** ở chỗ danh sách và cuộc trò chuyện chưa về, thay vì để trống như bị treo.
- **Mở một team là thấy ngay tab Thông tin** ở khung bên phải trên màn rộng. Đóng khung đó thì lần sau NAOSO nhớ và để đóng.
- **Nút tìm kiếm, cài đặt và nút đóng của Team gọn đẹp hơn:** nút vuông, không viền, cùng kiểu với các tab bên cạnh.
- **Danh sách team tải nhanh hơn khoảng 2,5 lần**, và tốc độ mở team không đổi dù team có hàng chục nghìn tin nhắn.

## [1.22.0] - 2026-11-09
### Cải thiện
- **Mở app nhanh hơn rõ rệt.** Khoảng 110 file giao diện lúc khởi động giờ đi chung một gói. Trên đường mạng có độ trễ 150ms, danh sách Cộng sự hiện sau khoảng 2 giây thay vì gần 5 giây.
- **Khởi động lại hay cập nhật xong không còn bị khựng ở lần mở đầu.** Bản nén gọn được lưu lại trên đĩa, chỉ file nào vừa đổi mới phải nén lại.
- **Trang Cộng sự không còn đứng chờ cả loạt.** Các lệnh đọc danh sách, trạng thái Cộng hưởng và việc nền chạy ở luồng phụ, không chặn các lệnh khác.
### Sửa lỗi
- **ChatGPT (Codex) không còn mất công cụ khi chat nghỉ vài phút rồi nhắn tiếp.** Lịch, Zalo, Drive dùng được ngay ở lượt sau.
- **Trên Windows, việc nền Codex mức "Được ghi" ghi được file trở lại.**
- **Ký ức không còn bị hỏng hay mất thông tin sau lượt chat.** Ký ức có dấu hai chấm trong mô tả giữ nguyên loại, mô tả và thẻ. Ký ức đã hỏng từ trước tự lành khi sửa trong app.
- **Ollama Local chạy được việc nhóm và việc nền.** Hết báo "engine chưa sẵn sàng" khi Ollama ở máy nhà không đặt khoá.
- **Chạy sau Caddy (VPS Hostinger) thì nút Đăng nhập Facebook không còn bị khoá.**
- **Thẻ CapCut đăng nhập được.**
- **GitHub trong chat dùng đúng Lệnh kiểm tra đã lưu** và hiểu repo đặt app trong thư mục con.
- **Mở hội thoại ở trang Cộng sự hết báo nhầm "mở quá lâu".** Lúc trang đang tự kết nối lại thì không báo lỗi nữa. Mở NAOSO Core bị treo thì báo lỗi kèm nút Thử lại, và bấm Thử lại là tải lại thật.
- **Việc nền chạy bằng ChatGPT (Codex) bị chặn ghi file giờ báo đúng là lỗi môi trường**, kèm cách sửa, thay vì nằm ở "chờ bạn trả lời".
- **Ký ức do việc nền ghi không còn bị gắn nhầm nguồn** là cuộc chat đang mở cùng lúc.

## [1.21.0] - 2026-11-09
### Thêm mới
- **Bot Zalo cá nhân hiện "đang soạn tin..." trong nhóm.** Chỉ bật sau khi bot đã quyết định trả lời (được gọi tên, hoặc bộ phán xử chọn lên tiếng) và giữ tới lúc gửi xong, nên nhóm không còn im 20-30 giây rồi mới thấy bot nói. Tin bot đọc rồi im thì không hiện gì.
- **Ô bật tắt "Hiện đang soạn tin... trong nhóm khi bot sắp trả lời"** trong phần cài đặt từng bot ở trang Chatbot, mặc định bật.
### Sửa lỗi
- **Nút Nhập tin cũ của Zalo nhập được thật.** Trước đây cuộc chat nào đã có dù chỉ một tin trong Hộp thư đều bị bỏ qua, nên tài khoản đã bật Ghi hội thoại bấm nhập gần như không được gì. Giờ cuộc chat đã có tin nhận thêm các tin cũ hơn tin đầu tiên của nó, xếp lên trên đúng thứ tự thời gian.
- Tin cũ vừa nhập không nhảy xuống cuối khung chat đang mở, không làm bot hiểu nhầm là tin mới, và nhóm vẫn chỉ giữ các tin gần nhất như cũ.
- **"Đang soạn tin" ở chat riêng không còn tắt cả tiếng.** Trước đây chỉ một cuộc chat bị Zalo từ chối, hoặc MCP khởi động lại, là dấu này tắt ở mọi cuộc chat của nick suốt một giờ. Giờ chỉ tắt cho đúng lượt đó, và dấu được giữ tới khi tin đã gửi đi.
### Cải thiện
- **Mở màn mạng nơ-ron không còn làm cả app đứng.** Bộ theo dõi file của đồ thị được dựng trên luồng riêng, nên bộ não nhiều thư mục không còn khiến mọi thao tác khác chờ tới 2 giây.
- **Mọi kết nối ra ngoài dùng chung một bộ chứng chỉ bảo mật**, nạp một lần lúc khởi động. Trước đây mỗi lần gọi ra ngoài (Telegram, Zalo, model...) đều nạp lại cả bộ, có lần làm app đứng gần 2 giây.
- **Đọc lịch sử Zalo cá nhân chạy nền.** Phần dò lại tin bị sót trong file lịch sử không còn chặn các thao tác khác.
## [1.20.1] - 2026-11-09
### Cải thiện
- Dọn tài liệu bên thứ ba.

## [1.20.0] - 2026-11-09
### Thêm mới
- **Khung trò chuyện hiện kế hoạch của bộ não như một danh sách việc.** Khi Claude Code, ChatGPT (Codex) hay Grok Build tự lập kế hoạch cho một việc nhiều bước, thẻ "Kế hoạch 2/5" hiện ngay trên câu trả lời: việc xong có dấu tích và gạch ngang, việc đang làm in đậm, việc còn lại để trống. Dòng trạng thái dưới khung chat ghi đang ở bước nào. Thẻ được giữ lại khi tải lại trang, và không tốn thêm token.
- **Bảy bộ não chạy bằng API key cũng có thẻ Kế hoạch.** OpenRouter, OpenAI, Anthropic API, Gemini, Groq, DeepSeek và Ollama có công cụ `naota_plan`: gặp việc từ 3 bước trở lên, model lập danh sách và đánh dấu từng mục khi xong. Tốn thêm khoảng 200 token mỗi lượt; muốn tắt thì vào menu **+** ở ô nhập, mục **Kế hoạch việc dài (bộ não API)**. Chỉ khung chat của chủ có công cụ này, bot trả lời khách và việc nền thì không.
- **Tab Công việc ở trang Cộng sự hiện việc cộng sự đang làm trong chat**: thẻ "Đang làm trong chat" kèm số bước và kế hoạch, xong lượt là thẻ tự tắt.
- **Tab Công việc hiện các lần chạy Quy trình mà cộng sự có tham gia.** Đang chạy thì ghi bước nào và của ai, chờ duyệt thì nằm ở Cần bạn, hỏng thì đánh dấu hỏng, bấm Mở là tới đúng quy trình. Bộ lọc nguồn có thêm "Quy trình".
- **Mỗi hội thoại ở cột trái có nhãn thư mục nhỏ ghi tên project.** Đang lọc đúng một project thì nhãn tự ẩn cho đỡ lặp.
- **Nhãn bộ não ghi tên dễ hiểu:** "Claude", "Codex", "Grok", "OpenRouter"... thay cho mã nội bộ như "cli".
### Cải thiện
- **Câu trả lời trải rộng hết khung chat**, không chừa khoảng trống lớn bên phải. Ở trang Cộng sự trên iPad câu trả lời rộng từ khoảng 780px lên hơn 1.000px; màn rất rộng thì dừng ở khoảng 120 chữ mỗi dòng cho đỡ mỏi mắt. Trang Trò chuyện và trang Team đổi theo cùng kiểu.
### Sửa lỗi
- **Chấm trạng thái trên thẻ cộng sự khớp với tab Công việc.** Việc đã bấm Xong hay đã xoá không còn làm chấm xanh hay chấm đỏ sáng lên.
- **Lần chạy Quy trình bị cắt giữa chừng** (máy chủ tắt khi đang chạy) không còn nằm mãi ở Đang làm.
- **Cài lại trợ lý từ Kho nay hiện lại ở trang Cộng sự.** Trước đây đổi tên hay sửa trợ lý của gói, gỡ rồi cài lại thì bị bỏ qua. Nay bản của bạn giữ nguyên, bản của gói được cài thêm dưới tên mới và màn hình nói rõ tên đó.
- **Xoá trợ lý, quy trình, kỹ năng của gói trong app thì Kho thôi báo "Đã cài"**, thẻ hiện lại nút Cài. Gỡ gói thì dọn sạch cả kỹ năng đang tắt và bản Claude Code đọc.

## [1.19.0] - 2026-11-09
### Bảo mật
- **Cần làm sau khi cập nhật:** mở Agent của từng chatbot, ghim các file bảng giá, chính sách, hướng dẫn mà bot cần đọc, rồi bấm **Thử** để chắc bot vẫn trả lời đúng. Bot chưa ghim file nào chỉ trả lời theo vai trò của Agent.
- **Chatbot chỉ đọc tài liệu ghim ở mục Tài liệu của Agent nó dùng**, cộng thư mục `rieng-theo-nhom/` và Google Docs gắn từ Agent. Trước đây bot coi mọi ghi chú trong bộ não là tài liệu, nên có thể trích ghi chú riêng của chủ cho khách.
- **Tab Bảo mật mới trong trang Tài khoản.** Xem 2FA, thiết bị đang đăng nhập (IP, trình duyệt, lần hoạt động cuối) và lịch sử đăng nhập đúng, sai, mọi lần đổi tài khoản. Đăng xuất từng thiết bị hoặc mọi thiết bị khác mà không cần đổi mật khẩu.
- **Báo ngay khi tài khoản có biến.** Đổi tên, đổi mật khẩu, bật tắt 2FA, đăng nhập từ mạng lạ: chuông và Telegram của chủ báo liền.
- **File cài đặt bị sửa từ ngoài NAOSO** thì mọi thiết bị bị đăng xuất và có cảnh báo đỏ. Lần đầu chạy bản này chỉ ghi nhận tài khoản hiện tại, không đăng xuất ai.
- **Trợ lý AI không còn đụng được file bí mật** (cài đặt, khoá mã hoá, phiên đăng nhập), ở mọi mức quyền.
- **Gỡ 2FA khi bị khoá:** thêm biến `NAOTA_RESET_2FA=1` rồi Redeploy. Mỗi giá trị chỉ dùng được một lần.
- **Hostinger: cổng 7777 tự đóng ra ngoài khi đã có tên miền HTTPS**, chỉ còn đường vào có mã hoá.
- **Lỡ lộ link quản trị thì Google không đưa lên kết quả tìm kiếm.** Mọi trang của NAOSO giờ mang lệnh `noindex`, kể cả màn hình đăng nhập và link chia sẻ.
- **Bot AI không đọc được NAOSO.** GPTBot, ClaudeBot, PerplexityBot, công cụ SEO và máy quét như Shodan, Censys nhận lỗi 403. NAOSO cũng có `/robots.txt` cấm chúng.
- Trình duyệt thật, khung xem trước link khi dán vào Zalo hay Telegram, webhook Meta, Threads, Zalo OA, link chia sẻ `/s/` và NAOSO Gate vẫn chạy như cũ. Cần tắt lớp chặn thì đặt `NAOTA_BLOCK_BOTS=0`.
- **Các file bảo mật tài khoản không còn lọt vào git hay image Docker** khi chạy `git add -A` hay `docker build` trên máy.
### Sửa lỗi
- **Chatbot tra tài liệu, lượt học tự động và nhắc việc không còn làm cả app đứng vài giây.** Các việc này giờ chạy ở luồng phụ và không còn quét cả bộ não.
- **Trang Cộng sự không còn chờ khoá dữ liệu Cộng hưởng**, và danh mục kết nối không còn kiểm tra lại ổ đĩa ở mọi lần gọi.

## [1.18.0] - 2026-11-09
### Sửa lỗi
- **Tin việc hỏng cần bạn xử lý nay là tin khẩn.** Trước đây nó ở mức "đáng chú ý", mà bộ lọc thông báo mặc định chỉ cho tin khẩn đi Telegram, nên trên máy mới việc hỏng không bao giờ tới điện thoại. Muốn bớt thì vẫn tắt được nhóm Sự cố trong Thông báo.
- **Việc hỏng nay luôn báo về Telegram của chủ.** Việc giao từ khung chat trên web mà hỏng cần bạn xử lý, trước chỉ báo vào đúng khung chat đó; nay gửi thêm một tin vào Telegram của bạn để bạn biết khi không mở máy.
- **Việc nhóm (Team) bị chặn, hỏng hay chờ bạn duyệt** trước chỉ nằm trong chuông; nay cũng gửi về Telegram của bạn.
### Cải thiện
- **Văn phòng 3D hết chữ đè nhau.** Tên mỗi bàn nằm gọn trên đúng bàn đó, không rộng quá bàn, tên dài thì xuống hai dòng. Hai nhãn chạm nhau trên màn hình thì giữ nhãn quan trọng hơn (tên phòng, việc đang chạy, việc hỏng), nhãn kia tạm ẩn và hiện lại khi phóng to.
- Mục **Cần bạn xử lý** trên trang Văn phòng ghi rõ tin việc hỏng có đang tới Telegram không. Chưa nối Telegram thì nói thẳng là tin chỉ nằm trong chuông, kèm nút mở Cài đặt.

## [1.17.0] - 2026-11-09
### Thêm mới
- **Phòng họp trong Văn phòng 3D**: khi trưởng nhóm Team đang chia việc hay tổng hợp, cả nhóm đứng dậy đi vào phòng họp ngồi quanh bàn, xong thì tự về bàn mình.
- **Bong bóng trao đổi** trên đầu trợ lý đang nói trong Team: đang chia việc, đang trả lời nhóm, đang làm việc nhóm, đang giúp.
- **Dòng tin chạy** dưới cảnh 3D: ai vừa giao gì cho ai, việc nào vừa chạy đạt hay hỏng, mới nhất trước.
- **Chi phí AI trong ngày** thêm vào hàng số đầu trang, kèm số lượt gọi AI. Tính cho cả máy chủ; engine chạy bằng gói thuê bao tính 0.
- **Biển mỗi phòng ban** ghi thêm số trợ lý, số lượt chạy và số lượt hỏng trong ngày. Mỗi phòng có **tường kính** ba mặt, mặt trước để mở cho dễ nhìn.

## [1.16.0] - 2026-11-09
### Thêm mới
- **Văn phòng: thấy trợ lý giao việc cho nhau.** Mục mới **Giao việc trong ngày** ghi ai giao việc gì cho ai, lúc mấy giờ, đang làm, xong hay hỏng. Lấy từ trưởng nhóm Team giao cho thành viên, thành viên nhờ nhau, thẻ trên Bảng việc giao cho trợ lý, và các bước nối nhau của Quy trình.
- **Trong 3D**, mỗi lần giao việc là một tờ giấy bay theo vệt đứt nét từ bàn người giao sang bàn người nhận, kèm tên việc; người nhận gõ phím ngay. Việc anh tự giao đi ra từ nhân vật **Bạn** ở mép trước văn phòng. **Phát lại ngày này** cũng phát cả các lần giao việc theo đúng giờ.
- Trợ lý đang làm một bước của Team hay một thẻ việc thì bàn sáng đèn và hiện trong dải **Đang chạy ngay lúc này**. Có việc mới được giao thì trang tải lại ngay.

## [1.15.0] - 2026-11-09
### Thêm mới
- **Văn phòng 3D**: bấm **Xem 3D** trên trang Văn phòng. Mỗi phòng ban một khu, mỗi trợ lý và mỗi việc tự chạy một bàn, đèn trên bàn đúng trạng thái thật.
- **Chạm vào bàn** để xem việc đó: số lượt đạt, lần chạy cuối, lý do dừng và việc nên làm.
- **Đang chạy ngay lúc này**: dải trên cùng trang Văn phòng cho biết việc nào đang chạy ở giây này (vòng lặp, lịch hẹn, việc trên bảng, lệnh chạy nền), chạy từ mấy giờ, đã bao lâu. Hỏi lại hệ thống mỗi 5 giây, đồng hồ đếm từng giây.
- Trong 3D, bàn đang chạy bật **đèn xanh dương**, có nhãn **Đang chạy** và nhân vật gõ phím liên tục; chạy xong là đèn về đúng kết quả và chữ Đạt hoặc Lỗi hiện ngay.
- **Phát lại một ngày**: chọn ngày rồi bấm **Phát lại ngày này**, từng lượt chạy hiện lần lượt theo giờ, chữ Đạt hoặc Lỗi bay lên trên bàn.
- Nhân vật chỉ cử động khi nhật ký có lượt chạy mới. Phần 3D chỉ tải khi bấm nút, máy không vẽ được 3D thì vẫn xem dạng thẻ như cũ.

## [1.14.0] - 2026-11-09
### Thêm mới
- **Trang Văn phòng** (thanh bên, ngay dưới Việc cần làm): mỗi phòng ban một thẻ, đèn xanh là chạy đúng, đỏ nhấp nháy là hỏng hoặc tự tạm dừng, xám là chưa có ai.
- **Mục Cần bạn xử lý**: việc nào tự dừng, lỗi, trễ lịch, chưa đạt chỉ tiêu hay đang chờ duyệt, kèm lý do và việc nên làm.
- **Số liệu thật từ nhật ký**: lượt chạy, lượt hỏng theo giờ của bạn, cập nhật 30 giây một lần; chọn ngày cũ để xem lại.
- **Chỉ tiêu mỗi ngày** đặt trong `Naota/office.json`. Trang chỉ đọc, che token và đường dẫn máy chủ.

## [1.13.1] - 2026-11-08
### Sửa lỗi
- **Tin Zalo đến lúc mạng chập chờn vài giây** nay vào Hộp thư, không chỉ nằm trong lịch sử chat.
- **Một tin Zalo xử lý lỗi** không còn kéo mất các tin đến cùng lượt với nó.
- **Lỗi kết nối Zalo được ghi vào nhật ký** thay vì bị bỏ qua, nên tin bị mất vẫn để lại dấu vết.

## [1.13.0] - 2026-11-08
### Thêm mới
- **Gói ChatGPT nghe được giọng anh**, không tốn thêm tiền ngoài gói. Tai nghe tự theo mô hình đang dùng, không cần cài.
- **Zalo OA kết nối bằng đăng nhập OAuth v4** của Zalo, không phải dán refresh token.
- **Chấp nhận hoặc trả lại một việc** không qua bước tự kiểm, ngay trong chat.
### Cải thiện
- **Review chéo GitHub do anh bật**, mặc định tắt, chạy bằng mô hình của chính chat đó hoặc mô hình chọn trên từng thẻ.
- **Việc không qua bước tự kiểm** được trả về cho người làm sửa, không hỏi anh một câu hỏi rỗng.
- **Đọc chính tả vẫn chạy** khi chuyển tab hoặc chuyển app.
### Sửa lỗi
- **Sau khi cập nhật, trang vẫn ở bộ não của anh**, Nhóm không còn biến mất.
- **Ô chat trang Cộng sự** không còn bị khoá sau khi cập nhật.

## [1.12.0] - 2026-11-08
### Thêm mới
- **Chat của kênh quản trị** hiện trong lịch sử của NAOSO Core và của agent được nối, kể cả bot Zalo của anh.
- **Thẻ agent hiện tag** ngay dòng dưới tên, cạnh avatar.
### Cải thiện
- **Mở chat và mở trang tức thì** từ bản trình duyệt đã thấy trước đó, rồi cập nhật lại khi máy chủ trả lời.
- **Mở app, đổi trang, đổi chat** chỉ cần một lượt hỏi máy chủ cho mọi thứ cần đọc.
- **Lượt chat, việc Kanban và trang đọc nặng** không còn làm chậm các cú bấm khác.
- **Đọc to** chọn giọng tiếng Anh hay tiếng Việt theo ngôn ngữ của câu trả lời.
### Sửa lỗi
- **App trên iPhone (iOS 26, 27)** không còn dải mờ ở đầu màn hình. Icon đã thêm từ trước phải gỡ ra thêm lại mới hết.
- **Chatbot của khách im lặng** khi gói Claude chạm trần chi tiêu tháng, không gửi câu lỗi tiếng Anh cho khách.

## [1.11.0] - 2026-11-08
### Thêm mới
- **Đặt tên từng tài khoản** ngay lần đăng nhập đầu và đổi tên được sau đó, để hai tài khoản không bao giờ trông giống nhau.
- **Tải ảnh riêng làm avatar** và dùng ảnh đó làm icon trên tab trình duyệt, mở nhiều NAOSO cạnh nhau vẫn phân biệt được.
- **Gửi chat qua API không cần chờ** (`POST /chat/jobs`): gửi việc rồi quay lại lấy kết quả sau.
### Cải thiện
- **Danh sách nhà cung cấp trên trang Models** mở ngay tại chỗ, không bật bảng riêng.
- **Vai trò của trợ lý** nằm trong nút (i) cạnh tên, không còn dòng chữ xám bị cắt giữa chừng.
- **Trang Nhóm** gập phần giải thích và mô tả nhóm vào nút (i).
- **Cuộc gọi với cộng sự** giữ đủ hướng dẫn dài và luật đã ghim.
- **Bỏ trần thời gian** của Grok, Claude Code, ChatGPT, việc nền và Nhóm: việc dài chạy tới cùng, vẫn có nút Dừng.
- **Trang và chuyển chat không còn khựng** khi việc nền đang ghi dữ liệu.
### Sửa lỗi
- **Tin Zalo riêng bị sót** được lấy bù từ lịch sử, chỉ khi lịch sử thật sự có tin mới.
- **Tin thoại Zalo** lại nghe được qua Groq và OpenAI.
- **Antigravity** không còn dừng ở phút thứ 15.
- **Chat chuyển sang tài khoản Claude thứ hai** không còn chết với lỗi "ProcessError exit code 1".
- **PR đã gộp** không còn để biểu tượng "đang chờ kiểm" trong chat.

## [1.10.0] - 2026-11-08
### Thêm mới
- **Gợi ý tin nhắn kế tiếp** hiện mờ trong ô chat trống, bấm Tab là điền vào.
- **Chấm đỏ chưa đọc** trên mọi danh sách lịch sử chat, tắt khi anh mở chat đó.
- **Chọn giọng ChatGPT Live riêng** cho từng cộng sự.
- **Tắt việc hẹn giờ trên một máy**, để hai máy chạy cùng bộ não không làm trùng việc.
### Cải thiện
- **Cuộc gọi với cộng sự** tự giới thiệu đúng tên cộng sự đó, không xưng là trợ lý chính.
- **Agent trong quy trình** chưa chọn mô hình riêng thì chạy bằng mô hình chính, không tự rơi về Claude.
- **Trang Chatbot** mở nhanh hơn khi hòm thư có nhiều hội thoại.
### Sửa lỗi
- **Chat không còn kẹt "Mất kết nối tới máy chủ"** chỉ vì một tin lỗi hoặc phiên đăng nhập đã hết hạn.

## [1.9.0] - 2026-11-07
### Thêm mới
- **Trang Link chia sẻ làm lại:** đổi được địa chỉ sau `/s/`, đếm lượt xem từng link, tìm, lọc, sắp xếp và phân trang.
- **Mã QR** cho mọi link chia sẻ.
- **Cloudflare là kết nối dựng sẵn**, nằm cạnh GitHub, vào bằng token hoặc đăng nhập web.
- **Mỗi ngày một việc ưu tiên** gắn sao.
- **Âm thanh khi tick việc**, có nút bật tắt cạnh nút sáng tối.
- **Thói quen lỡ hẹn** có thêm nút Bỏ qua và Xoá.
- **Mọi thứ trong Của tôi đều lên thông báo**, không chỉ một phần như trước.
### Cải thiện
- **Đọc chính tả viết lại câu:** chữ hiện ngay trong ô chat, nói xong mô hình viết lại đúng ngữ cảnh rồi mới gửi. Lỗi thì giữ nguyên câu đã nghe.
- **Mic nghe đúng tên AI** như Groq, Claude, Gemini, không còn đẩy từ của anh ra xa.
- **Đẩy mã GitHub lỗi tự thử lại**, và chạy tiếp ngay khi GitHub được nối lại.
- **Gộp mã GitHub vẫn chạy** khi đóng bảng hoặc đóng tab.
- **Danh sách repo GitHub** theo kiểu trang Việc cần làm.
- **Ô mô hình trong chat** hiện đúng mô hình đang trả lời khi phải chuyển sang thẻ dự phòng.
### Sửa lỗi
- **Không mất tin nhắn** khi vừa gửi đã chuyển app trên điện thoại: tin được giữ tới khi máy chủ nhận.
- **ChatGPT Live hết lượt** tự chuyển sang tài khoản hoặc đường gọi khác, không kẹt trên gói đã hết.
- **Android** không còn mất chữ hay lặp chữ khi đọc chính tả.
- **Đẩy GitHub từ chat** không còn kẹt vì việc kiểm của hệ điều hành khác.
- **Biểu tượng GitHub trong chat** không còn đứng màu cam sau khi đã gộp xong.
- **Review chéo GitHub** không còn chọn gói không chạy được việc đó.
- **iPhone:** menu không còn đè ô chọn ngôn ngữ, app thêm vào màn hình chính bấm lại đúng chỗ.
- **Nút + trang Việc cần làm** trên điện thoại không còn che dòng cuối.
- **Không còn bong bóng trả lời rỗng** khi quay lại một chat đang chạy.

## [1.8.1] - 2026-11-07
### Sửa lỗi
- **Nick Zalo rớt đăng nhập thì chuông báo ngay:** trước đây bot im mà chủ không hay biết, vì lỗi chỉ nằm trong nhật ký máy chủ. Nay chuông và Telegram báo rõ nick nào cần đăng nhập lại, và thẻ bot nói đúng lý do.

## [1.8.0] - 2026-11-05
### Bảo mật
- **Đóng nhiều đường rò từ đợt rà soát:** chatbot và việc nền dưới mức Toàn quyền không còn ghi được vào chỗ chứa mã chạy, việc hẹn giờ không vượt mức quyền của người tạo, file HTML mở từ bộ não chạy trong hộp cách ly, trang lạ trên máy không gửi lệnh vào NAOSO được.
### Thêm mới
- **Trang Models mới:** nút Ngắt kết nối trên mọi thẻ, OpenAI Compatible và Claude Compatible thêm được nhiều key và tự chuyển key khi hết lượt, Antigravity trên VPS thêm được tài khoản (phần này chưa thử với `agy` thật).
- **NAOSO Core sửa như một trợ lý**, đổi được tên riêng theo từng bộ não. **Một bot phục vụ tới 100 Trang Facebook.** Avatar có menu tự sắp xếp, gọi thoại từ chat trợ lý thì nói đúng vai trợ lý đó.
### Cải thiện
- **Việc nền bằng API key chạy tới cùng**, tới 500 vòng công cụ, mức Toàn quyền có terminal thật. **Chat sửa được mọi việc và lịch hẹn** trong Việc cần làm.
- **Nhanh và gọn hơn:** chuyển chat, Việc cần làm, Nhóm và Trợ lý tức thì, mic chép lời có ở hộp trả lời khách, Enter là gửi, trên Android không còn lặp từ.

## [1.7.0] - 2026-11-05
### Thêm mới
- **Việc của tôi có Nhịp hôm nay**: chuỗi Ngày sạch, gắn sao tối đa 3 việc ưu tiên, Bỏ qua lần này cho việc lặp, icon Dời và Xoá ngay trên dòng (xoá nhầm thì bấm Hoàn tác), và lời khen khi xong việc.
- **Lượt trả lời dài xong thì báo điện thoại**: từ 3 phút trở lên chuông sẽ rung, máy đang mở thì thôi. Lệnh chạy ngầm xong tự báo về đúng khung chat rồi làm tiếp phần đã hẹn.
### Cải thiện
- **Việc hẹn giờ tạo trong chat Cộng sự** báo về đúng chat đó và chạy đúng vai trợ lý đó, sự cố cũng báo về nơi giao việc. Việc đã tạo trước đây vẫn chạy như cũ. Lịch chạy bằng Codex giờ giao được việc cho Nhóm.
- **Hộp thư mở hội thoại tức thì**, chỉ tải phần tin mới. **Tên gói Claude hiển thị đúng** theo nhà cung cấp (ví dụ Ultra).

## [1.6.1] - 2026-11-04
### Thêm mới
- **Nút Sửa Agent ngay trong form Chatbot**: sửa Agent của bot tại chỗ, phần đang nhập trong form vẫn còn nguyên.
### Sửa lỗi
- **Luật dạy Trợ lý trong chat giờ tới được bot**: bot ở mọi mức quyền đều làm theo, không cần chép lại vào file Agent.
- **Bot đọc được danh thiếp Zalo**: khách gửi danh thiếp thì bot và Hộp thư thấy tên và số điện thoại.
- **Bot mức Chỉ đọc, Đọc tài liệu, Được ghi biết giờ hiện tại**: khách hỏi hôm nay hay giờ làm việc, bot không còn phải đoán.

## [1.6.0] - 2026-11-04
### Thêm mới
- **Threads vào thẻ Kết nối Meta**: bình luận dưới bài Threads về Hộp thư, bot trả lời công khai được. Mỗi tài khoản chọn tắt, chỉ hiện Hộp thư, hoặc bot trả lời. Threads chỉ cho ẩn bình luận chứ không cho xoá, NAOSO nói rõ và hỏi lại trước khi làm.
- **Nhóm làm được nhiều hơn**: gắn repo GitHub (sửa trên nhánh riêng, mở PR, CI đỏ tự giao sửa tối đa 3 vòng), gọi `/skill` trong chat Nhóm, và thành viên tự mở việc khi được giao từ khung chat, mặc định tối đa 5 việc mỗi ngày.
- **Việc của tôi có Tags và việc con**: Dự án cũ tự thành tag, không mất gì. Ghi chú gắn được link, `[[note]]` và file.
- **Kênh API nội bộ (thử nghiệm)**: một máy chủ của bạn hỏi Chatbot qua HTTP. Khoá hiện một lần, bot chỉ đọc, mặc định chỉ chính máy chạy NAOSO gọi được.

### Cải thiện
- **Kéo thả sắp xếp** Project, chat đã ghim và tag, mọi máy thấy cùng thứ tự. Thẻ NAOSO Core nói rõ đang chạy model nào và chọn được ngay trên thẻ. Điện thoại có nút **Cài lên điện thoại** trong menu.
- **Claude Code chờ việc chạy nền xong** rồi trả lời tiếp, tối đa 30 phút. Câu trả lời cho tin nhắn thêm giữa chừng hiện ngay dưới tin đó. Antigravity hết báo nhầm là không đọc được file ngữ cảnh.

## [1.5.0] - 2026-11-04
### Thêm mới
- **Nhắn riêng cho người bình luận** ngay trong hội thoại bình luận: chọn Trả lời công khai hoặc Nhắn riêng phía trên ô soạn. Meta cho một lần mỗi bình luận, trong vòng 7 ngày.
- **Instagram vào chung Hộp thư**: tick "Nối cả Instagram của Trang" khi kết nối, tin nhắn và bình luận Instagram về cùng chỗ, cùng bot với Trang.
- **Menu "..." của mỗi hội thoại** có thêm Xem trang cá nhân, Chặn, Xoá hội thoại. NAOSO luôn hỏi lại trước khi Xoá, vì xoá bình luận hay hội thoại Zalo cá nhân là xoá thật trên đó.

### Cải thiện
- Thẻ Facebook Messenger đổi thành **Kết nối Meta**, có icon từng ứng dụng, thêm nút **Gỡ kết nối** từng Fanpage. Hội thoại cũ vẫn giữ. Bình luận và Instagram có icon riêng để dễ phân biệt trong Hộp thư.

## [1.4.0] - 2026-11-03
### Thêm mới
- **Chọn múi giờ** ở **Cài đặt** (khối Ngôn ngữ và múi giờ) và ở bước cuối bộ cài lần đầu. "Hôm nay, hôm qua", nhắc hẹn và số liệu báo cáo tính theo múi giờ đó, kể cả khi máy chủ chạy giờ UTC. Mặc định là giờ Việt Nam.

### Sửa lỗi
- **Hết đơ máy lúc NAOSO đang trả lời**, và hết cảnh "Đang kết nối lại" lặp đi lặp lại trên máy hay mạng chậm.
- **Máy chủ nhỏ (VPS 1-2 nhân) không còn đứng hình** vì vài việc chậm chạy chặn cả app. Bộ nghe tin thoại chừa lại một nhân cho máy chủ.
- **Báo hết hạn mức 5 giờ của gói Claude ghi giờ mở lại theo múi giờ của bạn**, không còn theo giờ UTC.
- Windows: kết nối chạy bằng `npx` không còn hỏng khi đường dẫn có dấu cách, và link dạng `/C:/...` trong câu trả lời bấm mở được.

### Cải thiện
- **Mở chat mới bằng Claude Code đỡ tốn hạn mức**: phần lời dặn hệ thống giữ y nguyên giữa các chat để đọc lại từ bộ nhớ đệm.
- Bảng từ 4 cột trở lên trong Trò chuyện được rộng hơn trên máy tính, chữ thường vẫn giữ khổ dễ đọc.

## [1.3.6] - 2026-11-03
### Sửa lỗi
- **Trên điện thoại, bấm nút Cập nhật ở đáy menu thì menu tự đóng**, trang Cập nhật hiện ra ngay. Trước đây trang đã chuyển nhưng menu vẫn che.
- **Bấm Nâng cao trên điện thoại không còn làm menu đóng mất**, nên chọn được các mục bên trong.

## [1.3.4] - 2026-11-03
### Sửa lỗi
- **Bot Zalo trong nhóm nhận ra khi được tag bằng tên Zalo của nick**, kể cả ngay sau khi máy chủ khởi động lại. Trước đây NAOSO quên tên đó mỗi lần khởi động lại, nên tag nick bằng tên khác với tên kết nối thì bot im.

## [1.3.3] - 2026-11-03
### Sửa lỗi
- **Trang Chatbot ghi đúng tên bộ não đang chọn**, không còn hiện chữ "brain" hay đường dẫn thư mục. Phần giải thích mức **Được ghi** và **Toàn quyền** của bot cũng ghi "bộ não".

## [1.3.2] - 2026-11-03
### Cải thiện
- **Tiêu đề trang khớp tên trên thanh bên**: Bản đồ bộ não, Việc cần làm, Trợ lý, Kết nối dữ liệu, Kênh của tôi, Chọn Models.
- **Trên điện thoại, ô chọn bộ não nằm đầu menu**, mở menu ra là thấy ngay đang ở bộ não nào.

## [1.3.1] - 2026-11-03
### Cải thiện
- Chỉ đổi số phiên bản. Hai thay đổi định đưa vào bản này nằm ở bản 1.3.2.

## [1.3.0] - 2026-11-03
### Cải thiện
- **Thanh bên mới một cột**: các mục chia khúc có tên nhỏ (Đội ngũ, Kiến thức, Kết nối, Hệ thống).
- **Tên mục dễ hiểu hơn trên thanh bên**: Bản đồ bộ não, Trò chuyện, Việc cần làm, Trợ lý, Kết nối dữ liệu, Chọn Models.
- **Số phiên bản và nút Cập nhật luôn hiện dưới đáy thanh bên**, có bản mới thì nút chuyển vàng.
- **Nâng cao nằm dưới Tài khoản**, bấm là xổ Terminal, Plugin, Webhook, Phiên đăng nhập, Link chia sẻ và Cộng đồng NAOSO. Ngôn ngữ chọn trong Cài đặt. Các trang và thanh trên giữ nguyên như 1.2.1.

## [1.2.1] - 2026-11-03
### Cải thiện
- **Chợ ứng dụng có NAOSO Gate**: ChatGPT, Claude nối vào NAOSO qua một gói, đọc và nhắn vào hội thoại, ghi sổ tay. Máy đã cài gói **NAOSO trong ChatGPT** thấy Gate như một bản cập nhật, không phải nối lại.
- **14 gói của Chợ ứng dụng đổi sang mã tiếng Anh**, ví dụ Quản lý khách hàng là `naota.crm`. Gói đã cài hiện **Có bản mới** và cập nhật tại chỗ, giữ nguyên dữ liệu.

## [1.2.0] - 2026-11-03
### Thêm mới
- **ChatGPT, Claude ghi sổ tay vào NAOSO.** Khi bạn bàn việc với một AI bên ngoài đã nối vào NAOSO, AI đó ghi lại bạn đã nói gì, đã chốt gì và vì sao. NAOSO giữ được ngữ cảnh và nhớ quyết định của bạn, không tốn lượt chạy nào.
### Cải thiện
- Trang **Ghi nhớ** ghi rõ là **NAOSO**: đồng bộ NAOSO với GitHub, NAOSO tự học từ trò chuyện, NAOSO đã tự học gì.

## [1.1.1] - 2026-11-03
### Sửa lỗi
- **Menu trên điện thoại không còn đè chữ.** Các mục cuối (Nguồn dữ liệu, Chợ ứng dụng, Hệ thống...) từng tràn lên ô ngôn ngữ, ô chọn bộ não và số phiên bản. Giờ mọi thứ xếp liền nhau, vuốt xuống là thấy.

## [1.1.0] - 2026-11-02
### Thêm mới
- **Bộ cài cho máy tính.** Tải Naota-Setup.exe (Windows) hoặc Naota-macOS.dmg (Mac), mở như mọi ứng dụng, không phải gõ lệnh.
- **Fanpage nối một lần, dùng cho ba việc:** bấm Đăng nhập Facebook là bot trả lời tin nhắn Messenger, trả lời bình luận dưới bài, và NAOSO đăng bài lên Trang ngay hoặc theo lịch. Có hướng dẫn từng bước.
- **Nghe tin nhắn thoại không cần Groq:** dùng khoá OpenAI, Gemini, hoặc bộ nghe chạy ngay trên máy. Chatbot Zalo cá nhân nghe được tin thoại và xem được video khách gửi.
- **AI bên ngoài giao việc cho NAOSO:** tìm, đọc và gửi lời nhắn vào một cuộc trò chuyện của NAOSO như chính bạn gõ, bạn xem được trực tiếp và bấm Dừng khi cần.
### Cải thiện
- **Chữ hiện ra dần khi trả lời** với mọi bộ não: Claude Code, Grok Build, Antigravity và các bộ não dùng khoá API.
- **Trang Webhook làm lại:** tóm tắt gọn một dòng, mỗi webhook mở trong một cửa sổ riêng, tìm quy trình theo tên.
- **Chọn bộ não** bằng danh sách riêng của NAOSO, giống nhau trên mọi máy và tự sắp được thứ tự. File .html mở ra xem trang ngay, mã ở tab bên cạnh. Dán đoạn dài thì xem trước rồi chọn dán hay đính kèm.
- **Đội ngũ tự thử lại** bước gặp lỗi tạm thời, và mỗi phần của kế hoạch ghi rõ phải chờ phần nào xong trước.
### Sửa lỗi
- Đăng nhập Claude trên máy có trình duyệt tự hoàn tất, không còn chờ mã. Kéo thả file vào khung chat chính chạy lại, ghi nhớ bớt lấy nhầm nhật ký cũ, tên file có dấu giữ đúng khi tải về.
## [1.0.5] - 2026-11-02
### Sửa lỗi
- **Nút Cập nhật trên VPS không còn đứng chờ mãi.** Máy chủ chạy NAOSO bằng tài khoản thường mà chưa cho phép tự cập nhật thì trang báo lỗi ngay, kèm lệnh cập nhật tay và cách bật nút Cập nhật, thay vì chờ 10 phút rồi bảo tải lại trang.

## [1.0.4] - 2026-11-02
### Cải thiện
- **Bộ icon mới** cho cả thanh bên lẫn bên trong app, nét gọn và dễ nhận hơn.
- Mục **Linh vật** đổi tên thành **Avatar**.
- **Cập nhật** ra hẳn thanh bên, ngay dưới **Tài khoản**. Có bản mới thì mục này hiện chấm **Mới**.
- Chữ "brain" sót lại trong giao diện, trang Plugin và trang Tự học đã đổi sang tiếng Việt: **bộ não** là kho ghi chú, **model AI** là Claude, ChatGPT...

## [1.0.3] - 2026-11-02
### Cải thiện
- **Trang Tài khoản và Cài đặt** ghi khối **Tên NAOSO** thay cho chữ Workspace. Trang **Models AI** ghi nhãn **Chính** trên thẻ bộ não chính.

## [1.0.2] - 2026-11-02
### Cải thiện
- **Chợ ứng dụng gọi một tên.** Nút và lời nhắc ở trang Cộng sự, Nguồn dữ liệu, Plugin đều ghi **Chợ ứng dụng**, khớp thanh bên.
- **Bớt chữ tiếng Anh khó hiểu:** trang Học ghi Ghi nhớ, Cộng sự, Quy trình, Bảng việc, **Dọn dẹp định kỳ**; trang Models AI ghi **bộ não chính**; trang Tài khoản ghi **Tên NAOSO của bạn**.

## [1.0.1] - 2026-11-02
### Cải thiện
- **Thanh bên gọn hơn.** Mọi mục hiện một lượt, không phải mở từng nhóm. Mục ít dùng gom vào nhóm **Nâng cao**, nhóm **Hệ thống** ghim ở đáy.
- **Tên menu dễ hiểu hơn:** Sơ đồ, Tài liệu, Ghi nhớ, Đội ngũ, Bảng việc, Nguồn dữ liệu, Chợ ứng dụng, Kênh của tôi, Models AI. Ra lệnh bằng giọng nói nhận cả tên mới.
- **Màn chào mừng nói dễ hiểu hơn.** Chọn bộ não bằng gói bạn đang dùng, vào xong bấm **Đăng nhập Claude** ở **Models AI**, không phải gõ lệnh.
- **Trang chủ toàn tiếng Việt:** Bộ não, Cộng sự, Kỹ năng, Quy trình, số ghi chú.
## [1.0.0] - 2026-10-31
### Thêm mới
- **NAOSO ra đời.** Bộ não AI của riêng bạn, do Hoàng Ngọc Vương phát triển cho cộng đồng NAOSO.
