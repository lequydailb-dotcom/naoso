/* An image pasted into the chat box must stay viewable afterwards, and say plainly when it has expired.

       node tests/js/test_anh_dinh_kem_trong_chat.js

   The report: an image sent to Naota for reading was not kept in the chat thread, and a pasted image
   could not be zoomed either.

   The user's bubble drew the image with `URL.createObjectURL(file)`, a URL that lives only in the open
   tab, and `clearAttachments()` revoked it RIGHT after sending. On top of that, history stored only
   `{name, kind}`, nothing to point back at. So a freshly sent image was already broken, a reload lost
   it for good leaving only the file name, and it could not be zoomed since it was a bare <img>, outside
   the `a.nt-img-link` the lightbox listens for.

   This file runs the real `attachHtml` taken from the source, because this kind of bug cannot be seen
   by reading: the old code "does show an image", and only checking where that image points reveals the
   problem. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readDashboard = (file) => fs.readFileSync(path.join(repoRoot, 'dashboard', file), 'utf8');
const appJs = readDashboard('app.js');
const styleCss = readDashboard('style.css');
const indexHtml = readDashboard('index.html');
const renderJs = readDashboard('chat-render.js');
const viDictionary = JSON.parse(readDashboard(path.join('i18n', 'vi.json')));

const failed = [];
function check(label, passed, detail) {
  const note = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

// ---------- lift the two HTML builders out of app.js and run them ----------
function topLevelFunction(name) {
  const start = appJs.indexOf('function ' + name + '(');
  if (start < 0) throw new Error('không thấy hàm ' + name + ' trong app.js');
  // app.js is consistently indented, so the first "}" alone in column 0 closes the function.
  return appJs.slice(start, appJs.indexOf('\n}\n', start) + 3);
}
const escapeHtml = (value) =>
  String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
const iconStub = (name) => '<svg data-ic="' + name + '"></svg>';
const translate = (key) => (viDictionary[key] === undefined ? key : viDictionary[key]);
const builders = new Function(
  'escapeHtml',
  'ic',
  't',
  topLevelFunction('attachmentsMarkup') +
    topLevelFunction('isImageExpired') +
    '\nreturn { attachHtml: attachmentsMarkup, anhHetHan: isImageExpired };',
)(escapeHtml, iconStub, translate);
const { attachHtml } = builders;

// ---------- 1. image WITH a server url: shown, and zoomable ----------
const servedImage = attachHtml([
  { name: 'anh.png', kind: 'image', url: '/upload/raw?name=anh.png' },
]);
check(
  'the image is drawn with an <img> tag',
  /<img [^>]*src="\/upload\/raw\?name=anh\.png"/.test(servedImage),
  servedImage,
);
check(
  'NO blob: URL any more (that dies right after sending)',
  !/blob:/.test(servedImage),
  servedImage,
);
check(
  'wrapped in a.nt-img-link -> same lightbox as every other image',
  /<a class="nt-img-link att-img"/.test(servedImage),
  servedImage,
);
check(
  'carries the real name for the lightbox (data-img-ten)',
  /data-img-ten="anh\.png"/.test(servedImage),
  servedImage,
);

// ---------- 2. image WITHOUT a url: a "can no longer be viewed" frame, not a broken box ----------
const goneImage = attachHtml([{ name: 'cu.png', kind: 'image' }]);
check(
  'an old message (name + kind only) builds NO empty <img>',
  !/<img/.test(goneImage),
  goneImage,
);
check('it builds an .att-mat frame instead', /class="att-mat"/.test(goneImage), goneImage);
check(
  'the frame says it can no longer be viewed',
  goneImage.indexOf(viDictionary['chat.att_gone']) !== -1,
  goneImage,
);
check(
  'the file name is kept so the user knows which image it was',
  /class="att-mat-ten">cu\.png</.test(goneImage),
  goneImage,
);
check(
  'and it does NOT fall into the file-tag branch (an image is not a plain attachment)',
  !/file-tag/.test(goneImage),
  goneImage,
);

// ---------- 3. ordinary files unchanged ----------
const pdfFile = attachHtml([{ name: 'bao-cao.pdf', kind: 'file', url: '/upload/raw?name=b.pdf' }]);
check('a non-image file is still a file-name tag', /class="file-tag"/.test(pdfFile), pdfFile);
check(
  'and is NOT turned into an <img> (a pdf in an <img> is a broken box)',
  !/<img/.test(pdfFile),
  pdfFile,
);
check('no attachments -> empty string', attachHtml([]) === '' && attachHtml(null) === '');

// ---------- 4. the file name is USER text, so it must be escaped ----------
const hostileGone = attachHtml([{ name: '"><img src=x onerror=alert(1)>', kind: 'image' }]);
// "onerror=alert(1)" may still appear in the output; it is plain display text by then. What must be
// gone are the angle brackets: no tag may sprout from a file name.
check(
  'HTML in the file name is escaped in the missing-image frame',
  !/<img src=x/.test(hostileGone),
  hostileGone,
);
const hostileServed = attachHtml([
  { name: '"><b>x</b>', kind: 'image', url: '/upload/raw?name=a.png' },
]);
check(
  'HTML in the file name is escaped on the image tag',
  !/<b>/.test(hostileServed),
  hostileServed,
);

// ---------- 5. contract with the rest of the dashboard ----------
check(
  'history stores the url too (without it a reload leaves the image nothing to point at)',
  /logTurn\(\s*'user',\s*note,\s*files\.map\(\(item\) => \(\{ name: item\.name, kind: item\.kind, url: item\.url/.test(
    appJs,
  ),
);
check('sendFile takes the url from the server', /attEntry\.url = upper\.url/.test(appJs));
check(
  'the bubble attaches the 404 image handler (patchBrokenImages)',
  /patchBrokenImages\(elem\)/.test(appJs),
);
check('the attachment bar thumbnail can be zoomed too', /nt-img-link chip-thumb/.test(appJs));
check(
  'the lightbox reads data-img-ten instead of guessing the name from the path',
  /getAttribute\('data-img-ten'\)/.test(renderJs),
);
check(
  "the lightbox's Download button also knows /upload/raw",
  /\(files\|upload\)\\\/raw/.test(renderJs),
  (renderJs.match(/link\.href = .*/) || [''])[0],
);
check('CSS styles the .att-mat frame', /\.msg-attach \.att-mat\b/.test(styleCss));
check('CSS gives attached images a zoom-in cursor', /\.att-img\s*\{[^}]*zoom-in/.test(styleCss));

// ---------- 6. new text is in the dictionary and survives a late dictionary ----------
for (const key of ['chat.att_zoom', 'chat.att_gone', 'chat.att_gone_hint']) {
  check(
    'vi.json has key ' + key,
    typeof viDictionary[key] === 'string' && viDictionary[key].length > 0,
  );
}
check(
  'the missing-image frame carries data-i18n so applyDom fixes it when the dictionary arrives late',
  /data-i18n="chat\.att_gone"/.test(goneImage),
  goneImage,
);
check(
  'so does the zoom tooltip',
  /data-i18n-title="chat\.att_zoom"/.test(servedImage),
  servedImage,
);
check(
  'index.html bumps app.js so the browser drops the old copy',
  /app\.js\?v=(9[89]|\d{3,})/.test(indexHtml),
  (indexHtml.match(/app\.js\?v=\d+/) || [])[0],
);

console.log();
if (failed.length) {
  console.log('FAIL ' + failed.length + ': ' + failed.join('; '));
  process.exit(1);
}
console.log('Tất cả xanh.');
