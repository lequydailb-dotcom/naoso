/* Renderer tests for the chat bubble markdown (dashboard/chat-render.js).

   Run by hand or in CI, no browser needed:
       node tests/js/test_chat_render.js

   mdToHtml is a pure string -> string function, so every case below feeds it a piece of
   markdown and looks for (or rules out) a fragment of the HTML it returns. */
const fs = require('fs');
const path = require('path');
const { mdToHtml, appFilePath, visibleMarkdown } = require('../../dashboard/chat-render.js');

const failedLabels = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedLabels.push(label);
}

const contains = (html, fragment) => html.indexOf(fragment) !== -1;
const lacks = (html, fragment) => !contains(html, fragment);
const countOf = (html, pattern) => (html.match(pattern) || []).length;
const anchorCount = (html) => countOf(html, /<a /g);

// Each scenario renders one markdown string once, then runs its expectations against the
// result. Keeping input and expectations side by side makes it easy to see what a case is for.
function runScenarios(scenarios) {
  for (const { md, expect } of scenarios) {
    const html = mdToHtml(md);
    for (const [label, predicate] of expect) check(label, predicate(html));
  }
}

// ---- Bare URLs, markdown links and code spans ----
runScenarios([
  {
    md: 'Xem https://example.com nhe',
    expect: [
      ['bare url: becomes an anchor', (h) => contains(h, '<a href="https://example.com"')],
      [
        'bare url: opens in a new tab',
        (h) => contains(h, 'target="_blank"') && contains(h, 'rel="noopener"'),
      ],
      ['bare url: link text is the URL', (h) => contains(h, '>https://example.com</a>')],
    ],
  },
  {
    // A sentence that ends right after a URL must not drag the full stop into href.
    md: 'Trang chu: https://example.com.',
    expect: [
      ['trailing dot: href has no dot', (h) => contains(h, '<a href="https://example.com"')],
      ['trailing dot: dot sits after </a>', (h) => contains(h, '</a>.')],
    ],
  },
  {
    md: '[Google](https://google.com)',
    expect: [
      ['md link: keeps its label', (h) => contains(h, '>Google</a>')],
      ['md link: raw URL not shown as text', (h) => lacks(h, '>https://google.com</a>')],
      ['md link: linkified only once', (h) => anchorCount(h) === 1],
    ],
  },
  {
    md: 'Chay `curl https://api.example.com` di',
    expect: [
      [
        'inline code: URL stays inside <code>',
        (h) => contains(h, '<code>') && contains(h, 'https://api.example.com'),
      ],
      ['inline code: no anchor created', (h) => lacks(h, '<a ')],
    ],
  },
  {
    md: "```\nfetch('https://api.example.com')\n```",
    expect: [['code fence: no anchor created', (h) => lacks(h, '<a ')]],
  },
  {
    md: 'A https://one.com va https://two.com',
    expect: [
      ['two urls: both become anchors', (h) => anchorCount(h) === 2],
      ['two urls: one.com present', (h) => contains(h, 'href="https://one.com"')],
      ['two urls: two.com present', (h) => contains(h, 'href="https://two.com"')],
    ],
  },
  {
    md: 'Cu http://localhost:8000 nhe',
    expect: [['plain http: linkified too', (h) => contains(h, '<a href="http://localhost:8000"')]],
  },
  {
    md: 'Chi la van ban binh thuong.',
    expect: [['no url: no anchor', (h) => lacks(h, '<a ')]],
  },
]);

