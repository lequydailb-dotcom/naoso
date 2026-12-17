# Quy ước dev (phiên Claude Code làm việc trên repo này)

File này tách khỏi `CLAUDE.md`. Lý do: `CLAUDE.md` là system prompt đi vào
MỌI lượt chat của Naota, có trần ngân sách (`tests/python/test_prompt_budget.py`), mà quy ước
dev thì người dùng Naota không bao giờ cần. Để ở đây thì viết bao nhiêu cũng được, không đánh
thuế lên lượt chat nào cả.

## Nhánh, PR và merge

- Vẫn phát triển trên nhánh riêng và mở PR như thường lệ.
- CI xanh rồi thì **merge thẳng vào `main`** (rebase/squash, giữ lịch sử thẳng, repo này không
  dùng merge commit). Để thay đổi lên VPS thử được ngay, không
  cần hỏi lại mỗi lần. Khác biệt duy nhất so với thường lệ là merge không chờ ai duyệt tay.
- **CI đỏ thì KHÔNG merge.** Sửa cho xanh đã.
- Quy tắc: **mỗi lần merge vào `main` phải phát hành số phiên bản
  mới**, tăng `VERSION` và cập nhật `CHANGELOG.md` trong cùng PR để các máy khác nhận biết
  có bản cập nhật. Trước khi merge, kiểm tra số này lớn hơn phiên bản hiện tại trên
  `origin/main`; sau khi merge, xác nhận luồng build/phát hành bản cập nhật thành công.
  Không coi việc merge code là đã phát hành xong nếu bản mới chưa được xuất bản.

## Đặt xí chỗ số phiên bản TRƯỚC khi code

Lý do: số phiên bản từng bị trùng nhiều lần liên tiếp, vì một PR khác merge trước lấy mất số. Lần cuối xảy ra khi PR đã xanh hết CI, phải rebase và đánh số
lại từ đầu.

Nguyên nhân gốc: repo này thường có vài phiên Claude Code chạy song song. Số chọn ở cuối việc
là số chọn bằng thông tin đã cũ.

Quy trình:

1. `git fetch origin main`, đọc `VERSION` trên `origin/main`.
2. Liệt kê các PR **đang mở**, đọc số phiên bản trong tiêu đề. Mọi số ở đó coi như **đã có
   người lấy**, dù `main` chưa mang số đó.
3. Lấy số trống kế tiếp sau tất cả.
4. Đẩy commit bump `VERSION` + `CHANGELOG.md` **ngay đầu nhánh**, kèm PR nháp mang số đó trong
   tiêu đề. Đây mới là hành động đặt xí chỗ: phiên sau đọc được ở bước 2. Phần thân changelog
   viết sau cũng được.
5. Xong mới viết code.

Hai tình huống hay gặp:

- **`main` vẫn vượt qua số đã đặt.** Rebase và đánh số lại. Chỉ `VERSION` và `CHANGELOG.md`
  xung đột nên mất đúng một nhịp, không phải làm lại thay đổi.
- **Một PR mở mang số đã cũ** (ví dụ: một PR cũ còn giữ số mà PR khác đã phát
  hành). Số như vậy nói rằng "có người nhắm", không phải "còn hợp lệ". Chính phiên
  của PR đó phải đánh số lại trước khi merge.

Quy ước này giảm va chạm chứ không diệt hết: hai phiên khởi động cách nhau vài giây vẫn có thể
cùng đọc `main` rồi cùng chọn một số. Cái nó tránh là va chạm ở phút cuối, lúc PR đã xanh và
mọi thứ đã xong.

## Thiết kế giao diện: đọc `docs/dev/design-style.md` trước

`docs/dev/design-style.md` gom các lần sửa giao diện của bản nguồn (chữ, điện thoại, màu, bố cục, nút, câu chữ, trang
của gói Store, cách làm việc), có danh sách kiểm trước khi gửi và bảng những lần đổi ý. Luật riêng của NAOTA (không tự
bỏ tính năng, màu thương hiệu) đứng trên file đó.

- Việc nào có giao diện (dashboard, trang HTML của gói trong `naota-store`) thì đọc file đó trước khi vẽ, và chạy mục 0
  "Kiểm trước khi gửi" trước khi báo xong.
