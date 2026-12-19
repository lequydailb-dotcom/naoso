/* Dãy mốc hội thoại: bấm để nhảy ngay về một câu mình đã hỏi trong khung chat.

   Chạy:  node tests/js/test_moc_hoi_thoai.js

   Ý tưởng lấy từ ChatGPT: mép phải khung chat có một hàng vạch nhỏ, mỗi vạch ứng với một câu
   hỏi của mình, rê chuột vào thì bung danh sách để chọn. Không có nó, hội thoại dài muốn tìm lại
   câu cũ thì chỉ còn cách kéo thanh cuộn.

   Hành vi đã được thử trên Chromium thật trước khi chốt, 18 tình huống: chèn khi cần, đếm vạch,
   rê chuột mở danh sách, bấm thì nhảy đúng chỗ, vạch sáng chạy theo vị trí cuộn, 60 câu hỏi vẫn
   gọn trong khung, xoá hết thì tự gỡ, màn hẹp đổi cách hiện. Lượt thử đó bắt được một lỗi mà đọc
   mã không thấy: đường ngắm đặt sát mép trên làm vạch sáng chậm một câu so với nội dung đang chiếm
   màn hình. CI chỉ chạy node nên ở đây chỉ khoá được phần hợp đồng nằm trong mã nguồn.

   Dòng nào ghi CANARY là chỗ có một cách làm sai trông hợp lý hơn cách đúng. */
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (name) => fs.readFileSync(path.join(DASHBOARD, name), 'utf8');

const JS = readDashboard('chat-marks.js');
const CSS = readDashboard('style.css');
const HTML = readDashboard('index.html');
const APP_JS = readDashboard('app.js');
const WORKSPACE_JS = readDashboard('workspace.js');

const inJs = (pattern) => pattern.test(JS);
const inCss = (pattern) => pattern.test(CSS);
const inHtml = (pattern) => pattern.test(HTML);

// Hai con số px trong CSS: lề phải chừa cho dải mốc và lề âm kéo dải ra phần lề đó.
function railGutter() {
  const paddingMatch = CSS.match(
    /\.transcript\.cm-co-thanh \{ padding-right: (\d+)px;(?: overflow-x: hidden;)? \}/,
  );
  const pullBackMatch = CSS.match(
    /\.transcript\.cm-co-thanh > #chatMarks \{ margin-right: -(\d+)px; \}/,
  );
  return {
    padding: paddingMatch ? paddingMatch[1] : undefined,
    pullBack: pullBackMatch ? pullBackMatch[1] : undefined,
  };
}

function cacheVersionOfChatMarks() {
  const found = HTML.match(/chat-marks\.js\?v=(\d+)/);
  return found ? parseInt(found[1], 10) : -1;
}

