/* Images inside a .md note must SHOW, including when the note sits in a subfolder.

       node tests/js/test_anh_trong_file_md.js

   Report: the open .md file showed no images; a pasted image link, or a reference to an image in
   a folder, should render inside the .md file too.

   Cause: mdToHtml resolved EVERY relative path from the BRAIN ROOT. A note at
   "06 - Sources/Ghi chu/note.md" containing ![](anh.jpg) made Naota look for <brain>/anh.jpg,
   which never exists, so the image became a grey box. Obsidian, VS Code and GitHub all read that
   path as "next to this file".

   mdToHtml really runs here (chat-render.js is required directly) and the URLs it produces are
   inspected; imgGone also runs on a fake <img> so the fallback chain is proven to work. */
const fs = require('fs');
const path = require('path');

const REPO = path.resolve(__dirname, '..', '..');
const chatRender = require(path.join(REPO, 'dashboard', 'chat-render.js'));
const readDashboard = (name) => fs.readFileSync(path.join(REPO, 'dashboard', name), 'utf8');

const failed = [];
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

const NOTE_FOLDER = '06 - Sources/Ghi chu';

// Renders markdown the way the .md editor does, for a note in `folder` (NOTE_FOLDER by default).
function renderNote(markdown, folder = NOTE_FOLDER) {
  return chatRender.mdToHtml(markdown, 'brain', { trinhSua: true, thuMuc: folder });
}

// Turns a /files/raw?path=... URL back into the vault path it asks for.
function vaultPathOf(url, stopChars) {
  const found = new RegExp('[?&]path=([^' + stopChars + ']*)').exec(url);
  return found ? decodeURIComponent(found[1]) : url;
}

// The vault path behind the first src="..." in the html, or null when there is no src.
function primaryPath(html) {
  const src = /src="([^"]*)"/.exec(html);
  if (!src) return null;
  return vaultPathOf(src[1].replace(/&amp;/g, '&'), '&"');
}

// The fallback locations listed in data-nt-thu, as vault paths.
function fallbackPaths(html) {
  const attr = /data-nt-thu="([^"]*)"/.exec(html);
  if (!attr) return [];
  return attr[1]
    .replace(/&amp;/g, '&')
    .split('|')
    .map((url) => vaultPathOf(url, '&'));
}

function checkImageBesideNote() {
  // The case from the report.
  const html = renderNote('![ảnh](anh.jpg)');
  const fallbacks = fallbackPaths(html);
  check(
    'ảnh cạnh note tìm theo THƯ MỤC CỦA NOTE trước',
    primaryPath(html) === NOTE_FOLDER + '/anh.jpg',
    primaryPath(html),
  );
  check(
    'vẫn còn đường lui về gốc brain (note cũ đang trỏ kiểu đó)',
    fallbacks.indexOf('anh.jpg') >= 0,
    fallbacks.join(', '),
  );
  check(
    'và đường lui vào attachments (nơi Naota cất ảnh nó sinh ra)',
    fallbacks.indexOf('attachments/anh.jpg') >= 0,
    fallbacks.join(', '),
  );
  check('có dựng ra thẻ <img> thật, không phải chữ trơ', /<img[^>]*class="chat-img"/.test(html));
}

function checkRelativeForms() {
  const subfolder = primaryPath(renderNote('![x](./hinh/a2.png)'));
  check(
    './hinh/a2.png tính theo thư mục note',
    subfolder === NOTE_FOLDER + '/hinh/a2.png',
    subfolder,
  );

  // ".." has to be collapsed here; the server refuses a path that still contains it.
  const parentHtml = renderNote('![x](../attachments/a3.png)');
  const parentPath = primaryPath(parentHtml);
  const parentFallbacks = fallbackPaths(parentHtml);
  check(
    '..  thu gọn thành đường dẫn thật',
    parentPath === '06 - Sources/attachments/a3.png',
    parentPath,
  );
  check(
    'không còn chuỗi ".." nào trong URL (server sẽ từ chối nó)',
    (parentPath || '').indexOf('..') < 0 && parentFallbacks.every((p) => p.indexOf('..') < 0),
    parentPath + ' | ' + parentFallbacks.join(', '),
  );

  // Obsidian-style embeds follow the same rule.
  const embedHtml = renderNote('![[anh4.png]]');
  check(
    '![[anh4.png]] cũng tìm cạnh note trước',
    primaryPath(embedHtml) === NOTE_FOLDER + '/anh4.png',
    primaryPath(embedHtml),
  );
  const embedFallbacks = fallbackPaths(embedHtml);
  check('và cũng có đủ chỗ dự phòng', embedFallbacks.length >= 2, embedFallbacks.join(', '));
}