- Màn mới hoặc thiết kế lại: làm bản HTML cho chủ duyệt trước khi code, trừ khi chủ bảo làm thẳng.
- Chủ chốt thêm một luật thiết kế mới thì ghi vào file đó (đúng mục, kèm ngày và lời chủ), cùng PR với thay đổi.

## Chữ hiện lên màn hình

Giao diện chạy bằng tiếng Anh với người dùng trình duyệt tiếng Anh, nên chữ MỚI viết cho màn hình
không được là tiếng Việt trần:

- **Dashboard (JS, HTML):** thêm khoá vào CẢ `dashboard/i18n/vi.json` lẫn `en.json`, gọi `t("...")`
  (hoặc hàm rào `tw()` của file). `tests/js/test_i18n.mjs` đỏ khi một file JS có chữ Việt trong mã
  chạy mà không nằm trong danh sách ngoại lệ dữ liệu.
- **Server:** chữ trả về cho màn hình (lỗi, thông báo, nhãn) viết `localefmt.chu("tiếng Việt",
  "English")`. Không có request (Telegram, việc nền) thì nó theo `ui_lang` của máy.
- **Prompt gửi cho model viết tiếng Anh, MỘT bản cho mọi ngôn ngữ** (từ 15/11/2026). Không đi qua i18n, không
  dịch ra từng thứ tiếng: model trả lời theo ngôn ngữ người dùng nhờ khối `# === NGÔN NGỮ ===`. Luật mới, mô tả tool
  mới viết tiếng Anh; phần cũ còn tiếng Việt thì dịch khi PR đụng tới. Giữ nguyên tiêu đề `# === ... ===` (mốc đo
  token) và tên mà chương trình tự viết hay tự đọc (`[Phiên chat: ...]`, `[NGỮ CẢNH GIAO DIỆN: ...]`...).
  `tests/python/test_core_prompt_english.py` canh các khối lõi.
- **KHÔNG dịch:** regex nhận câu người dùng gõ hay nói, log, nội dung ghi vào brain của người dùng.

## Chữ giải thích gập vào nút (i)

Giải thích dài phải gọn lại trong chữ (i), không để xổ hết ra bên ngoài. Luật cứng cho MỌI màn hình của dashboard:

- **Ngoài mặt chỉ để thứ cần nhìn và cần bấm:** tiêu đề, nhãn, trạng thái, số liệu, ô nhập, nút. Một dòng phụ ngắn
  (tới khoảng 100 ký tự, một câu) được đứng ngoài nếu thiếu nó người ta không biết bấm gì.
- **Câu giải thích dài hơn thế** (vì sao, lưu ý, cách làm từng bước, rủi ro, khác nhau giữa hai lựa chọn) **nằm trong
  nút (i)**: `NaotaInfo.btn(t("info.more"))` cạnh tiêu đề hoặc nhãn, `NaotaInfo.body(...)` ngay sau, hoặc
  `NaotaInfo.pair(html, nhãn)` khi không có tiêu đề để đứng cạnh (`dashboard/info-tip.js`). HTML tĩnh dùng cùng hai lớp
  `info-i` / `info-body`, mẫu ở đầu file đó. Bấm mới mở, trong một popup cạnh nút (điện thoại: bảng từ dưới lên), không xổ ra trong trang. Khối `info-body` chỉ là nguồn chữ cho popup và luôn ẩn.
- **Không gập:** lỗi và câu xác nhận hiện ra sau khi người dùng bấm (họ đang chờ đúng câu đó), placeholder, nội dung
  người dùng mở ra để đọc (nhật ký cập nhật, nội dung chat, ghi chú). Cảnh báo về tiền hay mất dữ liệu: để ngoài một câu
  ngắn nói rủi ro, phần giải thích vẫn vào (i).
- **Mô tả do server gửi** (plugin, kênh): thẻ hiện tối đa hai dòng, đầy đủ trong (i).
- `tests/python/test_info_tip_rule.py` đỏ khi một chuỗi trên 100 ký tự được vẽ ra mà không nằm trong khối (i). Chuỗi
  dài hợp lệ (lỗi, xác nhận...) ghi vào `tests/python/info_tip_allow.json` kèm lý do; đừng ghi một lời giải thích
  vào đó để cho qua test.

