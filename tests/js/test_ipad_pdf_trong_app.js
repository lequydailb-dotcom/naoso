/* iPhone / iPad: tapping a PDF link in chat opens it INSIDE the app, with Close and
   Download buttons.

       node tests/js/test_ipad_pdf_trong_app.js

   Reported in the repo owner's video of 05/11/2026 (iPad, app added to the home screen):
   tapping the "Tải slide PDF" link put the PDF over the whole of Naota with no way back
   and no download button, so the app had to be killed. That link is
   <a download href="/files/raw?...&dl=1">. The old iOS interceptor opened it with
   window.open(..., "_blank"), and in this home-screen mode iOS does NOT show the Safari
   sheet with a Done button; it replaces the app instead. Links carrying target="_blank"
   (full URLs) skipped the interceptor and ended the same way.

   Verified for real in Chromium emulating an iPad (see the PR description): both link
   kinds open the viewer, the page address stays put, the Back button closes the viewer,
   and Download hands the right PDF to the share sheet.

   No em dash characters in this file. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const dashboardPath = (...parts) => path.join(repoRoot, 'dashboard', ...parts);
const readText = (filePath) => fs.readFileSync(filePath, 'utf8');
const readJson = (filePath) => JSON.parse(readText(filePath));

const failedChecks = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedChecks.push(label);
}

// chat-render.js looks at window.location while it loads.
global.window = { location: { href: 'https://naota.example/', origin: 'https://naota.example' } };
const chatRender = require(dashboardPath('chat-render.js'));
const chatRenderSource = readText(dashboardPath('chat-render.js'));
const fileEditorSource = readText(dashboardPath('file-editor.js'));

// Pull a one-tab-indented inner function out of file-editor.js ('' when absent).
const innerFunction = (pattern) => (fileEditorSource.match(pattern) || [''])[0];

// Part 1: the iOS interceptor sends PDFs to the in-app viewer, and does so BEFORE the
// target="_blank" bail-out and before any window.open call.
const interceptor = chatRenderSource.slice(
  chatRenderSource.indexOf('const appleDownload = (event) => {'),
  chatRenderSource.indexOf('const taskBoxClicked'),
);
const pdfBranchAt = interceptor.indexOf('pdfViewer(viewUrl, fileName)');
check(
  'PDF goes to the in-app viewer',
  pdfBranchAt > 0 && /NaotaFileEditor\.openPdf/.test(interceptor),
);
check(
  'PDF branch runs BEFORE target=_blank links are skipped',
  pdfBranchAt > 0 && pdfBranchAt < interceptor.indexOf("if (link.target === '_blank') return;"),
);
check('PDF branch runs BEFORE window.open', pdfBranchAt < interceptor.lastIndexOf('window.open('));
check(
  'PDF branch blocks the browser navigation',
  /event\.preventDefault\(\);\s*event\.stopPropagation\(\);\s*pdfViewer\(viewUrl, fileName\);/.test(
    interceptor,
  ),
);
check(
  'viewer gets the URL without dl=1 (show the PDF, do not force a download)',
  interceptor.indexOf('var viewUrl = url.replace(/([?&])dl=1') < pdfBranchAt,
);

// Part 2: the PDF viewer itself.
const renderPdfBody = innerFunction(/function renderPdf\([\s\S]*?\n\t\}/);
check(
  'iOS: Download opens the share sheet, not a new-tab link',
  /laIOS\(\)\s*\?\s*\[taiVeIOS\(pdfUrl, fileName\)\]/.test(renderPdfBody),
);
check(
  'other devices keep the open-in-tab and download links',
  /:\s*\[openLinkUrl\(pdfUrl\), dlLinkUrl\(pdfUrl, fileName\)\]/.test(renderPdfBody),
);
check(
  'viewer has a Close button',
  /tools\.push\(closeBtn\(\)\)/.test(renderPdfBody) &&
    /addActions\.apply\(null, tools\)/.test(renderPdfBody),
);

const iosDownloadBody = innerFunction(/function taiVeIOS\([\s\S]*?\n\t\}/);
const iosDownloadRules = [
  [
    'PDF is prefetched into a File as soon as the viewer opens',
    [/fetch\(pdfUrl, \{ credentials: ['"]same-origin['"] \}\)/, /new File\(\[blob\], fileName/],
  ],
  [
    'tapping Download opens the share sheet at once when the file is ready',
    [/if \(readyFile && navigator\.share\) \{\s*chiaSe\(readyFile\);\s*return;\s*\}/],
  ],
  [
    'dismissing the share sheet ends there, nothing else opens',
    [/reason === ['"]AbortError['"]\) return;/],
  ],
  [
    'iOS blocking a stale tap asks the user to tap again',
    [/NotAllowedError/, /fedit\.dl_tap_again/],
  ],
];
for (const [label, patterns] of iosDownloadRules) {
  check(
    label,
    patterns.every((pattern) => pattern.test(iosDownloadBody)),
  );
}

const openPdfBody = innerFunction(/function openPdf\([\s\S]*?\n\t\}/);
check(
  'openPdf reuses the shared modal (the device Back button closes it)',
  /moModal\(title\)/.test(openPdfBody) && /history\.pushState\(\{ jvfe: 1 \}/.test(fileEditorSource),
);
check(
  'openPdf is exported for chat-render.js',
  /NaotaFileEditor = \{ open: open, close: close, openPdf: openPdf \}/.test(fileEditorSource),
);

const viStrings = readJson(dashboardPath('i18n/vi.json'));
const enStrings = readJson(dashboardPath('i18n/en.json'));
check(
  'the tap-again message exists in both languages',
  !!viStrings['fedit.dl_tap_again'] && !!enStrings['fedit.dl_tap_again'],
);

// Part 3: bold text inside a link label.
const boldLinkHtml = chatRender.mdToHtml(
  'Đây anh ạ: [**Tải slide PDF**](/files/raw?brain=b&path=exports/a.pdf).',
);
check(
  'link [**text**](...) renders bold with no stray asterisks',
  /<strong>Tải slide PDF<\/strong><\/a>/.test(boldLinkHtml) && boldLinkHtml.indexOf('**') < 0,
);
const loneStarHtml = chatRender.mdToHtml('[a*b](https://x.com)');
check('a single asterisk inside a link is kept as is', />a\*b<\/a>/.test(loneStarHtml));

console.log(failedChecks.length ? '\nFAIL: ' + failedChecks.join(', ') : '\nAll OK');
process.exit(failedChecks.length ? 1 : 0);
