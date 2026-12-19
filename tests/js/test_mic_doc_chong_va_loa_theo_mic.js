/* Nói bằng mic không còn lặp chữ, và loa bật tắt theo mic.

       node tests/js/test_mic_doc_chong_va_loa_theo_mic.js

   Chuyện đã xảy ra: trên điện thoại, tin nhắn đọc bằng mic ra dạng "Ok Ok Ok Ok có Ok có
   vẻ Ok có vẻ ở ...", vì mỗi mảnh nghe thêm được lại chép lại cả câu từ đầu. Cũng trên màn
   hình đó, thanh nhập chỉ có kẹp giấy, mic và gửi, không còn nút loa, nên không có cách nào
   bật hay tắt giọng Naota.

   Lỗi lặp chữ nằm ở onresult của voice.js: mã cũ cộng `accumulated += final` tính từ
   resultIndex. Chrome Android để resultIndex ở 0 và trả final là cả câu đến lúc đó, nên mỗi
   sự kiện lại cộng thêm một bản của câu ấy. Cách chữa: mỗi lần dựng lại từ toàn bộ
   event.results, còn phần đã nghe ở phiên trước thì giữ trong _committed.

   Lỗi mất nút loa: style.css giấu #ttsToggleBar trên màn hẹp với ý chuyển nó vào ngăn kéo,
   rồi nút trong ngăn kéo cũng bị gỡ. Chữa theo yêu cầu: loa đi theo mic, mic là công tắc. */
const fs = require('fs');
const path = require('path');

const REPO = path.join(__dirname, '..', '..');
const readRepoFile = (relative) => fs.readFileSync(path.join(REPO, relative), 'utf8');
const voiceJs = readRepoFile('dashboard/voice.js');
const appJs = readRepoFile('dashboard/app.js');
const quickSettingsJs = readRepoFile('dashboard/quick-settings.js');
const styleCss = readRepoFile('dashboard/style.css');
const indexHtml = readRepoFile('dashboard/index.html');

let failed = [];
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

// First match of a pattern in a text, or '' when it is absent.
const firstMatch = (text, pattern) => (text.match(pattern) || [''])[0];

// ---- 1. Nhận giọng dựng lại câu, không cộng dồn ----
const resultHandler = firstMatch(voiceJs, /_onRecognizerResult\(event\) \{[\s\S]*?\n\t\}\n/);
check('có hàm xử lý onresult', !!resultHandler);
check(
  'CANARY: hết `accumulatedTranscript +=` (cộng qua từng sự kiện chính là lỗi)',
  !/accumulatedTranscript \+=/.test(voiceJs),
);
check(
  'duyệt lại toàn bộ results từ đầu, không bắt đầu từ resultIndex',
  /for \(const result of Array\.from\(event\.results\)\)/.test(resultHandler) &&
    !/event\.resultIndex/.test(resultHandler),
);
check(
  'phần final được gán lại qua _ghepChuyenBien chứ không nối vào đuôi',
  /this\.accumulatedTranscript = this\._ghepChuyenBien\(finalPart\.trim\(\)\);/.test(resultHandler),
);

// Chạy thật hàm ghép: cắt nó ra khỏi class cùng hai hàm tĩnh nó gọi
// (NaotaVoice.ghepSua lo bản sửa của câu đã chốt, _overlap tìm phần chồng nhau).
const mergeMethod = firstMatch(voiceJs, /_ghepChuyenBien\(finalNay\) \{[\s\S]*?\n\t\}/);
check('có hàm _ghepChuyenBien', !!mergeMethod);
const repairMethod = firstMatch(voiceJs, /static ghepSua\(daCo, manh\) \{[\s\S]*?\n\t\}/);
const overlapMethod = firstMatch(voiceJs, /static _overlap\(left, right\) \{[\s\S]*?\n\t\}/);
check('có hàm ghepSua', !!repairMethod);
const mergeBody = [
  'const NaotaVoice = class { ' + repairMethod + overlapMethod + ' };',
  'const self = { _committed: committed, ' +
    mergeMethod.replace(/^_ghepChuyenBien/, '_ghepChuyenBien') +
    ' }; return self._ghepChuyenBien(finalNay);',
].join('');
const mergeFinal = new Function('committed', 'finalNay', mergeBody);

check(
  'Android gửi final dài hơn lần trước thì lấy bản dài, không nối',
  mergeFinal('Ok có', 'Ok có vẻ') === 'Ok có vẻ',
  mergeFinal('Ok có', 'Ok có vẻ'),
);
check(
  'final giống hệt phần đã chốt thì không nhân đôi',
  mergeFinal('Ok có vẻ', 'Ok có vẻ') === 'Ok có vẻ',
);
check(
  'câu mới khác hẳn thì nối vào sau',
  mergeFinal('Xin chào', 'hôm nay thế nào') === 'Xin chào hôm nay thế nào',
);
check('chưa chốt chữ nào thì lấy nguyên final', mergeFinal('', 'Ok') === 'Ok');