function checkOutsideImagesUntouched() {
  const webHtml = renderNote('![web](https://vi.du/a.png)');
  check(
    'ảnh URL ngoài giữ nguyên',
    /src="https:\/\/vi\.du\/a\.png"/.test(webHtml),
    webHtml.slice(0, 120),
  );
  check('ảnh ngoài KHÔNG bị gắn chỗ dự phòng', !/data-nt-thu/.test(webHtml));
  const dataHtml = renderNote('![d](data:image/png;base64,iVBOR)');
  check('ảnh data: giữ nguyên', /src="data:image\/png/.test(dataHtml));
}

function checkOldCallersUnchanged() {
  const noFolder = primaryPath(renderNote('![x](anh.jpg)', ''));
  check(
    'không có thư mục thì vẫn phân giải theo gốc brain như trước',
    noFolder === 'anh.jpg',
    noFolder,
  );
  const twoArgs = primaryPath(chatRender.mdToHtml('![x](anh.jpg)', 'brain'));
  check('gọi mdToHtml kiểu cũ (2 tham số) không đổi hành vi', twoArgs === 'anh.jpg', twoArgs);

  // The folder of one render must not leak into the next one (a chat message, say).
  renderNote('![x](anh.jpg)');
  const nextRender = primaryPath(chatRender.mdToHtml('![x](anh.jpg)', 'brain'));
  check(
    'render xong thì trả thư mục về như cũ, không dính sang tin nhắn chat',
    nextRender === 'anh.jpg',
    nextRender,
  );
}

// A fake <img> with just what imgGone touches, wrapped in its .nt-img-link anchor.
function fakeImage(src, fallbackList) {
  const attrs = { src, 'data-nt-thu': fallbackList };
  return {
    attrs,
    parentNode: {
      tagName: 'A',
      className: 'nt-img-link',
      href: src,
      setAttribute(name, value) {
        if (name === 'href') this.href = value;
      },
    },
    getAttribute: (name) => (name in attrs ? attrs[name] : null),
    setAttribute(name, value) {
      attrs[name] = value;
    },
    removeAttribute(name) {
      delete attrs[name];
    },
    replaceWith() {
      attrs._dathay = true;
    },
  };
}

function checkFallbackChain() {
  // imgGone must move on to the next location before giving up.
  const image = fakeImage('/files/raw?path=A', '/files/raw?path=B|/files/raw?path=C');
  chatRender.imgGone(image);
  check(
    'hỏng lần 1 thì đổi sang chỗ thứ hai, KHÔNG hiện ô xám',
    image.attrs.src === '/files/raw?path=B' && !image.attrs._dathay,
    image.attrs.src,
  );
  check(
    'thẻ <a> bọc ngoài đi theo, bấm vào không mở URL vừa hỏng',
    image.parentNode.href === '/files/raw?path=B',
    image.parentNode.href,
  );
  check(
    'danh sách còn lại ngắn đi một',
    image.attrs['data-nt-thu'] === '/files/raw?path=C',
    image.attrs['data-nt-thu'],
  );
  chatRender.imgGone(image);
  check(
    'hỏng lần 2 thì sang chỗ cuối',
    image.attrs.src === '/files/raw?path=C' && !image.attrs._dathay,
    image.attrs.src,
  );
  check('hết chỗ thử thì bỏ thuộc tính đi', image.attrs['data-nt-thu'] === undefined);
}

// Naota has two quite different .md editors (see test_nut_chia_se_trinh_sua_dinh.js). If one of
// them forgets to pass the folder, images stay broken there while every check above is green.
function checkBothEditorsPassFolder() {
  const consoleSource = readDashboard('console.js');
  const editorSource = readDashboard('file-editor.js');
  const previewCalls = (source) => source.match(/mdToHtml\(ta\.value[^)]*\)/g) || [];
  const passFolder = (calls) => calls.length >= 2 && calls.every((c) => c.indexOf('thuMuc') >= 0);

  const consoleCalls = previewCalls(consoleSource);
  check(
    'trình sửa định (console.js) gọi mdToHtml ở cả 2 chỗ và chỗ nào cũng truyền thuMuc',
    passFolder(consoleCalls),
    consoleCalls.join('  ||  '),
  );
  const editorCalls = previewCalls(editorSource);
  check(
    'trình sửa modal (file-editor.js) cũng vậy',
    passFolder(editorCalls),
    editorCalls.join('  ||  '),
  );
  check(
    'console.js lấy thư mục từ đường dẫn file đang mở',
    /neThuMuc\s*=\s*rel\.includes\(['"]\/['"]\)/.test(consoleSource),
  );
  check(
    'file-editor.js lấy thư mục từ đường dẫn file đang mở',
    /folder\s*=\s*filePath\.indexOf\(['"]\/['"]\)/.test(editorSource) &&
      /thuMuc: folder/.test(editorSource),
  );
}

checkImageBesideNote();
checkRelativeForms();
checkOutsideImagesUntouched();
checkOldCallersUnchanged();
checkFallbackChain();
checkBothEditorsPassFolder();

console.log('');
if (failed.length) {
  console.log('FAILED: ' + failed.length);
  process.exit(1);
}
console.log('Tất cả đều xanh.');
