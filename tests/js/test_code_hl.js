/* Checks for the syntax colouring layer of the code editor (dashboard/code-hl.js).
   Run with:  node tests/js/test_code_hl.js

   What matters most is not how pretty the colours are. The coloured layer sits exactly under
   the textarea, so stripping the tags from the output must give back the input byte for byte.
   One swallowed, added or changed character shifts every later line: the caret and the
   colours drift apart. Nothing throws when that happens, so only this file can catch it. */
'use strict';

const fs = require('fs');
const path = require('path');

// A window object makes the module publish window.NaotaCodeHL; module.exports still works.
global.window = {};
const CodeHL = require('../../dashboard/code-hl.js');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// Turn coloured output back into plain text: drop the spans, decode the three entities.
function plainText(html) {
  return String(html)
    .replace(/<span class="tok-[a-z]">/g, '')
    .replace(/<\/span>/g, '')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&amp;/g, '&');
}
function expectLossless(label, source, lang) {
  check(label, plainText(CodeHL.highlight(source, lang)) === source);
}
function contains(haystack, needle) {
  return haystack.indexOf(needle) >= 0;
}

// --- language picked from the file extension -------------------------------------------------
const EXTENSION_CASES = [
  ['an .html page is html', 'bao-cao/trang.html', 'html'],
  ['.htm counts as html too', 'a.htm', 'html'],
  ['svg is read as xml (extension case ignored)', 'icon.SVG', 'xml'],
  ['.css is css', 'style.css', 'css'],
  ['.json is json', 'data.json', 'json'],
  ['.py is py', 'tool.py', 'py'],
  [
    'markdown gets no colours (the WYSIWYG editor inserts text, the layer would drift)',
    'ghi-chu.md',
    '',
  ],
  ['.txt gets no colours', 'a.txt', ''],
  ['a file with no extension gets no colours', 'Makefile', ''],
  ['an empty path does not crash', '', ''],
  ['an unknown extension falls back to the empty string', 'a.khongbietlagi', ''],
];
for (const [label, filePath, expected] of EXTENSION_CASES) {
  check(label, CodeHL.langFromPath(filePath) === expected);
}

// --- HTML ------------------------------------------------------------------------------------
const htmlSample = [
  '<!DOCTYPE html>',
  '<!-- ghi chu <b>khong phai the</b> -->',
  '<div class="hop" data-id=\'7\' hidden>',
  '  <img src="a.png" alt="a > b">',
  '  Chu thuong &amp; ky tu dac biet < >',
  '</div>',
  '<style>.a{color:#fff;margin:4px}/* xong */</style>',
  '<script>var x = 1;<\/script>',
].join('\n');
const htmlColoured = CodeHL.highlight(htmlSample, 'html');

const HTML_FRAGMENTS = [
  ['an opening tag name is tok-t', '<span class="tok-t">&lt;div</span>'],
  ['a closing tag name is tok-t as well', '<span class="tok-t">&lt;/div</span>'],
  ['an attribute name is tok-a', '<span class="tok-a">class</span>'],
  ['a double-quoted value is tok-s', '<span class="tok-s">"hop"</span>'],
  ['a single-quoted value is tok-s', '<span class="tok-s">\'7\'</span>'],
  ['a bare attribute without a value is still tok-a', '<span class="tok-a">hidden</span>'],
];
for (const [label, fragment] of HTML_FRAGMENTS) check(label, contains(htmlColoured, fragment));
check('an HTML comment is tok-c', /<span class="tok-c">&lt;!-- ghi chu/.test(htmlColoured));
check(
  'the DOCTYPE line is tok-k',
  /<span class="tok-k">&lt;!DOCTYPE html&gt;<\/span>/.test(htmlColoured),
);
check(
  'a > inside a quoted value does not end the tag early',
  contains(htmlColoured, '<span class="tok-s">"a &gt; b"</span>'),
);
check(
  'the body of <style> follows CSS rules',
  contains(htmlColoured, '<span class="tok-a">color</span>'),
);
check(
  'a comment inside <style> stays a comment',
  contains(htmlColoured, '<span class="tok-c">/* xong */</span>'),
);
check(
  'plain text between tags is left unwrapped',
  contains(htmlColoured, 'Chu thuong &amp;amp; ky tu dac biet &lt; &gt;'),
);
expectLossless('HTML sample survives the round trip unchanged', htmlSample, 'html');

// Awkward input: a tag still being typed, a lone <, self-closing tags, an unclosed <style>.
const AWKWARD_HTML = [
  ['HTML with a tag half typed', '<div class="a'],
  ['HTML with a lone < inside text', '1 < 2 va 3 > 2'],
  ['HTML with self-closing tags', '<br/><input type="text" />'],
  ['HTML with an unclosed <style>', '<style>.a{color:red}'],
  ['empty HTML', ''],
];
for (const [label, source] of AWKWARD_HTML) expectLossless(label, source, 'html');
check('empty HTML gives an empty string', CodeHL.highlight('', 'html') === '');

// --- the body of <script> is handed to the shared highlighter -------------------------------
const scriptOnly = '<script>var x=1;<\/script>';
global.window.NaotaHighlight = (code) => '[[JS:' + code + ']]';
check(
  'the <script> body goes through the shared highlighter',
  contains(CodeHL.highlight(scriptOnly, 'html'), '[[JS:var x=1;]]'),
);
global.window.NaotaHighlight = () => {
  throw new Error('hong');
};
check(
  'a throwing shared highlighter does not break the whole file',
  contains(CodeHL.highlight(scriptOnly, 'html'), 'var x=1;'),
);
delete global.window.NaotaHighlight;

