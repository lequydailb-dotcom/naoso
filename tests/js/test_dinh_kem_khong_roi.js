/* Attachments must never vanish, neither on an early Enter nor when a chat is reopened.

       node tests/js/test_dinh_kem_khong_roi.js

   The report that started this: "gửi ảnh hoặc văn bản thì sau khi ấn enter không hiện ở đoạn
   chat, cũng không xem lại là đã gửi ảnh nào hay file nào".

   There were two separate causes:

   1. Enter pressed too early. Someone pastes an image (or a long text that becomes a .txt file),
      types a question and hits Enter while /upload is still running. sendMessage keeps only
      attachments that already have a path, so the unfinished file was dropped without a word:
      the message went out empty-handed and Naota never saw the file. Now the send waits for
      the upload, and a broken upload is reported instead of swallowed.

   2. Reopening a chat from the server (History, or recovery after the tab slept). The server
      stores only the text, with the "[File đính kèm ...]" block the dashboard puts in front.
      openStoredSession cut that block off and rebuilt the bubble with no attachments. Now the
      file list is read back from the block itself (readAttachments, formerly docDinhKem).

   Part 1 below runs the real readAttachments taken from the source, because a parsing slip like this
   does not show up when you only read the code. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (name) => fs.readFileSync(path.join(dashboardDir, name), 'utf8');
const appJs = readDashboard('app.js');
const styleCss = readDashboard('style.css');
const indexHtml = readDashboard('index.html');
const viStrings = JSON.parse(readDashboard(path.join('i18n', 'vi.json')));
const enStrings = JSON.parse(readDashboard(path.join('i18n', 'en.json')));

const failed = [];
function check(label, passed, detail) {
  const suffix = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

// Text of a top-level function in app.js, from its header up to (not including) the closing
// "\n}\n". Missing functions give an empty-ish slice so the checks fail instead of crashing.
function functionText(header) {
  const start = appJs.indexOf(header);
  return appJs.slice(start, appJs.indexOf('\n}\n', start));
}

// readAttachments (formerly docDinhKem) relies on two constants declared right above it, so both
// declarations come along.
function loadAttachmentParser() {
  const header = 'function readAttachments(';
  if (appJs.indexOf(header) < 0) throw new Error('không thấy hàm readAttachments trong app.js');
  const firstMatch = (re) => (appJs.match(re) || [''])[0];
  const constants = [
    firstMatch(/const CONTEXT_BLOCKS = \[[^\]]*\];/),
    firstMatch(/const IMAGE_EXT_RE = [^\n]*;/),
  ].join('\n');
  const source = constants + '\n' + functionText(header) + '\n}\n' + '\nreturn { readAttachments };';
  return new Function(source)().readAttachments;
}
const parseAttachments = loadAttachmentParser();

// ---------------------------------------------------------------------------------------------
// 1. Reopening a chat: attachments come back from the stored context block
// ---------------------------------------------------------------------------------------------
const imageMessage = [
  '[File đính kèm để ĐỌC (đường dẫn):\n- /root/.naota/upload/anh-san-pham.png\n',
  'Mặc định: chỉ đọc file rồi trả lời, KHÔNG tự lưu đi đâu.\n',
  'CHỈ khi user yêu cầu rõ thì mới: chuyển thành .md lưu vào Sources="/x/Sources", kèm frontmatter source.]\n\n',
  'ảnh này là gì?',
].join('');
let parsed = parseAttachments(imageMessage);
let shown = JSON.stringify(parsed);
const [image] = parsed;
check('exactly one file is read from the attachment block', parsed.length === 1, shown);
check('the name is the last part of the path', image && image.name === 'anh-san-pham.png', shown);
check('a .png file is of kind image', image && image.kind === 'image', shown);
check(
  'the url points at /upload/raw?name=<name>, the same url /upload returned',
  image && image.url === '/upload/raw?name=anh-san-pham.png',
  shown,
);
check("the 'Mặc định:' and 'CHỈ khi...' lines are NOT taken for files", parsed.length === 1);

const twoFileMessage = [
  '[File đính kèm để ĐỌC (đường dẫn):\n- C:\\Users\\lan\\.naota\\upload\\van-ban-dan-124933.txt\n',
  '- /root/.naota/upload/bao cao.pdf\nMặc định: chỉ đọc.]\n\nlên outline chi tiết cho tôi',
].join('');
parsed = parseAttachments(twoFileMessage);
shown = JSON.stringify(parsed);
const [textFile, pdfFile] = parsed;
check('several files: both are read', parsed.length === 2, shown);
check(
  'a Windows path (backslashes) still yields the right name',
  textFile && textFile.name === 'van-ban-dan-124933.txt',
  shown,
);
check('a .txt file is of kind file, not image', textFile && textFile.kind === 'file', shown);
check(
  'a space in the name is encoded in the url',
  pdfFile && pdfFile.url === '/upload/raw?name=bao%20cao.pdf',
  shown,
);

// A pinned-file block (file open in the editor) can sit before the attachment block.
const pinnedMessage = [
  '[FILE ĐANG MỞ trong trình sửa của Naota: /brain/wiki/a.md\nĐọc nó trước khi trả lời.]\n\n',
  '[File đính kèm (đường dẫn), Sources="/x/Sources", Attachments="/x/attachments":\n- /tmp/up/hinh.jpg]\n\n',
  '/notes lưu lại',
].join('');
parsed = parseAttachments(pinnedMessage);
shown = JSON.stringify(parsed);
check(
  'a pinned-file block in front does not hide the attachment block behind it',
  parsed.length === 1 && parsed[0].name === 'hinh.jpg',
  shown,
);
check(
  'the pinned file is NOT read as an attachment',
  !parsed.some((att) => /a\.md/.test(att.name)),
  shown,
);
check(
  'the skill-command variant of the block (/notes) is read too',
  parsed[0] && parsed[0].kind === 'image',
);

check('a plain message without a block gives nothing', parseAttachments('chào Naota').length === 0);
check(
  'null and undefined give nothing and do not throw',
  parseAttachments(null).length === 0 && parseAttachments(undefined).length === 0,
);
check(
  'a block that never closes gives nothing rather than a guess',
  parseAttachments('[File đính kèm để ĐỌC:\n- /x/y.png\nkhông có dấu đóng').length === 0,
);

// The real caller is drawStoredMsg: it rebuilds ONE stored message and is shared by opening a chat
// and by scrolling up to load older messages, so checking it covers both paths. It must pass
// the parsed list to the bubble and to the saved convo entry.
const rebuildBody = functionText('function drawStoredMsg(');
check(
  'rebuilding an old message parses attachments with readAttachments',
  /readAttachments\(msg\.content/.test(rebuildBody),
);
check(
  'and hands them to appendUserMessage instead of an empty array',
  /appendUserMessage\(cleanText, parsedAtts, timeMs[,)]/.test(rebuildBody) &&
    !/appendUserMessage\(cleanText, \[\], timeMs\)/.test(rebuildBody),
);
check(
  'the saved convo entry keeps the attachments too (survives the next F5)',
  // Extra fields (message id, assistant emoji) may follow the attachments.
  /return \{\s*role: 'user',\s*text: cleanText,\s*atts: parsedAtts,\s*ts: timeMs,\s*voice_metadata: msg\.voice_metadata[\s,]/.test(
    rebuildBody,
  ),
);

// ---------------------------------------------------------------------------------------------
// 2. Early Enter: wait for the upload, never send without the file
// ---------------------------------------------------------------------------------------------
const sendBody = functionText('function sendMessage(');
check(
  'sendMessage notices files still uploading (item.uploading)',
  /filter\(\(item\) => item\.uploading\)/.test(sendBody),
);
// The retry must carry opts along: the postponed send is the same user action, so the wfRun flag
// (the Run button on the Team page) must survive. Losing it makes the server treat the
// workflow command as a hand-typed message and guess at it again.
check(
  'while uploading it WAITS (Promise.all over item.xong) and then calls sendMessage again',
  /Promise\.all\(stillUploading\.map\(\(item\) => item\.xong/.test(sendBody) &&
    /sendMessage\(txt, options\)/.test(sendBody),
);
check(
  'only ONE wait is queued (two Enters do not send twice)',
  /if \(!uploadWait\)/.test(sendBody),
);
check(
  'while waiting the user is told why the message has not gone yet',
  /showActivity\(escapeHtml\(window\.t\('app\.att_wait_send'\)\)\)/.test(sendBody),
);
check(
  'a FAILED upload blocks the send and says so',
  /some\(\(item\) => !item\.uploading && !item\.path\)/.test(sendBody) && /app\.att_failed_send/.test(sendBody),
);
// Both gates must come BEFORE the item.path filter, or the unfinished file is already gone.
check(
  "the 'still uploading' gate comes before the item.path filter",
  sendBody.indexOf('item.uploading') < sendBody.indexOf('filter((item) => item.path)'),
);

// sendFile (formerly uploadFile) promises "done" and keeps that promise on every branch (success, HTTP error,
// network error, timeout).
const uploadBody = functionText('async function sendFile(');
check('sendFile (formerly uploadFile) sets the attEntry.xong promise', /attEntry\.xong = new Promise/.test(uploadBody));
check(
  'the promise resolves in finally (a failure still finishes, Enter never hangs)',
  /finally \{[\s\S]*doneCb\(\)/.test(uploadBody),
);
check(
  'finally also clears the uploading flag so the wait gate cannot stick',
  /finally \{[\s\S]*attEntry\.uploading = false/.test(uploadBody),
);

// ---------------------------------------------------------------------------------------------
// 3. Interface strings, CSS, cache busting
// ---------------------------------------------------------------------------------------------
const hasText = (table, key) => typeof table[key] === 'string' && table[key].length > 0;
for (const key of ['app.att_wait_send', 'app.att_failed_send']) {
  check('vi.json has ' + key, hasText(viStrings, key));
  check('en.json has ' + key, hasText(enStrings, key));
}
check(
  'the attachment bar can draw a hint line (.attach-note)',
  /className = 'attach-note'/.test(appJs) && /\.attach-note\b/.test(styleCss),
);
check(
  'removing a file or uploading a new one clears the old hint',
  (appJs.match(/attachmentNote = '';/g) || []).length >= 3,
);
check(
  'index.html bumps app.js so browsers drop the old copy',
  /app\.js\?v=(10[3-9]|1[1-9]\d|[2-9]\d\d|\d{4,})/.test(indexHtml),
  (indexHtml.match(/app\.js\?v=\d+/) || [])[0],
);

console.log();
if (failed.length) {
  console.log('FAIL ' + failed.length + ': ' + failed.join('; '));
  process.exit(1);
}
console.log('OK - test_dinh_kem_khong_roi: tất cả pass');