// ---- 2. Phiên tự mở lại không đánh rơi nửa câu đầu ----
// Đường mở lại thật và phần _committed dự phòng được chạy trong test_voice_mobile_regressions.js.
check(
  'người dùng tự mở nghe là lượt mới: _committed được xoá',
  /startListening\([^)]*\) \{[\s\S]*?this\._committed = '';/.test(voiceJs),
);
// Hai ô nhớ của lượt phải được dọn TRƯỚC khi gửi: gửi rồi mới dọn thì onTranscript gọi lại
// startListening sẽ đọc phải chữ cũ. Mẫu cho phép chen thêm dòng gán field khác ở giữa (như
// dòng của _batDauLuot, giới hạn độ dài một lượt), ngoài ra không có gì khác.
check(
  'dọn _committed rồi mới gửi',
  /this\._committed = '';\s*\n\s*this\._duoiTam = '';\s*\n(?:\s*this\._\w+ = [^\n]*\n)*\s*if \(finalText\) this\.onTranscript\(finalText\);/.test(
    voiceJs,
  ),
);
// Chốt cũ của test_mic_khong_tu_gui phải còn, sửa onresult không được làm mất.
check(
  'onstart và onend vẫn hạ _starting ngay dòng đầu',
  /_onRecognizerStart\(\) \{\s*\n\s*this\._starting = false;/.test(voiceJs) &&
    /_onRecognizerEnd\(\) \{\s*\n\s*this\._starting = false;/.test(voiceJs),
);

// ---- 3. Naota không đọc một đoạn hai lần ----
check(
  'enqueueSpeak bỏ qua đoạn trùng với đoạn vừa xếp hàng',
  /clean === this\._lastQueued && !opts\.force\)\) return;/.test(voiceJs),
);
check(
  'stopSpeaking quên đoạn cuối để lượt sau đọc lại được',
  /this\._lastQueued = '';/.test(voiceJs),
);