## Không lặp lại tiêu đề trang

Tiêu đề lặp lại chỉ tốn diện tích hiển thị. Đầu mỗi trang đã có thanh tiêu đề chung (`.cview-head`, chữ lấy từ `page.<id>.title` và
`page.<id>.sub`), nên:

- **Thân trang không vẽ lại tên trang**, kể cả khi kèm một câu khẩu hiệu ("Webhook: sự kiện bên ngoài gọi Naota làm
  việc" ngay dưới tiêu đề "Webhook" là sai). Mở trang là vào thẳng thứ cần nhìn: số liệu, danh sách, nút bấm.
- Nút (i) từng đứng cạnh cái tiêu đề thừa thì dời sang cạnh nút hành động chính, hoặc dùng `NaotaInfo.pair(html, nhãn)`
  với một nhãn nói đúng nội dung bên trong ("Cách lấy cookie").
- Tiêu đề thẻ bên trong trang phải mang thông tin mới (một con số, một trạng thái), không nhắc lại tên trang hay tên tab.
- Trang tự ẩn `.cview-head` (Nhiệm vụ, Hội thoại, Nhóm, Chat) thì được có tiêu đề riêng, vì không còn gì để lặp.
- Tiết kiệm chỗ nói chung: phần tổng quan đầu trang giữ một hàng thấp, cái gì bấm mới cần thì mở trong popup thay vì
  xổ xuống đẩy cả trang.

## Khung chat: sửa một chỗ là rà và đồng bộ mọi màn (từ 2026-11-05)

Chủ repo chốt 05/11/2026: "từ lần sau các thay đổi về giao diện khung chat là phải rà soát lại toàn bộ các màn khác để
đồng bộ cùng". Lý do: lần đổi mic thành kiểu máy ghi âm chỉ làm ở ô chat chính, chủ phải nhắc thêm một lượt cho trang
Nhóm và trang Hội thoại.

- Đổi cách khung chat trông hoặc chạy (ô nhập, nút mic, nút gửi, đính kèm, Enter, trích dẫn, thẻ tin nhắn...) thì
  **trong cùng PR** phải áp cho mọi màn có khung chat tương tự, không đợi chủ nhắc.
- Các màn hiện có: chat chính (`app.js`, `composer-dictate.js`), Nhóm (`teams.js`), Hội thoại/Chatbot
  (`conversations.js`). Mic đọc chữ dùng chung `dictate.js`: tìm mọi chỗ gọi bằng `grep -n "NaotaDictate" dashboard/*.js`.
  Có màn chat mới thì thêm tên vào danh sách này.
- Tự nhảy số thứ tự khi xuống dòng (`chat-list.js`, từ 11/11/2026) chạy bằng MỘT bộ nghe chung, nhận ô chat qua danh
  sách `BOXES` trong file đó. Có ô chat mới thì thêm selector của nó vào `BOXES`, kèm một dòng kiểm trong
  `tests/js/test_chat_list_continue.js`.
- Màn nào cố ý để khác thì ghi lý do trong mô tả PR, và nói rõ với chủ.
- Thêm test cho từng màn đã đổi, để lần sau lệch là CI đỏ.

## Tính năng Zalo mới vào plugin `zalo-extras`, không tạo plugin mới

"nếu mà update tính năng mới thì cho vào trong plugin của Zalo luôn chứ đừng tạo một plugin
mới". Lý do: mỗi tính năng Zalo từng đẻ thêm một plugin (gửi ảnh, nhóm, đọc ảnh, kết bạn), trang Plugin bị phân mảnh
thành bốn mục cho một thứ chủ coi là một. Gói `naota.zalo` 2.0.0 (kho `naota-store`) đã gộp cả bốn thành MỘT plugin.

- Tool Zalo mới mà MCP của naota-zalo chưa có thì viết trong gói `naota.zalo` của `naota-store`, vào plugin
  `packs/naota.zalo/plugins/zalo-extras/`: thêm hàm vào module đúng mảng (`send_media.py`, `group.py`,
  `read_images.py`, `friend.py`), hoặc một module mới cạnh đó rồi thêm tên vào `_PARTS` trong `plugin.py`. Thêm tên
  tool vào `tools` của `plugin.yaml`, nâng số bản của plugin và của gói cùng nhau.
- **Không tạo thư mục plugin Zalo thứ hai**, trong gói đó hay trong `system/plugins/` của lõi.
  `tests/naota.zalo/test_zalo_extras.py` của kho đỏ khi gói có thêm thư mục plugin, mất một tool hay một tool bị đổi
  mức quyền.
- Mỗi tool tự khai mức quyền khi đăng ký (`min_mode`): đọc là `readonly`, ghi vào brain là `safe`, gửi hay đổi gì trên
  Zalo là `full`.
- Không thuộc luật này: phần lõi của kênh Zalo (đăng nhập QR, vòng đọc Hộp thư, bot trả lời) vẫn nằm trong
  `server/zalo_*.py` như trước. Luật chỉ nói về tool mới cho model gọi.

## Lỗi quyền của một bộ não: siết quyền ngay trên bộ não đó, không đổi model

Khi một bộ não có lỗ về quyền hay cách ly (ví dụ bot khách chạy Antigravity CLI chạm được hub của chủ), cách sửa là
giới hạn quyền của CHÍNH bộ não đó trên đúng đường đó, để nó vẫn chạy được với quyền đúng mức.

- **Không làm:** từ chối bộ não người dùng đã chọn, hay tự chuyển lượt sang model khác để né lỗi. Người dùng chọn
  model là chọn có chủ ý.
- **Làm:** tìm lớp chặn có thật của chính bộ não đó và dựng rào ở đó. Thứ tự nên thử:
  1. Cấu hình riêng cho từng lượt mà engine nhận (cờ, file cấu hình riêng, tham số phiên như `mcpServers` của
     `agy acp`), thay vì file dùng chung của máy.
  2. Cổng duyệt từng lần gọi công cụ do Naota trả lời (`can_use_tool` của Claude, `session/request_permission` của
     ACP), từ chối mọi thứ ngoài mức quyền.
  3. Thư mục làm việc trống riêng, HOME riêng, môi trường không mang bí mật.
  4. Lưới cuối (tripwire): thấy công cụ ngoài phạm vi trong luồng sự kiện thì cắt lượt ngay, bỏ chữ đã sinh, báo
     chủ; vẫn trên cùng model.
- **Chỗ nào chưa đo được trên CLI thật** thì ghi rõ là chưa đo trong chú thích và mô tả PR, chứ không lấy đó làm lý do
  chặn bộ não.
- **Không thuộc luật này:** đường dự phòng khi hết hạn mức hay quá tải mà CHỦ đã bật (`quota_fallback` của bot).

## Viết CHANGELOG.md

Nhật ký cập nhật được đọc trên màn hình dọc, nên viết CHO NGƯỜI ĐỌC TRÊN ĐIỆN
THOẠI, không phải cho lập trình viên đọc diff:

- **Ghi đủ:** mọi tính năng thêm, lỗi đã sửa và thay đổi người dùng nhìn thấy đều có một gạch riêng, 1 đến 2 câu. Không gom nhiều việc vào một gạch, không bỏ việc nhỏ. Việc nội bộ (test, CI) thì không ghi.
- Nói NGƯỜI DÙNG THẤY GÌ KHÁC, đừng kể tên hàm và đường dẫn file. Chi tiết kỹ thuật để trong
  thân commit và phần mô tả PR.
- Dùng `**` và dấu nháy ngược vừa phải. Trang có render markdown, nhưng một dòng dày đặc ký
  hiệu thì đọc trên màn hẹp rất mệt.
- **Viết HAI bản:** khối tiếng Việt trong `CHANGELOG.md` (bản gốc) và khối tiếng Anh
  cùng số phiên bản trong `CHANGELOG.en.md`, cùng số nhóm `###`. Trang Cập nhật hiện bản tiếng Anh
  cho thiết bị đọc tiếng Anh. `tests/python/test_nhat_ky_song_ngu.py` đỏ khi một phiên bản
  thiếu bản tiếng Anh, nên khối xí chỗ số phiên bản cũng phải có ở cả hai file.

## Ngôn ngữ của commit, PR và code

Repo mở cho người đóng góp quốc tế, nên phần NGƯỜI NGOÀI ĐỌC viết bằng tiếng Anh:

- **Commit message, tiêu đề và mô tả PR:** tiếng Anh.
- **Mọi code mới viết tiếng Anh**: tên module, hàm, biến, trường dữ
  liệu, comment, docstring, tên test và câu in trong `check(...)`, kể cả khi thêm vào một file cũ
  đang viết tiếng Việt. Không dịch lại phần code cũ không đụng tới. Chữ hiện cho người dùng đi qua
  i18n (`vi.json` có dấu, `en.json`). Bảng từ điển định danh tiếng Việt cũ cho người nước ngoài ở
  GLOSSARY, kiến trúc ở `ARCHITECTURE.md`.
- **Luật cứng cho tên mới:** `tests/python/test_english_identifiers.py` đỏ khi có tên tiếng Việt MỚI (hàm, lớp, biến,
  tham số, tên file) trong `server/`, `tools/`, `cli/`, `dashboard/`. Tên cũ nằm trong
  `tests/python/english_identifiers_baseline.json`, được ở yên tới khi PR đụng cụm đó. **Không bao giờ thêm tên mới vào
  file mốc để cho xanh**, viết bằng tiếng Anh. Đổi tên xong không cần sửa file mốc.
- **Giữ tiếng Việt:** `CHANGELOG.md` (bản gốc), file quy ước này, spec trong
  `docs/dev/`. Prompt gửi cho model thì viết tiếng Anh từ 15/11/2026 (xem mục "Chữ hiện lên màn hình").
- PR từ người ngoài không cần đụng `VERSION`/CHANGELOG: người merge tăng số và viết nhật ký.

## Bản dịch README và hướng dẫn cài nhanh

- `README.md` và `QUICKSTART.en.md` (tiếng Anh) là bản gốc. Bản tiếng Việt ở `docs/i18n/vi/` và
  `QUICKSTART.md` vẫn sửa tay cùng lúc như trước.
- Các bản khác ở `docs/i18n/<mã>/` (Trung, Tây Ban Nha, Nhật, Hindi, Bồ Đào Nha, Hàn, Nga, Đức,
  Pháp, Indonesia) là bản MÁY DỊCH. Thanh chọn ngôn ngữ sinh từ danh sách `LANGS` trong
  `tools/check_translations.py` bằng lệnh `--bars`, đừng sửa tay từng file. Dòng đầu mỗi file ghi
  file gốc và hash của nó lúc dịch. Sửa README tiếng Anh xong KHÔNG bắt buộc dịch lại ngay:
  workflow **Translations** sẽ cảnh báo bản nào đã cũ. Khi dịch lại, chạy
  `python tools/check_translations.py --stamp <file>` để cập nhật hash.
- Hình động trong README nằm ở `docs/assets/diagrams/*.svg`: chữ trong hình là tiếng Anh, mọi
  bản dịch dùng chung. Chú thích (alt) của hình thì dịch theo từng bản.
- `tests/python/test_machine_translations.py` canh link chết, anchor lệch và dấu gạch dài trong
  các bản dịch, nên dịch lại xong phải chạy test này.
- Server, giọng đọc và tài liệu hướng dẫn đầy đủ chỉ giữ tiếng Anh và tiếng Việt. Thêm thứ tiếng
  ĐẦY ĐỦ (lang_registry) khi có người dùng thật cần. Bản dịch CHỈ DASHBOARD (`dashboard/i18n/xx.json`)
  được nhận riêng: nó hiện cho trình duyệt thứ tiếng đó và có trong ô chọn ngôn ngữ, còn server lưu
  `ui_lang` là tiếng Anh (`uiLangForServer` trong console.js) để Telegram, việc nền, giọng đọc ra
  tiếng Anh thay vì rơi về tiếng Việt.
