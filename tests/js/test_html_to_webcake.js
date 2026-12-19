/*
 * Checks for the html-to-webcake skill tools. Run it with:
 *   node tests/js/test_html_to_webcake.js
 * No browser, no network and no npm install are needed.
 *
 * Why this exists: the skill was once dropped from Naota because its folder never reached the
 * brain, and there used to be no HTML reader at all, so an agent copied colours, font sizes and
 * order by eye and the built page drifted from the source. Every case below pins a real mistake:
 *
 *   A. CSS cascade: var(--x), clamp(), :root and @media judged at a reference width
 *      (a max-width:980px block once leaked into desktop, turning a 3 column grid into 1 column
 *      and hiding the nav bar).
 *   B. HTML to spec: colours, sizes, padding, images, forms, buttons and cards read from source
 *      (a .cta-row with two a.btn became ONE button; the card title "Hoi xong la quen" was split
 *      into an icon "Hoi" plus the title "xong la quen").
 *   C. Page engine: height measured per run of text, the Webcake background string for images,
 *      and customCss refusing geometry properties.
 *   D. The .pke codec round-trips.
 */
'use strict';
const fs = require('fs');
const os = require('os');
const path = require('path');

const TOOLS_DIR = path.join(__dirname, '..', '..', '.claude', 'skills', 'html-to-webcake', 'tools');
const loadTool = (file) => require(path.join(TOOLS_DIR, file));
const Html = loadTool('webcake-html.js');
const Build = loadTool('webcake-build.js');
const Lint = loadTool('webcake-lint.js');
const Pke = loadTool('webcake-pke.js');
const FromHtml = loadTool('webcake-from-html.js');

