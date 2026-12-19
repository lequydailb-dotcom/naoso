/* Clicking an image in chat must OPEN A ZOOMED VIEW, not download the file.

       node tests/js/test_lightbox_anh.js

   The report: after asking the web chat for an image, clicking the result downloaded it instead of
   opening a zoomed view the way ChatGPT does; asked for a view action (the default) plus a download.

   Cause: imgHtml wrapped vault images in <a download href=...&dl=1>, so one click dropped the file on
   disk and the user had to open it to see it properly. Ironically .chat-img had carried
   cursor:zoom-in for a long time: the cursor promised zoom while the click downloaded.

   The behaviour was measured in the REAL app under Chromium (16 cases: click opens the lightbox and does
   NOT download, the Download button saves under the right name, clicking the image toggles fit/actual
   size, Esc and the dark backdrop close it, clicks on the toolbar do not close it by mistake, Ctrl+click
   still opens a new tab). CI only has node, so this test pins the contract: the generated HTML plus the
   logic and CSS pieces the browser depends on. */
const fs = require('fs');
const path = require('path');

global.currentBrainPath = () => 'brains/B';
const { mdToHtml } = require('../../dashboard/chat-render.js');

const readDashboard = (name) =>
  fs.readFileSync(path.join(__dirname, '../../dashboard', name), 'utf8');
const renderJs = readDashboard('chat-render.js');
const styleCss = readDashboard('style.css');
// UI text moved into the i18n dictionary, so grepping the .js for a literal no longer works. Each such
// check now needs both halves: the UI file asks for the RIGHT key, and vi.json gives that key the
// RIGHT sentence.
const viDictionary = JSON.parse(readDashboard('i18n/vi.json'));

const failed = [];
function check(label, passed, detail) {
  const note = detail && !passed ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

// Body of the first CSS rule whose selector is exactly `selector`, or '' if there is none.
function cssRule(selector) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const found = styleCss.match(new RegExp(escaped + '\\s*\\{[^}]*\\}'));
  return found ? found[0] : '';
}

// ---------- 1. vault image: a VIEW link, not a DOWNLOAD link ----------
const vaultImage = mdToHtml('![ảnh sản phẩm](attachments/a.png)');
check(
  'vault image wrapped in a.nt-img-link',
  /<a class="nt-img-link"/.test(vaultImage),
  vaultImage.slice(0, 90),
);
check(
  'CANARY: the image link has NO download attribute',
  !/<a[^>]*\sdownload[^>]*>\s*<img/.test(vaultImage),
  vaultImage,
);
check('CANARY: the image link has NO dl=1', !/dl=1/.test(vaultImage), vaultImage);
check(
  'CANARY: the file-download class is not used for images',
  !/nt-fdownload[^>]*>\s*<img/.test(vaultImage),
  vaultImage,
);
check(
  'vault path kept so the file name can be shown',
  /data-vault-path="attachments\/a\.png"/.test(vaultImage),
  vaultImage,
);
check(
  'href points straight at the image (Ctrl+click opens a tab)',
  /href="\/files\/raw\?brain=[^"]*path=attachments%2Fa\.png"/.test(vaultImage),
  vaultImage,
);
check('title hints at the behaviour', /title="Bấm để xem phóng to"/.test(vaultImage), vaultImage);

// ---------- 2. wikilink and external images use the lightbox too ----------
// The ask was that every image in chat should behave the same way.
check(
  '![[...]] image opens in the lightbox',
  /nt-img-link/.test(mdToHtml('![[attachments/b.png]]')),
);
const externalImage = mdToHtml('![x](https://e.com/a.png)');
check('external URL image opens in the lightbox', /nt-img-link/.test(externalImage), externalImage);
check(
  'external image gets no made-up data-vault-path',
  !/data-vault-path/.test(externalImage),
  externalImage,
);

// ---------- 3. files that are NOT images still download ----------
const pdfLink = mdToHtml('[Báo cáo.pdf](exports/bc.pdf)');
check(
  'CANARY: a plain file link STILL downloads',
  /nt-fdownload/.test(pdfLink) && /dl=1/.test(pdfLink),
  pdfLink,
);
check('a plain file link is not turned into an image link', !/nt-img-link/.test(pdfLink), pdfLink);