// ---- Vault file links (paths with spaces and brackets, as Naota really writes them) ----
runScenarios([
  {
    md: '[Cach Toi Lam Viec.md](06 - Sources/Cach Toi Lam Viec (Tu Duy Nguoc).md)',
    expect: [
      [
        'path with spaces and parens: whole path captured',
        (h) => contains(h, 'data-vault-path="06 - Sources/Cach Toi Lam Viec (Tu Duy Nguoc).md"'),
      ],
      [
        'path with spaces and parens: no ".md)" leaks into text',
        (h) => lacks(h, '.md)</p>') && lacks(h, '>.md)'),
      ],
    ],
  },
  {
    md: '[ghi chu](06 - Sources/ghi chu.md)',
    expect: [
      [
        'path with spaces: whole path captured',
        (h) => contains(h, 'data-vault-path="06 - Sources/ghi chu.md"'),
      ],
    ],
  },
  {
    // A markdown title ("...") after an external URL belongs to the tooltip, not the href.
    md: '[Trang](https://x.com "Tieu de")',
    expect: [
      ['md title: href is clean', (h) => contains(h, 'href="https://x.com"')],
      ['md title: title text not inside href', (h) => lacks(h, 'Tieu de"')],
    ],
  },
  {
    md: '[a](thu muc/a.md) va [b](thu muc/b.md)',
    expect: [
      ['two vault links: exactly two', (h) => countOf(h, /nt-floc/g) === 2],
      ['two vault links: path a right', (h) => contains(h, 'data-vault-path="thu muc/a.md"')],
      ['two vault links: path b right', (h) => contains(h, 'data-vault-path="thu muc/b.md"')],
    ],
  },
]);

// ---- Wikilinks [[...]] ----
const projectNote = 'business/Danh Muc Du An - Hoang Ngoc Vuong';
runScenarios([
  {
    md: 'Da cap nhat [[' + projectNote + ']] xong',
    expect: [
      ['wikilink: nt-wikilink anchor', (h) => contains(h, 'nt-wikilink')],
      [
        'wikilink: data-vault-path keeps the target',
        (h) => contains(h, 'data-vault-path="' + projectNote + '"'),
      ],
      ['wikilink: label equals target', (h) => contains(h, '>' + projectNote + '</a>')],
    ],
  },
  {
    md: 'Xem [[notes/abc|Ten dep]] nhe',
    expect: [
      ['wikilink alias: label is the alias', (h) => contains(h, '>Ten dep</a>')],
      [
        'wikilink alias: alias kept for round-trip',
        (h) => contains(h, 'data-wiki-alias="Ten dep"'),
      ],
      ['wikilink alias: path still right', (h) => contains(h, 'data-vault-path="notes/abc"')],
    ],
  },
  {
    // The ! prefix makes it an embedded image, not a navigation link.
    md: '![[attachments/x.png]]',
    expect: [
      ['vault image: still an img', (h) => contains(h, '<img')],
      ['vault image: no nt-wikilink', (h) => lacks(h, 'nt-wikilink')],
    ],
  },
  {
    md: 'dung cu phap `[[ten note]]` de link',
    expect: [['wikilink inside code: left as text', (h) => lacks(h, 'nt-wikilink')]],
  },
]);

// ---- Inline code that names a vault file becomes clickable; other code does not ----
runScenarios([
  {
    md: 'Da tao `Naota/loops/ghi-ho-so.md` cho anh',
    expect: [
      [
        'code path: nt-fcode link',
        (h) => contains(h, 'nt-fcode') && contains(h, 'data-vault-path="Naota/loops/ghi-ho-so.md"'),
      ],
      [
        'code path: still shown as code',
        (h) => contains(h, '<code>Naota/loops/ghi-ho-so.md</code>'),
      ],
    ],
  },
  {
    md: 'Dat `enabled: false` trong frontmatter',
    expect: [['frontmatter code: no link', (h) => lacks(h, 'nt-floc')]],
  },
  {
    md: 'Goi `console.log` de debug',
    expect: [['code without slash or .md: no link', (h) => lacks(h, 'nt-floc')]],
  },
  {
    md: 'Chay `curl https://api.example.com/x.md` di',
    expect: [['shell command with URL: no link', (h) => lacks(h, 'nt-floc')]],
  },
  {
    md: 'Sua `MEMORY.md` roi bao em',
    expect: [['bare .md in code: linked', (h) => contains(h, 'data-vault-path="MEMORY.md"')]],
  },
  {
    md: 'Ho so o `07 - Wiki/_entities/Chi Nga - Khach Coaching.md` nhe',
    expect: [
      [
        'code path with spaces: whole path captured',
        (h) => contains(h, 'data-vault-path="07 - Wiki/_entities/Chi Nga - Khach Coaching.md"'),
      ],
    ],
  },
]);