const failedNames = [];
function check(name, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}`);
  if (!passed) failedNames.push(name);
}

// Depth-first search for the first node with the given tag.
function firstTag(node, tag) {
  if (node.tag === tag) return node;
  for (const child of node.children || []) {
    const hit = firstTag(child, tag);
    if (hit) return hit;
  }
  return null;
}

// Parse a document and apply the rules from its own <style> block.
function parseStyled(html) {
  const tree = Html.parseHTML(html);
  const styleNode = firstTag(tree, 'style');
  const cssText = (styleNode && styleNode.children[0] && styleNode.children[0].text) || '';
  Html.computeStyles(tree, Html.parseCSS(cssText).rules);
  return tree;
}

// Every element of a spec, including those nested in rows, card rows and columns, as one list.
function allItems(spec) {
  const collected = [];
  const visit = (list) => {
    for (const item of list || []) {
      if (!item || typeof item !== 'object') continue;
      collected.push(item);
      ['items', 'cards', 'cols'].forEach((key) => Array.isArray(item[key]) && visit(item[key]));
    }
  };
  visit(spec.sections.flatMap((section) => section.elements));
  return collected;
}

const specOf = (html) => FromHtml.convert(html, {}).spec;
const rgbaOf = (node) => Html.toRgba(node.css.color);

// ---------- A. CSS cascade ----------

const varsDoc = parseStyled(`<html><head><style>
  :root{--brand:#8b5cf6;--main:var(--brand)}
  h1{color:var(--main);font-size:clamp(20px,5vw,60px)}
  p{color:var(--khong-co,#123456);width:calc(100% - 48px)}
</style></head><body><h1>a</h1><p>b</p></body></html>`);
const varsH1 = firstTag(varsDoc, 'h1');
const varsP = firstTag(varsDoc, 'p');
check(
  'A1. :root custom properties resolve, even through another var',
  rgbaOf(varsH1) === 'rgba(139,92,246,1)',
);
check('A2. var() falls back to its default', rgbaOf(varsP) === 'rgba(18,52,86,1)');
check('A3. clamp() becomes a px number', varsH1.css.__fs === 48);
check('A4. calc() is evaluated', Html.toPx(varsP.css.width, 16, 880) === 832);

check(
  'A5. @media(max-width:980px) does NOT apply at desktop width',
  Html.mediaMatch('(max-width:980px)', 1280) === false,
);
check(
  'A6. @media(max-width:980px) applies on mobile',
  Html.mediaMatch('(max-width:980px)', 420) === true,
);
check(
  'A7. @media(min-width:768px) applies at desktop width',
  Html.mediaMatch('(min-width:768px)', 1280) === true,
);

const mediaDoc = parseStyled(`<html><head><style>
  .g{display:grid;grid-template-columns:repeat(3,1fr)}
  @media(max-width:980px){ .g{grid-template-columns:1fr} .nav{display:none} }
</style></head><body><div class="g">x</div><div class="nav">y</div></body></html>`);
const gridDiv = firstTag(mediaDoc, 'div');
const navDiv = mediaDoc.children[0].children[1].children[1];
check(
  'A8. the desktop 3 column grid is not overwritten by the mobile rule',
  gridDiv.css['grid-template-columns'] === 'repeat(3,1fr)',
);
check(
  'A9. a block hidden only on mobile still shows on desktop',
  (navDiv.css.display || '') !== 'none',
);

const colourCases = [
  ['A10. three digit hex colour', '#f00', 'rgba(255,0,0,1)'],
  ['A11. hsl colour', 'hsl(0,100%,50%)', 'rgba(255,0,0,1)'],
  ['A12. named colour', 'white', 'rgba(255,255,255,1)'],
];
for (const [label, input, expected] of colourCases) check(label, Html.toRgba(input) === expected);

const titleDoc = Html.parseHTML('<html><head><title>Xin chao</title></head><body></body></html>');
check(
  'A13. <title> text is read (not treated as an empty raw tag)',
  Html.trimText(firstTag(titleDoc, 'title')) === 'Xin chao',
);

// ---------- B. HTML to spec ----------

const SAMPLE = path.join(TOOLS_DIR, '..', 'examples', 'sample.html');
const sampleHtml = fs.readFileSync(SAMPLE, 'utf8');
const sampleSpec = specOf(sampleHtml);
const firstSection = sampleSpec.sections[0];
const sampleItems = allItems(sampleSpec);
const hasItem = (list, test) => list.some(test);

check('B1. sample.html yields exactly 3 sections', sampleSpec.sections.length === 3);
check('B2. page name comes from <title>', sampleSpec.name === 'Ebook Miễn Phí');
check(
  'B3. section background keeps the source colour',
  firstSection.background === 'rgba(17,17,17,1)',
);
check(
  'B4. section padding maps to padTop/padBottom',
  firstSection.padTop === 60 && firstSection.padBottom === 60,
);
check(
  'B5. an h1 heading is present',
  hasItem(sampleItems, (it) => it.kind === 'heading' && it.tag === 'h1'),
);
check(
  'B6. <b> survives as a bold span',
  hasItem(sampleItems, (it) => it.kind === 'text' && /font-weight:700/.test(it.html || '')),
);
check(
  'B7. an #dangky anchor button becomes scrollTo',
  hasItem(sampleItems, (it) => it.kind === 'button' && it.scrollTo === 'dangky'),
);
check(
  'B8. image URL is kept as is',
  hasItem(
    sampleItems,
    (it) => it.kind === 'image' && it.src === 'https://statics.pancake.vn/web-media/demo-ebook.png',
  ),
);
const sampleForm = sampleItems.find((it) => it.kind === 'form');
check(
  'B9. form fields are renamed to the Webcake names',
  !!sampleForm && sampleForm.fields.map((field) => field.name).join(',') === 'full_name,email',
);
check(
  'B10. submit label is taken from the source',
  !!sampleForm && sampleForm.submitText === 'GỬI EBOOK CHO TÔI',
);
check(
  'B11. default ink is BLACK (the engine must not fall back to a light colour on white)',
  sampleSpec.theme.colors.ink === 'rgba(0,0,0,1)',
);

// A row of buttons, a kicker, and a 3 column grid holding four cards.
const layoutItems = allItems(
  specOf(`<html><head><style>
  body{background:#fff;color:#333}
  .cta-row{display:flex;gap:14px}
  .btn{background:#ff5500;color:#fff;padding:14px 28px;border-radius:8px}
  .g3{display:grid;grid-template-columns:repeat(3,1fr);gap:20px}
  .card{background:#f7f7f7;border-radius:12px;padding:20px}
  .kick{text-transform:uppercase;letter-spacing:.18em;font-size:13px}
  h2{line-height:1.1}
</style></head><body>
  <section>
    <p class="kick">van de</p>
    <h2>Tieu de</h2>
    <div class="cta-row"><a class="btn" href="https://a.vn">Mua ngay</a><a class="btn" href="https://b.vn">Xem them</a></div>
  </section>
  <section>
    <div class="g3">
      <div class="card"><span class="ico">🧠</span><h3>Hoi xong la quen</h3><p>Mo ta mot</p></div>
      <div class="card"><span class="ico">📊</span><h3>Khong biet so</h3><p>Mo ta hai</p></div>
      <div class="card"><span class="ico">💸</span><h3>Ton them tien</h3><p>Mo ta ba</p></div>
      <div class="card"><span class="ico">🔑</span><h3>The thu tu</h3><p>Mo ta bon</p></div>
    </div>
  </section>
</body></html>`),
);
const buttons = layoutItems.filter((it) => it.kind === 'button');
check('B12. a row of 2 buttons is NOT merged into one', buttons.length === 2);
check(
  'B13. both buttons sit in one row',
  hasItem(layoutItems, (it) => it.kind === 'row' && it.cols.length === 2),
);
check('B14. button keeps its real href', buttons[0].href === 'https://a.vn');
const cardRows = layoutItems.filter((it) => it.kind === 'cardsRow');
const leftoverRow = layoutItems.find((it) => it.kind === 'row' && it.cols.length === 1);
check(
  'B15. 3 column grid: three cards per row, the fourth wraps to a new row (not four in one row)',
  cardRows.length === 1 && cardRows[0].cards.length === 3 && !!leftoverRow,
);
check(
  'B15b. the odd card in the last row keeps a third of the width, it does not stretch',
  !!leftoverRow && Math.abs(leftoverRow.cols[0].w - 1 / 3) < 0.02,
);
const firstCard = cardRows[0].cards[0];
check('B16. card title is not mistaken for an icon', firstCard.title === 'Hoi xong la quen');
check('B17. the emoji before the title becomes the card icon', firstCard.icon === '🧠');
const kicker = layoutItems.find((it) => /VAN DE/.test(String(it.html || '')));
check('B18. text-transform:uppercase is baked into the text', !!kicker);
check('B19. letter-spacing is carried into the spec', !!kicker && kicker.letterSpacing > 2);
const subHeading = layoutItems.find((it) => it.kind === 'heading' && /Tieu de/.test(it.text || ''));
check(
  'B20. heading line-height is carried into the spec',
  !!subHeading && subHeading.lineHeight === 1.1,
);

// Gradient-filled text.
const gradientHeading = allItems(
  specOf(`<html><head><style>
  em{background:linear-gradient(90deg,#8b5cf6,#22d3ee);-webkit-background-clip:text;color:transparent}
</style></head><body><section><h1>Xin <em>chao ban</em></h1><p>x</p></section><section><p>y</p></section></body></html>`),
).find((it) => it.kind === 'heading');
check(
  'B21. gradient text is kept (it does not vanish because of color:transparent)',
  /background-clip:text/.test(gradientHeading.text) && /chao ban/.test(gradientHeading.text),
);
check(
  'B22. no color:transparent left to make the text invisible',
  !/color:rgba\(0,0,0,0\)/.test(gradientHeading.text),
);

// ---------- C. Page engine ----------

check(
  'C1. height is measured per run: a 30px span makes a wrapped block clearly taller',
  Build.textH("<span style='font-size:30px;'>mot hai ba bon nam sau bay tam</span>", 12, 120) >
    Build.textH('mot hai ba bon nam sau bay tam', 12, 120),
);
check(
  'C2. a line holding only a small span is still as tall as the base size (browser strut)',
  Build.textH("<span style='font-size:8px;'>a</span>", 20, 400) >= Math.ceil(20 * 1.5),
);
check(
  'C3. a custom line-height changes the height',
  Build.textH('a', 20, 400, false, { lh: 1.1 }) < Build.textH('a', 20, 400),
);
check(
  'C4. letter-spacing widens the text',
  Build.lineW('abcdef', 16, false, 2) > Build.lineW('abcdef', 16, false, 0),
);
check(
  'C5. an emoji is 1.25em wide, not 1.5em',
  Math.abs(Build.lineW('🧠', 100, false, 0) - 125) < 1,
);
const runSignature = Build.runsOf("a<b>b</b><span style='font-size:22px'>c</span>", 14, false)
  .filter((run) => !run.br)
  .map((run) => `${run.size}${run.bold ? 'B' : ''}`)
  .join(',');
check('C6. runsOf splits bold and sized runs correctly', runSignature === '14,14B,22');

const builtPage = Build.buildPageSource({
  name: 't',
  theme: { colors: { bg: 'rgba(10,10,10,1)' } },
  sections: [
    {
      name: 's',
      background: '$bg',
      elements: [
        { kind: 'heading', text: 'Xin chao', color: 'rgba(255,255,255,1)' },
        { kind: 'image', src: 'https://x.vn/a.png', ratio: 1.5 },
        {
          kind: 'button',
          text: 'Mua',
          href: 'https://x.vn',
          customCss: 'box-shadow:0 2px 8px #000',
        },
      ],
    },
  ],
});
const pageNodes = builtPage.page[0].children;
const nodeOfType = (type) => pageNodes.find((node) => node.type === type);
check(
  "C7. image background string matches the Webcake editor format (with 'scroll')",
  nodeOfType('image-block').responsive.desktop.styles.background ===
    'center center/ cover no-repeat scroll content-box url(https://x.vn/a.png) border-box',
);
const builtButton = nodeOfType('button');
check(
  'C8. customCss travels through specials.custom_css with customAdvance',
  builtButton.specials.customAdvance === true && /box-shadow/.test(builtButton.specials.custom_css),
);

let geometryBlocked = false;
try {
  Build.buildPageSource({
    name: 't',
    sections: [{ name: 's', elements: [{ kind: 'text', html: 'a', customCss: 'position:fixed' }] }],
  });
} catch (err) {
  geometryBlocked = /hinh hoc/.test(err.message);
}
check(
  'C9. customCss setting geometry is REFUSED (it would break the layout silently)',
  geometryBlocked,
);

// Lint: unreadable contrast, then a section with no background.
const lowContrast = Lint.lintSource(
  Build.buildPageSource({
    name: 't',
    sections: [
      {
        name: 's',
        background: 'rgba(255,255,255,1)',
        elements: [{ kind: 'text', html: 'chim vao nen', color: 'rgba(250,250,250,1)' }],
      },
    ],
  }),
);
check(
  'C10. lint catches text that blends into the background',
  lowContrast.errors.some((msg) => /KHONG DOC DUOC/.test(msg)),
);
const noBackground = Lint.lintSource(
  Build.buildPageSource({
    name: 't',
    sections: [{ name: 's', elements: [{ kind: 'text', html: 'a', color: 'rgba(0,0,0,1)' }] }],
  }),
);
check(
  'C11. lint warns about a section without a background',
  noBackground.warns.some((msg) => /khong co nen/.test(msg)),
);

// ---------- D. HTML all the way to .pke ----------

const scratchDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wc-test-'));
const envelope = Build.buildEnvelope(specOf(sampleHtml));
const encoded = Pke.encodeMsgpack(envelope).toString('base64');
fs.writeFileSync(path.join(scratchDir, 'o.pke'), encoded);
const decoded = Pke.decodeMsgpack(Buffer.from(encoded, 'base64'));
check(
  'D1. .pke encodes and decodes without losing anything',
  decoded.source.page.length === envelope.source.page.length &&
    decoded.source.settings.title === envelope.source.settings.title,
);
const SOURCE_KEYS = ['settings', 'popup', 'page', 'options', 'cartConfigs'];
check(
  'D2. envelope follows the Webcake shape (engine 2 and all 5 source keys)',
  decoded.engine === 2 && SOURCE_KEYS.every((key) => key in decoded.source),
);
check(
  'D3. the page built from sample.html has no layout errors',
  Lint.lintSource(envelope.source).errors.length === 0,
);
fs.rmSync(scratchDir, { recursive: true, force: true });

console.log();
if (failedNames.length) {
  console.log(`${failedNames.length} test FAIL: ` + failedNames.join(', '));
  process.exit(1);
}
console.log('Tat ca test PASS');