// ---- 4. Loa đi theo mic ----
check(
  'quick-settings đưa ra window.NaotaTts.set dùng chung setSpeech',
  /window\.NaotaTts = \{ set: setSpeech/.test(quickSettingsJs),
);
check('bấm mic thì loa theo trạng thái handsFree', /window\.NaotaTts\.set\(talkMode\)/.test(appJs));
// Bấm mic là gọi, phím Space không mở mic nữa, nên cũng không còn kiểu giữ Space để bật loa.
check('phím Space không mở mic', !/\.code === ['"]Space['"]/.test(appJs));
check('Esc thoát rảnh tay thì tắt loa', /window\.NaotaTts\.set\(false\)/.test(appJs));
// Thả Space chỉ là hết một câu chứ không dừng nghe; tắt loa ở đây thì câu trả lời bị câm.
const keyupHandler = firstMatch(appJs, /addEventListener\(['"]keyup['"][\s\S]*?\}\);/);
check('CANARY: thả Space không đụng tới loa', !/NaotaTts/.test(keyupHandler));
// Không thêm đường gửi tin mới (chốt của test_mic_khong_tu_gui). Mười hai chỗ gọi hiện có:
// ngoài các đường gửi thường, chỗ thứ 5 là sendMessage tự gọi lại khi file đính kèm tải xong
// (test_mic_khong_tu_gui giữ kỹ chỗ này); các chỗ còn lại đều là HOÃN rồi gửi: câu chen ngang
// gửi khi lượt cũ dừng hẳn, câu nói lúc mất WebSocket gửi khi nối lại, câu nói lúc Naota đang
// trả lời trong cuộc gọi gửi khi xong lượt, câu dở dang khi ChatGPT Live hết lượt đi qua đường
// Cơ bản (chuyenSangCoBan), tin có "/ten" lạ thì nạp lại danh sách skill và cộng sự rồi gửi.
// Nút Nghe trên thẻ cuộc gọi hẹn giờ là người bấm, không phải mic tự gửi. Nút "Gửi lại câu
// này" nay là nút Tua lại, chỉ đưa câu hỏi về ô nhập.
const sendCalls = (appJs.match(/(?<!function )\bsendMessage\(/g) || []).length;
check(
  'đúng 12 chỗ gọi sendMessage (thêm tin chờ nạp lại danh sách lệnh /)',
  sendCalls === 12,
  sendCalls,
);

// ---- 5. Mic là công tắc DUY NHẤT (đã chốt: không cần nút bật tắt loa riêng) ----
check('CANARY: HTML không còn #ttsToggleBar', indexHtml.indexOf('id="ttsToggleBar"') === -1);
check('CSS không còn .tts-bar-btn', !/\.tts-bar-btn/.test(styleCss));
check('quick-settings không tìm nút đã gỡ nữa', !/['"]ttsToggleBar['"]/.test(quickSettingsJs));

// ---- 5b. iPhone: nghe từng câu, phát tiếng qua một phần tử Audio dùng lại ----
// WebKit không nghe liên tục được: continuous=true thành một phiên ghi âm không tự dừng, và
// onend tự mở lại thì càng kéo dài. iOS cũng chỉ cho phát tiếng khi do một cú chạm khởi động;
// mỗi new Audio() là một phần tử chưa được mở khoá, nên đoạn đầu kêu còn các đoạn sau im.
check('có hàm nhận ra iOS', /_laIOS\(\) \{/.test(voiceJs) && /iP\(hone\|ad\|od\)/.test(voiceJs));
check(
  'iOS: tắt chế độ nghe liên tục',
  /if \(this\._laIOS\(\)\) rec\.continuous = false;/.test(voiceJs),
);
// So theo hành vi chứ không theo nguyên chuỗi: điều kiện mở lại phải gồm "người dùng chưa
// dừng" và "không phải iOS", nhưng vẫn cho chen điều kiện khác (như chốt mic hỏng hẳn). Mẫu
// cứng thì mỗi lần sửa đúng lại đỏ oan.
check(
  'iOS: onend không tự mở lại phiên (hết câu là gửi)',
  /const keepAlive = !this\.userStopped &&[^\n]*\n\s*if \(keepAlive && \(!this\._laIOS\(\) \|\| this\.managedEndpoint\)\)/.test(
    voiceJs,
  ),
);
// startListening có nhận tham số (cờ phân biệt máy tự gọi với người bấm), nên mẫu chừa chỗ.
check(
  'iOS: mở khoá phần tử phát tiếng ngay trong cú bấm mic',
  /this\._moKhoaAudioIOS\(\); \/\/ iOS/.test(voiceJs) &&
    /startListening\([^)]*\) \{[\s\S]*?_moKhoaAudioIOS\(\)[\s\S]*?this\.recognition\.start\(\)/.test(
      voiceJs,
    ),
);
const iosBranch = firstMatch(
  voiceJs,
  /if \(this\._laIOS\(\)\) \{\s*\n\s*\/\/ iOS: one reused[\s\S]*?\n\t\t\treturn;\n\t\t\}/,
);
check(
  'iOS: _playChunk dùng lại MỘT phần tử Audio',
  /this\._iosAudio \|\| \(this\._iosAudio = new Audio\(\)\)/.test(iosBranch),
);
// Bỏ các dòng chú thích trước khi soi, vì chú thích có nhắc chữ "preload" để giải thích.
const iosCode = iosBranch
  .split('\n')
  .filter((line) => !/^\s*\/\//.test(line))
  .join('\n');
check(
  'iOS: không preload và không đi qua AudioContext',
  iosCode && !/preload|createMediaElementSource/.test(iosCode),
);
check(
  'iOS: đoạn phát hỏng vẫn đi vào _chunkFailed như đường thường',
  /_chunkFailed\(i, retry\)/.test(iosBranch),
);

// ---- 6. Số phiên bản trên đường dẫn (chống trình duyệt giữ bản cũ) ----
function assetVersion(fileName) {
  const escaped = fileName.replace(/\./g, '\\.').replace('-', '\\-');
  const found = indexHtml.match(new RegExp(escaped + '\\?v=(\\d+)')) || [];
  return Number(found[1] || 0);
}
const BUMPS = [
  ['voice.js đã tăng số (>= 17)', 'voice.js', 17],
  ['app.js đã tăng số (>= 101)', 'app.js', 101],
  ['quick-settings.js đã tăng số (>= 7)', 'quick-settings.js', 7],
  ['style.css đã tăng số (>= 81)', 'style.css', 81],
  ['voice.js tăng số thêm lần nữa cho đường iOS (>= 18)', 'voice.js', 18],
];
for (const [label, fileName, minimum] of BUMPS) {
  const version = assetVersion(fileName);
  check(label, version >= minimum, version);
}

console.log();
check(
  'slash only sends after opening the selected session',
  /if \(\!didOpen\) return;[\s\S]{0,150}if \(slashInfo.message\) sendMessage\(slashInfo.message\)/.test(
    appJs,
  ),
);
if (failed.length) {
  console.log('ĐỎ ' + failed.length + ' mục: ' + failed.join(', '));
  process.exit(1);
}
console.log('Tất cả xanh.');