// ---- Task checkboxes, live query fences, images, /files/raw links ----
runScenarios([
  {
    // Checkboxes must be clickable (no disabled) and remember [x].
    md: '- [ ] viec chua xong\n- [x] viec da xong',
    expect: [
      [
        'task: md-cb input, not disabled',
        (h) => contains(h, 'class="md-cb"') && lacks(h, 'disabled'),
      ],
      ['task: [x] stays checked', (h) => contains(h, 'checked')],
    ],
  },
  {
    // dataview.js picks these blocks up later and runs the query.
    md: '```dataview\nTASK FROM "05 - Viec"\n```',
    expect: [
      ['dataview: nt-dataview block', (h) => contains(h, 'class="nt-dataview"')],
      [
        'dataview: query stored in data-dv-q',
        (h) => contains(h, encodeURIComponent('TASK FROM "05 - Viec"')),
      ],
    ],
  },
  {
    md: '```dataviewjs\ndv.pages()\n```',
    expect: [
      [
        'dataviewjs: same block (unsupported notice comes at run time)',
        (h) => contains(h, 'nt-dataview'),
      ],
    ],
  },
  {
    md: '```tasks\nnot done\ndue before today\n```',
    expect: [
      [
        'tasks: obsidian-tasks fence becomes a live block',
        (h) => contains(h, 'data-dv-lang="tasks"'),
      ],
    ],
  },
  {
    // An expired image swaps itself for a grey box through onerror.
    md: '![so hang](attachments/hang.png)',
    expect: [
      ['image: onerror calls ntImgGone', (h) => contains(h, 'onerror="ntImgGone(this)"')],
      ['image: keeps class chat-img', (h) => contains(h, 'class="chat-img"')],
    ],
  },
  {
    md: '![ngoai](https://example.com/x.png)',
    expect: [['external image: onerror too', (h) => contains(h, 'onerror="ntImgGone(this)"')]],
  },
  {
    // A /files/raw link to a .md is still a brain file: open the in-app editor, not a tab.
    md: '[ghi chu](/files/raw?brain=brain&path=06%20-%20Sources%2Fghi-chu.md)',
    expect: [
      ['raw .md: vault link', (h) => contains(h, 'class="nt-floc"')],
      ['raw .md: path decoded', (h) => contains(h, 'data-vault-path="06 - Sources/ghi-chu.md"')],
      ['raw .md: no target blank', (h) => lacks(h, 'target="_blank"')],
    ],
  },
]);

// ---- Export links written the wrong way (/brains/<name>/...) get mapped back to the file ----
// From here on the renderer sees a browser-like origin and an open brain.
global.currentBrainPath = function () {
  return 'D:\\Vaults\\My Second Brain';
};
global.window = {
  location: {
    origin: 'https://naota.example.com',
    href: 'https://naota.example.com/chat',
  },
};
const exportFile = 'exports/naota-hoi-thao-mau.html';
const misshapenExport = '/brains/My%20Second%20Brain/exports/naota-hoi-thao-mau.html';
const opensExportInVault = (h) =>
  contains(h, 'class="nt-floc"') && contains(h, 'data-vault-path="' + exportFile + '"');

check(
  'export /brains: decoded to the path inside the brain',
  appFilePath(misshapenExport) === exportFile,
);
// An .html file now opens in the editor instead of downloading, so what matters is that the
// link resolves to the right file in the brain, not which endpoint a click would hit.
check(
  'export /brains: rendered as a vault file link',
  opensExportInVault(mdToHtml('[Tải export](' + misshapenExport + ')')),
);
check(
  'export full URL on the same domain: also mapped',
  opensExportInVault(mdToHtml('[Tải export](https://naota.example.com' + misshapenExport + ')')),
);

// ---- The editor accepts a brain-relative path and one that already carries the home ----
const { ceilPath } = require('../../dashboard/file-editor.js');
const brainHome = 'brains/My Brain';
const homedNote = 'brains/My Brain/06 - Sources/ghi-chu.md';
check(
  'editor: brain-relative path gets the home prefix',
  ceilPath(brainHome, '06 - Sources/ghi-chu.md') === homedNote,
);
check(
  'editor: file-manager path is not prefixed twice',
  ceilPath(brainHome, homedNote) === homedNote,
);

