/* Images inside a note: paste, drop or pick a file, shrink it, store it under images/, embed it
   as ![[..]], and resize it with the drag grip.

       node tests/js/test_note_images.js

   Each of these five can break without any visible error, which is why they are pinned here:

     1. Target folder. attachments/ is a cache to media_gc, which by default clears anything older
        than 30 days, so the note would show a grey "image is gone" box a month later. Note
        images therefore go to images/, where the sweeper never looks. The server half of this
        rule is tests/python/test_note_images.py.
     2. The file name uses LOCAL time. A UTC name would label a Vietnamese evening image with
        the wrong day.
     3. Compression that grows the file. An already tight PNG can get bigger after re-encoding;
        in that case the original wins, or the feature meant to save space wastes it.
     4. Saving back to markdown. Without data-vault-path on <img> the turndown rule "wikiimg"
        is skipped, and each save rewrites ![[a.png]] as ![a.png](/files/raw?brain=...), with
        the brain name stuck in the note.
     5. The author's syntax survives: ![](..) must stay ![](..) after a save, not become ![[..]]. */
const fs = require('fs');
const path = require('path');
const vm = require('node:vm');
const NI = require('../../dashboard/note-images.js');
const R = require('../../dashboard/chat-render.js');
const EC = require('../../dashboard/editor-cmds.js');

const ROOT = path.join(__dirname, '..', '..');
const dashboardFile = (rel) => fs.readFileSync(path.join(ROOT, 'dashboard', rel), 'utf8');
const SRC = dashboardFile('note-images.js');
const CONSOLE_SRC = dashboardFile('console.js');
const INDEX_HTML = dashboardFile('index.html');
const STYLE_CSS = dashboardFile('style.css');
const VI = JSON.parse(dashboardFile('i18n/vi.json'));
const EN = JSON.parse(dashboardFile('i18n/en.json'));

const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}

const sameJson = (actual, expected) => JSON.stringify(actual) === JSON.stringify(expected);

/* Index just past the `}` that closes the `{` found at `openAt`, or the text length if unbalanced. */
function closingBraceEnd(text, openAt) {
  let depth = 0;
  let at = openAt;
  while (at < text.length) {
    const ch = text[at];
    if (ch === '{') depth += 1;
    else if (ch === '}') {
      depth -= 1;
      if (depth === 0) break;
    }
    at += 1;
  }
  return at + 1;
}

function fileNames() {
  const sample = new Date(2026, 8, 11, 15, 4, 22); // 15:04:22 on 2026-09-11, local clock
  check(
    'image name follows yyyy-mm-dd-hh-mm-ss',
    NI.timestampName(sample, '.webp') === '2026-09-11-15-04-22.webp',
  );
  const earlyMorning = new Date(2026, 0, 2, 3, 4, 5);
  check(
    'single digits are zero-padded',
    NI.timestampName(earlyMorning, '.png') === '2026-01-02-03-04-05.png',
  );
  // With UTC an evening photo taken in Vietnam (UTC+7) would carry tomorrow's date.
  check('CANARY: uses LOCAL time, not UTC', !/toISOString|getUTC/.test(SRC));
  check(
    'image name has no odd characters',
    /^[\d-]+\.webp$/.test(NI.timestampName(sample, '.webp')),
  );
}