// ---------- 4. the lightbox does all three jobs: view, download, close ----------
check('lightbox open function exists', /const openOverlay = \(/.test(renderJs));
check('lightbox close function exists', /const closeOverlay = \(/.test(renderJs));
check(
  'Download button present',
  /data-lb="\$\{action\}"/.test(renderJs) &&
    /lightboxButton\('tai', 'crender\.lb_dl_title', 'download'\)/.test(renderJs) &&
    renderJs.includes('common.download') &&
    viDictionary['common.download'].includes('Tải về'),
);
check('open-in-new-tab button present', /lightboxButton\('tab', /.test(renderJs));
check('close button present', /lightboxButton\('dong', /.test(renderJs));
check(
  'Esc closes the lightbox',
  /overlay && event\.key === 'Escape'\) \{\s*event\.preventDefault\(\);\s*closeOverlay\(\);/.test(
    renderJs,
  ),
);
// Download must use the server's dl=1 route, which forces a download under the RIGHT file name
// (Vietnamese names included). A bare download attribute on a cross-origin link loses the name.
check('Download button goes through the server dl=1 route', /shownUrl \+ '&dl=1'/.test(renderJs));

// ---------- 5. two easy ways to break it ----------
// The file name comes from the user, so it must go through textContent; splicing it into innerHTML
// would let foreign HTML in.
check(
  'CANARY: the file name is set via textContent, not spliced into innerHTML',
  /querySelector\('\.nt-lb-ten'\)\.textContent = /.test(renderJs) &&
    !/nt-lb-ten">\$\{/.test(renderJs),
);
// Ctrl/Cmd/middle click belongs to the browser: open the original in a new tab like any link.
check(
  'CANARY: Ctrl/Cmd/Shift/middle click is NOT swallowed',
  /event\.ctrlKey \|\| event\.metaKey \|\| event\.shiftKey \|\| event\.altKey \|\| event\.button > 0/.test(
    renderJs,
  ) && /if \(!link \|\| !isPlainClick\(event\)\) return;/.test(renderJs),
);
// While composing a note, clicking an image means editing it, not viewing it.
check(
  'no lightbox while editing in the editor',
  /contenteditable="true"\], \.jvfe-modal, \.note-editor/.test(renderJs),
);
// The module must still load under node, so anything touching `window` sits inside the DOM guard.
check(
  'CANARY: window.NaotaLightbox is assigned INSIDE the DOM guard',
  renderJs.indexOf('window.NaotaLightbox') >
    renderJs.indexOf("if (typeof document !== 'undefined')"),
);

// ---------- 6. CSS ----------
const overlay = cssRule('.nt-lb');
const actualSizeImage = cssRule('.nt-lb.that .nt-lb-img');
check('full-screen overlay', /position:\s*fixed/.test(overlay) && /inset:\s*0/.test(overlay));
check('overlay sits above everything', /z-index:\s*[45]\d{3}/.test(overlay), overlay);
check(
  'image fits the screen by default',
  /max-width:\s*100%/.test(cssRule('.nt-lb-img')) &&
    /max-height:\s*100%/.test(cssRule('.nt-lb-img')),
);
check('actual-size mode exists', /max-width:\s*none/.test(actualSizeImage));
check(
  'actual size: a small image stays centred instead of hugging the left',
  /margin:\s*auto/.test(actualSizeImage),
  actualSizeImage,
);
check('page scroll is locked while viewing', /overflow:\s*hidden/.test(cssRule('body.nt-lb-open')));
check('image frame scrolls in actual-size mode', /overflow:\s*auto/.test(cssRule('.nt-lb-khung')));
check(
  'zoom-in cursor on chat images is now truthful',
  /cursor:\s*zoom-in/.test(cssRule('.chat-img')),
);

// ---------- 7. on a phone there must be a WAY OUT (a bug seen in a screenshot) ----------
// The overlay hugged inset:0, so on notched phones the system clock and battery bar covered the X
// button, and an edge swipe back was ignored by the overlay, leaving no exit at all. Both halves must
// be present for the trap to be gone.
check(
  'overlay leaves the top safe area (the X is not under the status bar)',
  /padding:\s*env\(safe-area-inset-top/.test(overlay),
  overlay,
);
check(
  'all four edges are padded (in landscape the notch moves to the side)',
  /safe-area-inset-right/.test(overlay) &&
    /safe-area-inset-bottom/.test(overlay) &&
    /safe-area-inset-left/.test(overlay),
  overlay,
);
check(
  'CANARY: the page still declares viewport-fit=cover; without it env() is 0 and the safe area is moot',
  /viewport-fit=cover/.test(readDashboard('index.html')),
);
check(
  'opening an image pushes a history step so Back has somewhere to go',
  /history\.pushState\(\{\s*jvlb/.test(renderJs),
  'không thấy pushState trong moLightbox',
);
check('popstate is handled so an edge swipe / Back closes the image', /popstate/.test(renderJs));
check(
  'popstate does NOT call back() again (the step just removed is our own)',
  /pushedHistory = false;[^]{0,200}closeOverlay\(\)/.test(renderJs),
  'thiếu cờ chặn back() kép',
);
check(
  'closing with X / Esc / backdrop also releases the history step (no pointless extra Back)',
  /if \(!pushedHistory\) return;\s*pushedHistory = false;[^]{0,60}history\.back\(\)/.test(renderJs),
  'closeOverlay không nhả bước lịch sử',
);
// Opening a second image while one is shown must KEEP the existing history step rather than going
// back and pushing again; otherwise a late popstate would close the image that was just opened.
check(
  'swapping one image for another leaves history alone',
  /const removeOverlay = \(/.test(renderJs) &&
    /const openOverlay = \([^)]*\) => \{\s*\n\s*removeOverlay\(\);/.test(renderJs),
  'openOverlay phải gọi removeOverlay, không gọi closeOverlay',
);

if (failed.length) {
  console.log('\nFAIL - test_lightbox_anh: ' + failed.length + ' lỗi: ' + failed.join(', '));
  process.exit(1);
}
console.log('\nOK - test_lightbox_anh: tất cả pass');