// ---- What a click does: media downloads, source files open the editor, web URLs open a tab ----
// Deliberate change for .html: it used to download straight away, which meant another app to
// view it and a re-upload to fix one word. The editor already has "open in tab" and
// "download", so opening it serves both wishes in fewer steps.
runScenarios([
  {
    md: '[trang web](attachments/landing.html)',
    expect: [
      [
        'brain html: opens the editor, no download',
        (h) => contains(h, 'class="nt-floc"') && lacks(h, 'nt-fdownload') && lacks(h, 'dl=1'),
      ],
      ['brain html: no new tab', (h) => lacks(h, 'target="_blank"')],
      [
        'brain html: right path for the editor',
        (h) => contains(h, 'data-vault-path="attachments/landing.html"'),
      ],
    ],
  },
  {
    // Deliberate change: an image click opens the lightbox; downloading moved inside it.
    // Non-image files still download, as the cases around this one check.
    // More in tests/js/test_lightbox_anh.js.
    md: '![anh ket qua](attachments/post.png)',
    expect: [
      [
        'brain image: click zooms, no download',
        (h) =>
          contains(h, 'class="nt-img-link"') &&
          lacks(h, 'dl=1') &&
          lacks(h, 'class="nt-fdownload"'),
      ],
    ],
  },
  {
    // A brain video downloads from its link and also plays in place; only metadata loads
    // before Play is pressed.
    md: '[video](attachments/demo.mp4)',
    expect: [
      [
        'brain video: link downloads',
        (h) => contains(h, 'class="nt-fdownload"') && contains(h, 'download'),
      ],
      [
        'brain video: an inline player',
        (h) =>
          contains(h, '<video class="nt-video" controls playsinline preload="metadata" src="') &&
          /<video [^>]*src="[^"]*demo\.mp4[^"]*"/.test(h) &&
          !/<video [^>]*src="[^"]*dl=1/.test(h),
      ],
    ],
  },
]);

for (const extension of ['webm', 'mov', 'm4v', 'MP4']) {
  check(
    'brain video .' + extension + ': a player',
    contains(mdToHtml('[v](clips/a.' + extension + ')'), '<video '),
  );
}
check(
  'brain audio: audio player, no video',
  contains(mdToHtml('[nghe](notes/a.mp3)'), '<audio ') &&
    lacks(mdToHtml('[nghe](notes/a.mp3)'), '<video'),
);
check(
  'web video URL: link only, no player',
  lacks(mdToHtml('[v](https://example.com/a.mp4)'), '<video'),
);
check(
  'other downloads: no player',
  lacks(mdToHtml('[v](clips/a.mkv)'), '<video') && lacks(mdToHtml('[d](docs/a.pdf)'), '<video'),
);

runScenarios([
  {
    md: '[note](notes/ke-hoach.md)',
    expect: [
      [
        'md note: opens the in-app editor',
        (h) => contains(h, 'class="nt-floc"') && lacks(h, 'nt-fdownload'),
      ],
    ],
  },
  {
    md: '[website](https://example.com/demo.html)',
    expect: [
      [
        'external .html URL: still a new tab',
        (h) => contains(h, 'target="_blank"') && lacks(h, 'nt-fdownload'),
      ],
    ],
  },
]);

// ---- Hover tooltips show where a link really goes ----
runScenarios([
  {
    md: '[Nguồn](https://example.com/a?x=1&y=2)',
    expect: [
      [
        'web link: tooltip shows the full, escaped URL',
        (h) =>
          contains(
            h,
            'href="https://example.com/a?x=1&amp;y=2" title="https://example.com/a?x=1&amp;y=2"',
          ),
      ],
    ],
  },
  {
    md: 'Xem https://example.com/b nhe',
    expect: [
      ['bare URL: tooltip shows the address', (h) => contains(h, 'title="https://example.com/b"')],
    ],
  },
  {
    md: '[Ghi chú](notes/ghi-chu.md)',
    expect: [
      [
        'brain file: tooltip names the action and the path',
        (h) => /class="nt-floc" title="[^"]+notes\/ghi-chu\.md"/.test(h),
      ],
    ],
  },
  {
    md: '[[notes/abc|Ghi chú đẹp]]',
    expect: [
      [
        'aliased wikilink: tooltip shows the real path',
        (h) => /class="nt-wikilink" title="[^"]+\nnotes\/abc"/.test(h),
      ],
    ],
  },
  {
    md: '[Tải PDF](reports/bao-cao.pdf)',
    expect: [
      [
        'download file: tooltip shows the path',
        (h) => /class="nt-fdownload"[^>]*title="[^"]+reports\/bao-cao\.pdf"/.test(h),
      ],
    ],
  },
]);