function typesAndExtensions() {
  check(
    'extension from MIME',
    NI.extForType('image/webp') === '.webp' && NI.extForType('image/jpeg') === '.jpg',
  );
  check('MIME with a charset still reads', NI.extForType('image/png; charset=binary') === '.png');
  // Some clipboards hand over an empty type; fall back on the file name so a pasted .jpg is not
  // saved as .png.
  check('empty MIME infers from the file name', NI.extForType('', 'screenshot.JPG') === '.jpg');
  check('nothing known defaults to .png', NI.extForType('', '') === '.png');
  // When the type is unknown, the name's extension is only trusted if we would store that kind.
  check(
    'CANARY: unknown MIME does not take an unchecked extension from the name',
    NI.extForType('', 'a.html') === '.png' &&
      NI.extForType('application/octet-stream', 'x.exe') === '.png',
  );
  check(
    'unknown MIME with a storable name extension keeps it',
    NI.extForType('', 'a.avif') === '.avif',
  );
  check(
    'original stored as-is only with a storable extension',
    NI.storableExt('', 'a.JPG') === '.jpg' && NI.storableExt('image/png', '') === '.png',
  );
  check(
    'CANARY: HEIC, TIFF and unknown types are never uploaded as-is',
    NI.storableExt('image/heic', 'a.heic') === null &&
      NI.storableExt('image/tiff', 'a.tiff') === null &&
      NI.storableExt('', 'blob') === null,
  );
  const reportsUnsupported = /if \(packed\.unsupported\) return refuse\('nimg\.unsupported'\);/;
  check(
    'decode failure uploads the original only when storable, else reports unsupported',
    /if \(!storedExt\) return \{ unsupported: true \};\s*return keepOriginal;/.test(SRC) &&
      reportsUnsupported.test(SRC) &&
      /function refuse\(key\) \{\s*flash\(tw\(key\), 'err'\);\s*return false;/.test(SRC),
  );
  check(
    'a non-storable original always goes up re-encoded',
    /if \(storedExt && pickSmaller\(/.test(SRC),
  );
  check('detects an image by MIME', NI.isImage('image/png', '') === true);
  check('detects an image by name when MIME is empty', NI.isImage('', 'x.webp') === true);
  check('a .pdf file is not an image', NI.isImage('application/pdf', 'a.pdf') === false);
}

function compression() {
  check(
    'a large image shrinks to a 1920 edge',
    sameJson(NI.fitBox(4000, 3000, 1920), { w: 1920, h: 1440, resized: true }),
  );
  check(
    'a portrait image follows the LONG edge too',
    sameJson(NI.fitBox(1000, 4000, 1920), { w: 480, h: 1920, resized: true }),
  );
  check(
    'CANARY: a small image is NOT upscaled',
    sameJson(NI.fitBox(300, 200, 1920), { w: 300, h: 200, resized: false }),
  );
  check('exactly at the cap stays unchanged', NI.fitBox(1920, 100, 1920).resized === false);
  check('zero dimensions do not break', NI.fitBox(0, 0, 1920).w === 1);

  check(
    'lighter when compressed: take the compressed one',
    NI.pickSmaller(900000, 200000, false) === 'compressed',
  );
  check(
    'CANARY: HEAVIER when compressed: keep the original',
    NI.pickSmaller(3000, 5200, false) === 'original',
  );
  // After a downscale the compressed copy wins even with more bytes: a 4000px original in a note
  // is resolution no one needs.
  check(
    'shrunk box still takes the compressed one',
    NI.pickSmaller(3000, 5200, true) === 'compressed',
  );
  check(
    'compression failed (no blob): keep the original',
    NI.pickSmaller(3000, 0, true) === 'original',
  );
  check(
    'gif kept as-is, not through the canvas (would lose animation)',
    NI.skipCompress('image/gif', 'a.gif') === true,
  );
  // SVG may contain script and notes show images inline, so it is never accepted.
  check('SVG is not treated as an image (by MIME)', NI.isImage('image/svg+xml', 'a.svg') === false);
  check('SVG is not treated as an image (by name, empty MIME)', NI.isImage('', 'a.svg') === false);
  check('SVG has no stored extension', NI.extForType('image/svg+xml', '') !== '.svg');
  check('png gets compressed', NI.skipCompress('image/png', 'a.png') === false);
}

function resizeGrip() {
  check('dragging right widens', NI.dragWidth(300, 120, 900) === 420);
  check('dragging left narrows', NI.dragWidth(300, -100, 900) === 200);
  check(
    'CANARY: never narrower than 40px (a speck nobody can grab again)',
    NI.dragWidth(300, -9999, 900) === 40,
  );
  check('never wider than the editor', NI.dragWidth(300, 9999, 900) === 900);
  check(
    'an abnormally narrow editor still leaves a usable cap',
    NI.dragWidth(300, 9999, 10) === 80,
  );
}

/* First <img> tag the markdown renderer emits for `markdown`, or ''. */
const renderedImg = (markdown) => (R.mdToHtml(markdown).match(/<img[^>]*>/) || [''])[0];

function sizeSyntax() {
  // Obsidian writes a width (or width x height) after a pipe: ![[a.png|300]].
  check('|300 is a size', sameJson(R.imageSize('300'), { w: 300, h: 0 }));
  check('|300x200 is a two-dimension size', sameJson(R.imageSize('300x200'), { w: 300, h: 200 }));
  check('text is alt text, not a size', sameJson(R.imageSize('ảnh bìa'), { alias: 'ảnh bìa' }));
  check('empty means nothing', R.imageSize('') === null && R.imageSize(null) === null);

  const sized = renderedImg('![[images/a.webp|320]]');
  const plainWiki = renderedImg('![[images/a.webp]]');
  check('![[a|320]] renders a 320-wide image', /style="width:320px"/.test(sized));
  check('the size is kept in data-img-size for saving back', /data-img-size="320"/.test(sized));
  check('no size means no style', !/style=/.test(plainWiki));
  check(
    'CANARY: the img tag carries data-vault-path (without it the save round trip breaks)',
    /data-vault-path="images\/a\.webp"/.test(plainWiki),
  );
  check('an image written as ![[..]] is marked data-img-wiki', /data-img-wiki="1"/.test(plainWiki));
  check(
    'CANARY: an image written as ![](..) is NOT marked wiki',
    !/data-img-wiki/.test(renderedImg('![anh](images/a.webp)')),
  );
  check(
    'an external URL image gets no data-vault-path',
    !/data-vault-path/.test(renderedImg('![x](https://e.com/a.png)')),
  );
}

/* The body of `replacement:` in the console.js turndown rule `ruleName`, as a callable function.
   Running it (rather than pattern-matching its text) shows what actually lands on disk. */
function turndownReplacement(ruleName) {
  const ruleAt = CONSOLE_SRC.search(new RegExp('_td\\.addRule\\([\'"]' + ruleName + '[\'"]'));
  if (ruleAt < 0) return null;
  const replacementAt = CONSOLE_SRC.indexOf('replacement:', ruleAt);
  const arrowAt = CONSOLE_SRC.indexOf('=>', replacementAt);
  // The parameter list as written (its names are used inside the body).
  const params = CONSOLE_SRC.slice(replacementAt + 'replacement:'.length, arrowAt).trim();
  const bodyStart = CONSOLE_SRC.indexOf('{', arrowAt);
  const body = CONSOLE_SRC.slice(bodyStart, closingBraceEnd(CONSOLE_SRC, bodyStart));
  return eval('(function ' + (params.startsWith('(') ? params : '(' + params + ')') + ' ' + body + ')');
}

/* A DOM node stand-in that only answers getAttribute. */
const imgNode = (attrs) => ({
  getAttribute: (name) => (Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null),
});

function saveRoundTrip() {
  const toMarkdown = turndownReplacement('wikiimg');
  check('extracted the image save function', typeof toMarkdown === 'function');
  const save = (attrs) => toMarkdown('', imgNode(attrs));
  const wiki = { 'data-vault-path': 'images/a.webp', 'data-img-wiki': '1' };

  check('![[a]] saves back as ![[a]]', save(wiki) === '![[images/a.webp]]');
  check(
    'a resized image saves as ![[a|320]]',
    save({ ...wiki, 'data-img-size': '320' }) === '![[images/a.webp|320]]',
  );
  check(
    'alt text survives after |',
    save({ ...wiki, 'data-img-alias': 'ảnh bìa' }) === '![[images/a.webp|ảnh bìa]]',
  );
  check(
    'CANARY: ![](..) saves back STILL as ![](..), the syntax does not change on its own',
    save({ 'data-vault-path': 'images/a.webp', alt: 'anh' }) === '![anh](images/a.webp)',
  );
  // In a markdown link target a space ends the URL, so ![](..) stores it as %20 and the renderer
  // turns it back (checked just below). ![[..]] has no such limit and keeps the space.
  check(
    'CANARY: ![](..) with a space in the path saves it as %20',
    save({ 'data-vault-path': 'images/my pic.webp', alt: 'a' }) === '![a](images/my%20pic.webp)',
  );
  check(
    '![[..]] keeps the space as typed',
    save({ 'data-vault-path': 'images/my pic.webp', 'data-img-wiki': '1' }) ===
      '![[images/my pic.webp]]',
  );
  check(
    'the %20 path renders back to the same vault path',
    /data-vault-path="images\/my pic\.webp"/.test(renderedImg('![a](images/my%20pic.webp)')),
  );
  // ![](..) cannot hold a size. A resize must move the image to ![[..|size]], otherwise the
  // user's resize would vanish on save.
  check(
    'a resized ![](..) switches to ![[..|size]] to keep the size',
    save({ 'data-vault-path': 'images/a.webp', alt: 'anh', 'data-img-size': '500' }) ===
      '![[images/a.webp|500]]',
  );
}

function appWiring() {
  check(
    'images are saved into the images folder (NOT attachments)',
    /form\.append\('folder', 'images'\)/.test(SRC) && !/['"]folder['"], ['"]attachments['"]/.test(SRC),
  );
  check('explains why attachments is not used', /media_gc/.test(SRC));
  check('paste (Ctrl+V) is handled', /addEventListener\(\s*'paste'/.test(SRC));
  check(
    'dropping files is handled',
    /addEventListener\(\s*'drop'/.test(SRC) && /addEventListener\(\s*'dragover'/.test(SRC),
  );
  check(
    'pasting TEXT is not hijacked (only blocked when there is an image)',
    /if \(!images\.length\) return;[\s\S]{0,80}event\.preventDefault\(\)/.test(SRC),
  );
  check('reads clipboardData.items too (Firefox returns empty files)', /data\.items/.test(SRC));
  check('several images at once run IN SEQUENCE', /reduce\(/.test(SRC));
  check('an oversized image is refused before compressing', /MAX_MB \* 1024 \* 1024/.test(SRC));
  check(
    'after inserting, an input event fires so autosave runs',
    /dispatchEvent\(new Event\('input', \{ bubbles: true \}\)\)/.test(SRC),
  );
  // contextFor only exists in a browser, so under node it must be missing from the module.
  check(
    'SHARES the editor lookup of editor-cmds, no second copy',
    /EC\.contextFor/.test(SRC) && typeof EC.contextFor === 'undefined',
  );
  check('the grip follows page scrolling', /addEventListener\(\s*'scroll'/.test(SRC));
  check(
    'double-clicking the grip restores the original size',
    /dblclick/.test(SRC) && /removeAttribute\('data-img-size'\)/.test(SRC),
  );
  check('does NOT use the em dash character', !SRC.includes('\u2014'));
}

/* First number captured by `pattern` in `text`, or -1. */
function zIndexIn(pattern, text) {
  const found = pattern.exec(text);
  return found ? Number(found[1]) : -1;
}

function layering() {
  // The grip and the status toast hang off <body>, so they need a higher z-index than both the
  // full-screen editor (.ne-full) and the file-editor modal (.jvfe-modal) to stay visible.
  const modal = zIndexIn(/\.jvfe-modal\{[^}]*z-index:(\d+)/, dashboardFile('file-editor.js'));
  const fullScreen = zIndexIn(/\.note-editor\.ne-full \{[^}]*z-index: (\d+)/, STYLE_CSS);
  const grip = zIndexIn(/\.ni-grip \{[^}]*z-index: (\d+)/, STYLE_CSS);
  const toast = zIndexIn(/\.ni-status \{[^}]*z-index: (\d+)/, STYLE_CSS);
  check(
    'found the z-index of the full-screen editor and the file-editor modal',
    modal > 0 && fullScreen > 0,
  );
  check(
    'CANARY: resize grip sits above the full-screen editor and the file-editor modal',
    grip > modal && grip > fullScreen,
  );
  check(
    'CANARY: status toast sits above the full-screen editor and the file-editor modal',
    toast > modal && toast > fullScreen,
  );
  check('status toast text is 16px', /\.ni-status \{[^}]*font-size: 16px/.test(STYLE_CSS));
}

/* Source of the function that starts at `header`, through its closing brace. */
function functionSource(text, header) {
  const startAt = text.indexOf(header);
  if (startAt < 0) return null;
  return text.slice(startAt, closingBraceEnd(text, text.indexOf('{', startAt)));
}

const fakeTextarea = (connected) => ({
  isConnected: connected,
  value: 'abc',
  selectionStart: 3,
  selectionEnd: 3,
  focus() {},
  setSelectionRange() {},
  dispatchEvent() {},
});

function lateInsert() {
  // placeLink() fires when the upload is done. If the user closed the note or opened another
  // one meanwhile, the old editor is detached and must receive nothing. The real code runs here.
  const insertSource = functionSource(SRC, 'function placeLink(ctx, path)');
  check('found the insert function', !!insertSource);
  const insertLink = vm.runInNewContext('(' + insertSource + ')', {
    document: { execCommand: () => false },
    Event: function () {},
    window: { getSelection: () => null },
    embedMarkup: () => '<img src="x">',
  });
  const sourceMode = (textarea) => ({ mode: () => 'source', ta: textarea, wys: null });

  const closedEditor = fakeTextarea(false);
  check(
    'CANARY: detached editor (note closed during upload) gets nothing and reports failure',
    insertLink(sourceMode(closedEditor), 'images/a.webp') === false && closedEditor.value === 'abc',
  );
  const detachedPane = {
    isConnected: false,
    focus() {},
    contains: () => false,
    dispatchEvent() {},
  };
  check(
    'CANARY: detached render pane gets nothing either',
    insertLink({ mode: () => 'wys', ta: null, wys: detachedPane }, 'images/a.webp') === false,
  );
  const openEditor = fakeTextarea(true);
  check(
    'a live source editor still gets the link',
    insertLink(sourceMode(openEditor), 'images/a.webp') === true &&
      openEditor.value === 'abc![[images/a.webp]]',
  );
}

const NOTE_IMAGE_KEYS = [
  'ecmd.image',
  'nimg.working',
  'nimg.done',
  'nimg.too_large',
  'nimg.failed',
  'nimg.upload_failed',
  'nimg.no_place',
  'nimg.resize_grip',
  'nimg.heic',
  'nimg.unsupported',
];

function toolbarAndText() {
  check('index.html loads note-images.js', /note-images\.js/.test(INDEX_HTML));
  check(
    'loaded AFTER editor-cmds.js',
    INDEX_HTML.indexOf('note-images.js') > INDEX_HTML.indexOf('editor-cmds.js'),
  );

  const imageCommand = EC.CMDS.find((cmd) => cmd.id === 'image');
  check(
    'the toolbar has an insert-image button',
    !!imageCommand && imageCommand.btn.icon === 'image',
  );
  check(
    'the image button works in BOTH modes (uses run, not separate wys/src)',
    !!(imageCommand && imageCommand.run),
  );
  check(
    "the image button is in the '/' menu",
    EC.menuCmds().some((cmd) => cmd.id === 'image'),
  );
  const slashHits = EC.filterCmds('chen anh').map((cmd) => cmd.id);
  check(
    "filtering the '/' menu by 'chen anh' finds the image button",
    slashHits.join() === 'image',
  );
  // macOS opens devtools on Cmd+Option+I and every browser on Ctrl+Shift+I, so the image command
  // gets no shortcut; the toolbar, "/image" and paste are enough.
  check(
    'CANARY: the image command has no keyboard shortcut',
    !!imageCommand && !imageCommand.key && EC.keyLabel(imageCommand) === '',
  );
  const keyI = (mods, key) => EC.matchCmd({ ...mods, code: 'KeyI', key });
  check(
    'Ctrl/Cmd+Alt+I and Ctrl+Shift+I trigger no editor command',
    keyI({ ctrlKey: true, altKey: true }, 'i') === null &&
      keyI({ metaKey: true, altKey: true }, '\u02c6') === null &&
      keyI({ ctrlKey: true, shiftKey: true }, 'I') === null,
  );

  for (const key of NOTE_IMAGE_KEYS) {
    check(
      'i18n key ' + key + ' exists in both vi and en',
      !!VI[key] && !!EN[key] && VI[key] !== EN[key],
    );
  }
  check(
    'the failure message takes the {error} parameter',
    VI['nimg.failed'].includes('{error}') && EN['nimg.failed'].includes('{error}'),
  );
}

fileNames();
typesAndExtensions();
compression();
resizeGrip();
sizeSyntax();
saveRoundTrip();
appWiring();
layering();
lateInsert();
toolbarAndText();

console.log(failures.length ? '\nFAIL: ' + failures.length : '\nAll green');
process.exit(failures.length ? 1 : 0);