// --- CSS -------------------------------------------------------------------------------------
const cssSample =
  '.hop, #id { color: #ff8800; margin: 12px 0; }\n/* chu thich */\n@media (max-width:700px){ .a{display:none} }';
const cssColoured = CodeHL.highlight(cssSample, 'css');
const CSS_FRAGMENTS = [
  ['a CSS property is tok-a', '<span class="tok-a">color</span>'],
  ['a hex colour is tok-n', '<span class="tok-n">#ff8800</span>'],
  ['a number with a unit is tok-n', '<span class="tok-n">12px</span>'],
  ['@media is tok-k', '<span class="tok-k">@media</span>'],
  ['a CSS comment is tok-c', '<span class="tok-c">/* chu thich */</span>'],
];
for (const [label, fragment] of CSS_FRAGMENTS) check(label, contains(cssColoured, fragment));
check(
  'a negative number is still tok-n',
  contains(CodeHL.highlight('a{margin:-4px}', 'css'), '<span class="tok-n">-4px</span>'),
);
// Only the value 0 should be a number; the digits in h1 and .col-12 are part of names.
const namesWithDigits = CodeHL.highlight('h1,.col-12{top:0}', 'css');
check(
  'digits inside names are not coloured (h1, .col-12)',
  namesWithDigits.indexOf('class="tok-n"') === namesWithDigits.lastIndexOf('class="tok-n"'),
);
expectLossless('CSS sample survives the round trip unchanged', cssSample, 'css');
expectLossless('negative CSS numbers survive the round trip', 'a{margin:-4px;left:-.5em}', 'css');

// --- JSON ------------------------------------------------------------------------------------
const jsonSample = '{\n  "ten": "Naota",\n  "so": -12.5,\n  "bat": true,\n  "trong": null\n}';
const jsonColoured = CodeHL.highlight(jsonSample, 'json');
check('a JSON key is tok-a', contains(jsonColoured, '<span class="tok-a">"ten"</span>'));
check('a JSON string value is tok-s', contains(jsonColoured, '<span class="tok-s">"Naota"</span>'));
check('a negative decimal is tok-n', contains(jsonColoured, '<span class="tok-n">-12.5</span>'));
check(
  'true and null are tok-k',
  contains(jsonColoured, '<span class="tok-k">true</span>') &&
    contains(jsonColoured, '<span class="tok-k">null</span>'),
);
expectLossless('JSON sample survives the round trip unchanged', jsonSample, 'json');

// --- safety ----------------------------------------------------------------------------------
check(
  'angle brackets in text are escaped (no tag can be injected)',
  CodeHL.highlight('<p>a<script>alert(1)<\/script>', 'xml').indexOf('<script>alert') < 0,
);
check(
  'an unknown language goes to the shared highlighter without crashing',
  typeof CodeHL.highlight('abc', 'khonghieu') === 'string',
);
check('null code does not crash', CodeHL.highlight(null, 'html') === '');

// --- wiring ----------------------------------------------------------------------------------
// Colouring only works when the page loads the script, the shared highlighter exists and both
// editors call attach. Each of these fails silently (the editors swallow errors in try/catch),
// so a missing piece just means no colours and nobody notices.
const repoRoot = path.join(__dirname, '..', '..');
const readRepoFile = (relPath) => fs.readFileSync(path.join(repoRoot, relPath), 'utf8');

const indexPage = readRepoFile('dashboard/index.html');
check('index.html loads code-hl.js', /<script src="\/static\/code-hl\.js\?v=/.test(indexPage));
check(
  'code-hl.js loads AFTER chat-render.js (it needs window.NaotaHighlight)',
  indexPage.indexOf('/static/code-hl.js') > indexPage.indexOf('/static/chat-render.js'),
);
check(
  'chat-render.js exposes window.NaotaHighlight',
  /window\.NaotaHighlight\s*=/.test(readRepoFile('dashboard/chat-render.js')),
);
const fileEditorJs = readRepoFile('dashboard/file-editor.js');
check(
  'the pinned editor (console.js) calls attach',
  /NaotaCodeHL\.attach\(/.test(readRepoFile('dashboard/console.js')),
);
check(
  'the centre editor (file-editor.js) calls attach',
  /NaotaCodeHL\.attach\(/.test(fileEditorJs),
);
check('the centre editor has an Open in new tab button', /function openLink\(/.test(fileEditorJs));

const stylesheet = readRepoFile('dashboard/style.css');
const countOf = (pattern) => (stylesheet.match(pattern) || []).length;
check('style.css has the .jvhl overlay', contains(stylesheet, '.jvhl-view, .jvhl .jvhl-ta'));
check(
  'style.css reserves scrollbar room on both layers',
  /scrollbar-gutter:\s*stable/.test(stylesheet),
);
check(
  'style.css defines tag and attribute colours for both themes',
  countOf(/--tok-t:/g) >= 2 && countOf(/--tok-a:/g) >= 2,
);
check(
  'the textarea text is TRANSPARENT so the colour layer shows through',
  /\.jvhl-ta \{[^}]*color: transparent/.test(stylesheet),
);

console.log();
if (failed.length) {
  console.log(failed.length + ' loi: ' + failed.join(', '));
  process.exit(1);
}
console.log('Tat ca OK');