// ---- Table alignment and copy-while-streaming ----
runScenarios([
  {
    md: '| Trái | Giữa | Phải |\n| :--- | :---: | ---: |\n| a | b | c |',
    expect: [
      [
        'md table: centre alignment on header and cell',
        (h) =>
          contains(h, '<th style="text-align:center">Giữa</th>') &&
          contains(h, '<td style="text-align:center">b</td>'),
      ],
      [
        'md table: right alignment on header and cell',
        (h) =>
          contains(h, '<th style="text-align:right">Phải</th>') &&
          contains(h, '<td style="text-align:right">c</td>'),
      ],
    ],
  },
]);
check(
  'copy mid-stream: closed metadata comment removed',
  visibleMarkdown('Nội dung\n<!-- NAOTA_ASK: {hidden} -->\nTiếp') === 'Nội dung\n\nTiếp',
);
check(
  'copy mid-stream: unclosed metadata comment removed',
  visibleMarkdown('Nội dung\n<!-- NAOTA_METRICS: {') === 'Nội dung\n',
);

// ---- Security: the source cannot forge a placeholder (2026-11-10) ----
// The renderer parks finished HTML behind two private-use sentinel characters and swaps it back
// at the end. A link target that decoded to those characters once got swapped in INSIDE an
// attribute, the next link's quotes closed that attribute, and `onmouseover=` became live.
const SENTINEL_OPEN = String.fromCharCode(0xe000);
const SENTINEL_CLOSE = String.fromCharCode(0xe001);
const forgedToken = SENTINEL_OPEN + '1' + SENTINEL_CLOSE;

const isTagSpace = (ch) => ch === ' ' || ch === '\n' || ch === '\t' || ch === '\r' || ch === '\f';

// Walks start tags the way a browser tokenizer would (node has no DOM) and reports whether any
// on* attribute appears, apart from the one image fallback the renderer writes on purpose.
function hasEventHandler(html) {
  const handlerNames = [];
  let pos = 0;
  while ((pos = html.indexOf('<', pos)) !== -1) {
    pos++;
    if (!/[a-zA-Z]/.test(html[pos] || '')) continue;
    while (pos < html.length && !isTagSpace(html[pos]) && html[pos] !== '>' && html[pos] !== '/')
      pos++;
    for (;;) {
      while (pos < html.length && (isTagSpace(html[pos]) || html[pos] === '/')) pos++;
      if (pos >= html.length || html[pos] === '>') break;
      let attrName = '';
      while (
        pos < html.length &&
        !isTagSpace(html[pos]) &&
        html[pos] !== '/' &&
        html[pos] !== '>' &&
        html[pos] !== '='
      )
        attrName += html[pos++];
      while (pos < html.length && isTagSpace(html[pos])) pos++;
      let attrValue = '';
      if (html[pos] === '=') {
        pos++;
        while (pos < html.length && isTagSpace(html[pos])) pos++;
        const quote = html[pos];
        if (quote === '"' || quote === "'") {
          const closing = html.indexOf(quote, pos + 1);
          const stop = closing === -1 ? html.length : closing;
          attrValue = html.slice(pos + 1, stop);
          pos = closing === -1 ? html.length : closing + 1;
        } else {
          while (pos < html.length && !isTagSpace(html[pos]) && html[pos] !== '>')
            attrValue += html[pos++];
        }
      }
      const isOwnFallback = attrName === 'onerror' && attrValue === 'ntImgGone(this)';
      if (/^on/i.test(attrName) && !isOwnFallback) handlerNames.push(attrName);
    }
  }
  return handlerNames.length > 0;
}