// Mỗi nhóm là một danh sách [nhãn, hàm trả đúng/sai]. Chú thích trên từng dòng nói vì sao.
const GROUPS = [
  // ---- 1. File có mặt và được nạp ----
  [
    ['index.html có nạp chat-marks.js', () => inHtml(/chat-marks\.js/)],
    ['app.js không phải sửa gì cho tính năng này', () => !/chat-marks/.test(APP_JS)],
  ],

  // ---- 2. Ba lựa chọn kiến trúc ----
  [
    // (a) Theo dõi kết quả trên DOM thay vì móc vào từng chỗ thêm tin. Móc tay thì có ba chỗ
    //     (appendUserMessage, nạp hội thoại cũ, xoá chat), và chỗ thứ tư thêm sau sẽ bị quên.
    [
      'CANARY: dựng lại nhờ MutationObserver, không móc từng chỗ thêm tin',
      () => inJs(/new MutationObserver/),
    ],
    // Nghe cả subtree thì mỗi câu trả lời đang gõ từng chữ sẽ kích dựng lại hàng chục lần,
    // trong khi số câu hỏi không hề đổi.
    [
      'CANARY: chỉ nghe childList, không bật subtree',
      () => inJs(/observe\([^)]*\{\s*childList:\s*true\s*\}\)/) && !inJs(/subtree:\s*true/),
    ],
    // (b) Thanh là con của #chatArea. console.js mượn #chatArea qua lại giữa màn chính và trang
    //     Trò chuyện; là con thì tự đi theo, còn lớp fixed thì phải tự dò khung vừa chuyển đi đâu.
    [
      'CANARY: chèn vào bên trong #chatArea để đi theo khi khung bị mượn',
      () => inJs(/area\.insertBefore\(host/),
    ],
    [
      'CANARY: định vị sticky chứ không fixed',
      () =>
        inCss(/#chatMarks \{[^}]*position: sticky/) && !inCss(/#chatMarks \{[^}]*position: fixed/),
    ],
    // .transcript là flex dọc: một ô flex bình thường sẽ chiếm trọn một hàng và đẩy tin nhắn
    // xuống, nên cần height:0 cùng align-self:flex-end.
    [
      'CANARY: cao 0, không chiếm hàng, tin nhắn không bị đẩy',
      () => inCss(/#chatMarks \{[^}]*height: 0/),
    ],
    // (c) Chỉ chèn khi cần. `.transcript:empty::after` là câu mời "Nói hoặc gõ để bắt đầu"; có một
    //     node con thường trực thì khung hết :empty và câu mời biến mất mà không ai hay. app.js đã
    //     ghi lại đúng cái bẫy này cho #newMsgBtn.
    ['CANARY: CSS vẫn giữ câu mời khi khung trống', () => inCss(/\.transcript:empty::after/)],
    ['CANARY: có hàm gỡ node khi không đủ mốc', () => inJs(/function detach\(/)],
    [
      'ít mốc hơn ngưỡng thì gỡ hẳn, không để node rỗng',
      () => inJs(/marks\.length < MIN_MARKS\) return detach\(\);/),
    ],
    ['mới một câu hỏi thì chưa hiện thanh', () => inJs(/MIN_MARKS = 2/)],
  ],

  // ---- 3. Nhảy đúng chỗ trên cả hai trang ----
  [
    // offsetTop tính theo offsetParent, mà offsetParent đổi khi #chatArea bị dời trang. Lấy hiệu
    // hai getBoundingClientRect thì đúng ở mọi nơi; lỗi kiểu này chỉ lộ ra trên một trang.
    [
      'CANARY: tính độ cuộn bằng hiệu hai rect, không dùng offsetTop',
      () =>
        inJs(/getBoundingClientRect\(\)\.top - area\.getBoundingClientRect\(\)\.top/) &&
        !inJs(/\.offsetTop/),
    ],
    ['nhảy tới nơi thì bong bóng đích nháy lên', () => inJs(/cm-vua-nhay/) && inCss(/cm-vua-nhay/)],
  ],

  // ---- 4. Vạch sáng phải trùng nội dung đang chiếm màn hình ----
  [
    // Lỗi bắt được trên Chromium: đường ngắm sát mép trên thì câu 4 đã hiện rõ mà vạch 3 vẫn
    // sáng, chỉ vì vài chục pixel cuối của câu trả lời 3 còn sót trên đỉnh.
    ['CANARY: đường ngắm hạ xuống dưới mép trên', () => inJs(/clientHeight \* 0\.4/)],
    ['đường ngắm có mức trần để hội thoại câu ngắn không nhảy cóc', () => inJs(/Math\.min\(180,/)],
    [
      'vạch sáng cập nhật khi cuộn, gom nhịp bằng requestAnimationFrame',
      () => inJs(/requestAnimationFrame/) && inJs(/addEventListener\('scroll'/),
    ],
  ],

  // ---- 4b. Rê chuột phải chạm được tới danh sách ----
  [
    // Bản đầu bị chê: "hover vào nó đang bị hiện hơi xa trỏ nên không trỏ được". Hộp neo ở đỉnh
    // khung, chùm vạch ở giữa, khoảng trống giữa hai thứ không thuộc vùng hover nên chuột đi chéo
    // là rời vùng và hộp tắt trước khi tới. Gốc rễ: #chatMarks cao 0 thì mọi phần trăm dọc đều ra
    // 0; đặt hộp vào trong .cm-ray (có chiều cao thật) thì top:50% mới có nghĩa.
    [
      'CANARY: hộp nằm trong .cm-ray để căn giữa theo phần trăm',
      () => inJs(/rail\.innerHTML = ticks \+ '<div class="cm-hop"/),
    ],
    [
      'CANARY: hộp căn giữa theo chiều dọc, ngang tầm chùm vạch',
      () => inCss(/\.cm-hop \{[^}]*top: 50%[^}]*transform: translateY\(-50%\)/),
    ],
    [
      'CANARY: hộp áp sát dãy vạch, không có khe (right:100%)',
      () => inCss(/\.cm-hop \{[^}]*right: 100%/),
    ],
    [
      'hộp không vượt ra ngoài khung chat',
      () => inCss(/max-height: min\(420px, calc\(100% - 16px\)\)/),
    ],
    // Lớp chắn thứ hai: chuột ít khi đi thẳng, trượt ra mép rồi vào lại là chuyện thường.
    [
      'CANARY: đóng có độ trễ, chuột lỡ ra mép không tắt ngay',
      () => inJs(/closeTimer = setTimeout/),
    ],
    ['đã bấm chọn thì đóng liền, không chờ trễ', () => inJs(/closePanel\(true\)/)],
    // Hộp giờ cũng là con của ray; đếm theo ray.children thì đếm lẫn cả hộp và lệch chỉ số.
    [
      'CANARY: đếm vạch theo class, không theo ray.children',
      () => inJs(/rail\.querySelectorAll\(["']\.cm-vach["']\)/) && !inJs(/= rail\.children/),
    ],
  ],

  // ---- 5. Hội thoại dài ----
  [
    ['vạch xích lại gần nhau khi có nhiều câu hỏi', () => inJs(/MIN_GAP/) && inJs(/MAX_GAP/)],
    ['danh sách tự có thanh cuộn', () => inCss(/\.cm-hop \{[^}]*overflow-y: auto/)],
    [
      'câu dài trong danh sách cắt bằng dấu ba chấm',
      () => inCss(/\.cm-muc \{[^}]*text-overflow: ellipsis/),
    ],
    // Lỗi này đã tới tay người dùng: hội thoại dài thì danh sách thành một dải vệt mờ. .cm-hop là
    // flex column có max-height, con flex mặc định được phép co, nên nhiều mốc hơn chỗ chứa thì
    // mọi dòng bị ép mỏng thay vì hộp cuộn. Đo trên Chromium: 5 câu mỗi dòng 30.8px, 60 câu chỉ
    // còn 12px (bằng đúng phần đệm, chữ còn 0); thêm flex:none thì dòng nào cũng 30.8px.
    // Bài học lớn hơn luật CSS: câu "60 câu hỏi không tràn khung" ở đầu file vẫn đúng, hộp không
    // tràn thật, vì các dòng đã bị ép cho vừa. Đo đúng thứ nhưng sai chỗ đau, nên lỗi lọt qua cả
    // một lượt thử bằng trình duyệt thật.
    [
      'CANARY: dòng trong danh sách không được co, kẻo hội thoại dài mất chữ',
      () => inCss(/\.cm-muc \{[^}]*flex: none/),
    ],
  ],

  // ---- 6. Điện thoại dùng một cách hiện khác hẳn ----
  [
    // Bản cũ tắt hẳn tính năng trên màn hẹp, sau đó có yêu cầu làm cho cả điện thoại. Thu nhỏ dãy
    // vạch là sai: nó sống nhờ rê chuột (ngón tay không rê được) và nhờ một dải sát mép phải (giành
    // mất cú vuốt cuộn). Bỏ hai thứ đó đi thì không còn gì, nên màn hẹp là một nút mở tấm trượt
    // từ đáy lên, mỗi dòng đủ to để chạm.
    [
      'CANARY: màn hẹp dựng một nút, không gỡ bỏ tính năng',
      () => inJs(/host\.querySelector\('\.cm-nut'\)\.onclick = openSheet/),
    ],
    [
      'CANARY: CSS đổi cách hiện, không giấu cả khối',
      () =>
        inCss(
          /@media \(max-width: 860px\) \{\s*\.cm-ray \{ display: none; \}\s*\.cm-nut \{ display: inline-flex; \}\s*\}/,
        ) && !inCss(/#chatMarks \{ display: none; \}/),
    ],
    ['ngưỡng màn hẹp trùng với trang Trò chuyện (860px)', () => inJs(/NARROW_BELOW = 860/)],
    // Không có dãy vạch để chỉ vị trí bằng hình, nên nút phải ghi bằng số.
    ["nút ghi 'đang ở câu mấy trên tổng mấy'", () => inJs(/at \+ 1 \+ '\/' \+ marks\.length/)],
    // Nếu dừng sớm khi thiếu `ray` thì số trên nút đứng yên mãi, sai mà nhìn như vẫn chạy.
    [
      'CANARY: cập nhật vị trí không phụ thuộc có dãy vạch hay không',
      () => !inJs(/if \(!area \|\| !marks\.length \|\| !rail\) return;/),
    ],
    // Tấm trượt là lớp phủ toàn màn hình nên phải gắn ở body; nằm trong khung chat đang cuộn thì
    // nền mờ chỉ che được phần khung và còn trôi theo nội dung.
    [
      'CANARY: tấm trượt gắn vào body, không nằm trong khung chat',
      () => inJs(/document\.body\.appendChild\(sheet\)/),
    ],
    [
      'tấm trượt bám đáy màn hình',
      () => inCss(/\.cm-tam-lop \{[^}]*position: fixed[^}]*\}/) && inCss(/align-items: flex-end/),
    ],
    // Phải có đủ ba lối ra: nút X, chạm nền mờ, phím Esc. Thiếu một lối là bẫy trên màn nhỏ.
    ['đóng được bằng nút X', () => inJs(/cm-tam-dong/)],
    ['CANARY: chạm vào nền mờ cũng đóng', () => inJs(/e\.target === sheet/)],
    ['CANARY: phím Esc cũng đóng', () => inJs(/e\.key === 'Escape' && sheet/)],
    // Ngón tay cần một đích chạm thật, không phải một dòng chữ mảnh.
    [
      'mỗi dòng cao ít nhất 44px cho vừa ngón tay',
      () => inCss(/\.cm-tam \.cm-muc \{[^}]*min-height: 44px/),
    ],
    ['chừa vùng an toàn ở đáy (thanh vuốt Home)', () => inCss(/env\(safe-area-inset-bottom/)],
    // Xoay máy là đổi cách hiện giữa chừng; hai cách có cấu trúc node khác nhau nên phải dựng lại.
    ['CANARY: đổi cỡ màn hình thì dựng lại từ đầu', () => inJs(/\(narrow \? 'm\|' : 'd\|'\)/)],
  ],

  // ---- 7. Chữ người dùng gõ là dữ liệu, không phải HTML ----
  [
    [
      'CANARY: chữ câu hỏi được escape trước khi đưa vào danh sách',
      () => inJs(/escapeHtml\(mark\.text\)/),
    ],
    ['tôn trọng prefers-reduced-motion', () => inCss(/prefers-reduced-motion/)],
  ],

  // ---- 8. Không cản việc bôi đen chữ để copy ----
  [
    // Dải mốc nằm đè mép phải vùng chữ: quét chuột chọn một câu cũ là đi vào dải, danh sách bung
    // ra che mất và cắt ngang thao tác. Có ba lớp chắn; bỏ một lớp thì lỗi quay lại dưới dạng khác.
    ['dải mốc nằm sát mép phải, không lùi vào đè chữ', () => inCss(/\.cm-ray \{[^}]*right: 0;/)],
    [
      'dải rộng đúng bằng vạch dài nhất (20px), không phải 22px như bản đầu',
      () => inCss(/\.cm-ray \{[^}]*width: 20px;/),
    ],
    [
      'khung chat chừa lề phải cho dải mốc để hai vùng không chồng lên nhau',
      () => inCss(/\.transcript\.cm-co-thanh \{ padding-right: \d+px;( overflow-x: hidden;)? \}/),
    ],
    // Chừa lề vẫn chưa đủ (câu mình nhắn sát mục lục, rê tới cuối câu là bung danh sách):
    // #chatMarks căn flex-end nên đứng ở mép nội dung, dải vẫn phủ 20px cuối của bong bóng (đo
    // trên Chromium). Phải có lề âm đúng bằng padding-right thì dải mới ra hẳn phần lề trống.
    [
      'CANARY: dải mốc nằm trong lề phải (lề âm bằng đúng padding), không phủ cuối bong bóng',
      () => {
        const { padding, pullBack } = railGutter();
        return padding && pullBack && padding === pullBack && Number(padding) >= 20 + 12;
      },
    ],
    [
      'rê chuột thì mở sau một nhịp trễ (lướt qua mép không bung), bàn phím mở ngay',
      () =>
        inJs(/host\.addEventListener\('mouseenter', scheduleOpen\)/) &&
        inJs(/openTimer = setTimeout\(function \(\) \{\s*openPanel\(\);\s*\}, OPEN_DELAY\)/) &&
        inJs(/host\.addEventListener\('focusin', openPanel\)/) &&
        inJs(/clearTimeout\(openTimer\);\s*closePanel\(\);/),
    ],
    [
      'CANARY: đang giữ chuột kéo thì dải mốc không bắt chuột',
      () => inCss(/\.transcript\.cm-dang-chon \.cm-ray[^{]*\{[^}]*pointer-events: none/),
    ],
    [
      'CANARY: trước khi mở danh sách phải xét có đang bôi đen không',
      () => inJs(/function openPanel\(e\) \{[\s\S]{0,80}if \(isSelecting\(e\) \|\|/),
    ],
    ['nhận ra đang bôi đen nhờ nút chuột đang được giữ', () => inJs(/e\.buttons !== 0/)],
    ['và nhờ vùng chọn chữ không rỗng', () => inJs(/picked && !picked\.isCollapsed/)],
    // Chỉ nghe trong chatArea thì cú kéo thả ra ngoài khung không bao giờ gỡ class, dải chết hẳn.
    [
      'CANARY: theo dõi cú kéo trên document, không chỉ trong khung chat',
      () => inJs(/document\.addEventListener\(\s*'mouseup'/),
    ],
    [
      'bấm lên chính dải mốc không bị coi là bôi đen (vẫn nhảy về câu cũ được)',
      () => inJs(/host\.contains\(e\.target\)\) return;/),
    ],
    // Gỡ dải mà để lại lề thì khung chat chừa chỗ cho một thứ đã không còn.
    ['gỡ dải thì gỡ luôn lề phải', () => inJs(/classList\.remove\('cm-co-thanh'\)/)],
    [
      'điện thoại không chừa lề (dùng nút, không có dải)',
      () => inJs(/toggle\('cm-co-thanh', !isNarrow\(\)\)/),
    ],
  ],

  // ---- 9. Nút "≡ n/m" trên điện thoại đứng ở hàng nhãn, không đè bong bóng ----
  [
    // Bản đầu để nút sticky ở góc trên phải bên trong khung cuộn. Bong bóng của mình căn phải nên
    // cuộn tới đâu nút đè chữ tới đó, trong khi hàng nhãn ngay phía trên còn trống. Nay JS cắm nút
    // vào .panel-acts (màn Naota), .chatpage-bar (trang Trò chuyện) hoặc cuối hàng tên đối tác
    // (.ws-marks-host, trang Cộng sự), chọn theo khung đang chứa #chatArea vì node chat bị mượn.
    ['có hàm tìm chỗ đứng cho nút trên điện thoại', () => inJs(/function phoneSlot\(\)/)],
    [
      'chọn chỗ theo khung đang chứa #chatArea, không theo một id cố định',
      () =>
        inJs(/closest\('\.hud-right, \.chatpage-main, \.ws-main'\)/) &&
        inJs(/querySelector\('\.panel-label \.panel-acts, \.chatpage-bar, \.ws-marks-host'\)/),
    ],
    [
      'trang Cộng sự có chỗ cắm nút ở cuối hàng tên, ngoài #wsIdentity (ô đó vẽ lại mỗi lần mở chat)',
      () =>
        /`<div class="ws-idrow"><div class="ws-id" id="wsIdentity">\$\{loadingHtml\('ws\.loading_chat'\)\}<\/div><span class="ws-marks-host"><\/span><\/div>`/.test(
          WORKSPACE_JS,
        ),
    ],
    [
      'CANARY: màn hẹp thì đứng ở hàng nhãn, không có chỗ mới quay về khung',
      () => inJs(/var slot = \(narrow && phoneSlot\(\)\) \|\| area;/),
    ],
    [
      "CANARY: 'đã gắn' so với chỗ đứng thật, không mặc định là con của #chatArea",
      () => inJs(/host\.parentNode === slot/) && !inJs(/host\.parentNode === area/),
    ],
    [
      'trong .panel-acts thì đứng trước hai nút phóng to và thu nhỏ',
      () =>
        inJs(/classList\.contains\('panel-acts'\)\) slot\.insertBefore\(host, slot\.firstChild\)/),
    ],
    // Nút ở ngoài khung nên chuyển trang phải dựng lại, mà chuyển trang không làm đổi childList của
    // #chatArea. Trang Trò chuyện bật tắt class on-chat ở body, nên nghe đúng thuộc tính đó.
    [
      'CANARY: theo dõi class của body để chuyển trang cũng dựng lại nút',
      () =>
        inJs(
          /observe\(document\.body, \{\s*attributes: true,\s*attributeFilter: \['class'\],?\s*\}\)/,
        ),
    ],
    // Trong hàng nhãn, khối bọc là một ô thường (không sticky, không cao 0) và nút không tuyệt đối.
    [
      'CSS: #chatMarks ở hàng nhãn là ô thường, không sticky cao 0',
      () =>
        inCss(
          /\.panel-acts > #chatMarks, \.chatpage-bar > #chatMarks, \.ws-marks-host > #chatMarks \{\s*position: static; height: auto; width: auto;/,
        ),
    ],
    [
      'CSS: nút ở hàng nhãn không còn định vị tuyệt đối',
      () =>
        inCss(
          /\.panel-acts > #chatMarks \.cm-nut, \.chatpage-bar > #chatMarks \.cm-nut, \.ws-marks-host > #chatMarks \.cm-nut \{\s*position: static;/,
        ),
    ],
    [
      'hàng nhãn HỘI THOẠI có nhóm .panel-acts để cắm nút',
      () => inHtml(/<span class="panel-acts">/),
    ],
    ['chat-marks.js đã tăng số phiên bản cache (>= 3)', () => cacheVersionOfChatMarks() >= 3],
  ],
];

const failed = [];
for (const group of GROUPS) {
  for (const [label, holds] of group) {
    const passed = !!holds();
    console.log((passed ? 'ok   ' : 'FAIL ') + label);
    if (!passed) failed.push(label);
  }
}

console.log('');
if (failed.length) {
  console.log('THẤT BẠI ' + failed.length + ': ' + failed.join(', '));
  process.exit(1);
}
console.log('OK - test_moc_hoi_thoai: tất cả pass');