const hoverPayload = ' [b](https://e.com/onmouseover=alert(1)//)';
let attackHtml = mdToHtml('[a](notes/x%EE%80%801%EE%80%81.md)' + hoverPayload);
check(
  'forged placeholder (percent-encoded): no event handler attribute',
  !hasEventHandler(attackHtml),
);
check(
  'forged placeholder (percent-encoded): both links still drawn',
  anchorCount(attackHtml) === 2,
);
attackHtml = mdToHtml('[a](notes/x' + forgedToken + '.md)' + hoverPayload);
check(
  'forged placeholder (raw sentinels): no event handler attribute',
  !hasEventHandler(attackHtml),
);
attackHtml = mdToHtml('![p' + forgedToken + '](a.png) [b](https://e.com/onerror=alert(1)//)');
check('forged placeholder in image alt: no event handler attribute', !hasEventHandler(attackHtml));
attackHtml = mdToHtml('text ' + SENTINEL_OPEN + '0' + SENTINEL_CLOSE + ' and `code`');
check(
  'stray sentinels in the source are dropped',
  lacks(attackHtml, SENTINEL_OPEN) && lacks(attackHtml, SENTINEL_CLOSE),
);
check(
  'real placeholders still resolve',
  contains(mdToHtml('a `b` [c](https://d.com)\n\n| x |\n|---|\n| `y` |'), '<code>b</code>'),
);
const anySentinel = new RegExp('[' + SENTINEL_OPEN + SENTINEL_CLOSE + ']');
check(
  'no placeholder is left in the output',
  !anySentinel.test(mdToHtml('# T\n\n- `a`\n- [b](https://c.com)\n\n```js\n1\n```')),
);

// ---- Maths (KaTeX). Under node there is no window.katex, so a fallback span keeps the TeX ----
let mathHtml = mdToHtml(String.raw`Nghiem $x = \frac{-b}{2a}$ nhe`);
check(
  'math inline: nt-math span',
  contains(mathHtml, 'class="nt-math"') &&
    contains(mathHtml, String.raw`data-tex="x = \frac{-b}{2a}"`),
);
mathHtml = mdToHtml('Cong thuc:\n\n$$\na^2 + b^2 = c^2\n$$\n\nHet.');
check(
  'math block: nt-math-d div',
  contains(mathHtml, 'nt-math-d') && contains(mathHtml, 'data-tex="a^2 + b^2 = c^2"'),
);
check('math block: not wrapped in <p>', lacks(mathHtml, '<p><div'));
check(
  'math: prices in dollars are not a formula',
  lacks(mdToHtml('Gia $5 va $10 thoi'), 'nt-math'),
);
check('math: left alone inside inline code', lacks(mdToHtml('Chay `echo $HOME$` di'), 'nt-math'));
mathHtml = mdToHtml(String.raw`\(x^2\) va \[y^3\]`);
check(
  'math: \\( \\) and \\[ \\]',
  contains(mathHtml, 'data-tex="x^2"') && contains(mathHtml, 'data-tex="y^3"'),
);
check('math: TeX is escaped', lacks(mdToHtml('$<img src=x onerror=alert(1)>$'), '<img'));
mathHtml = mdToHtml('$x^2$', null, { trinhSua: true });
check(
  'math: editor mode keeps the raw text',
  lacks(mathHtml, 'nt-math') && contains(mathHtml, '$x^2$'),
);
mathHtml = mdToHtml('**dam** $a_1 + a_2$ *nghieng*');
check(
  'math: underscores in a formula are not italics',
  contains(mathHtml, 'data-tex="a_1 + a_2"') && contains(mathHtml, '<strong>dam</strong>'),
);

// The KaTeX files come from a CDN and run with full dashboard rights, so both must be pinned
// with a subresource integrity hash.
const rendererSource = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'chat-render.js'),
  'utf8',
);
check(
  'math: KaTeX js and css pinned by SRI hash',
  /integrity: KATEX_HASHES\.css/.test(rendererSource) &&
    /integrity: KATEX_HASHES\.js/.test(rendererSource) &&
    countOf(rendererSource, /sha384-[A-Za-z0-9+\/=]{64}/g) === 2,
);

if (failedLabels.length) {
  console.log('\nFAIL - ' + failedLabels.length + ' test: ' + failedLabels.join(', '));
  process.exit(1);
}
console.log('\nOK - test_chat_render: tat ca pass');
