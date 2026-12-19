/* Composer popovers are anchored to the chip row, not to the top of the composer card.

   Run: node tests/js/test_composer_pop_anchor.js

   Reported by the owner on 14/11/2026: in the Cộng sự composer, tapping the model chip made its
   list jump far above the box, which made choosing a model awkward. The model list, Effort, plan
   usage and the + menu were all positioned from the top edge of the card. Once the card grew (an
   attachment, a few typed lines) they floated roughly 220px above the chip, and a long model list
   ran past the top of the chat column, which clipped its first rows. The Team chat + menu, its
   folder panel and its GitHub panel used the same anchoring and now follow the same rule
   (docs/quy-uoc-dev.md: composer changes go to every chat screen). */
'use strict';
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (name) => fs.readFileSync(path.join(DASHBOARD, name), 'utf8');
const INDEX_HTML = readDashboard('index.html');
const STYLE_CSS = readDashboard('style.css');
const PICKER_JS = readDashboard('model-picker.js');
const TEAMS_JS = readDashboard('teams.js');
const POPOVER_IDS = ['mbPop', 'effPop', 'limitPop', 'plusMenu'];
const SHARED_BOTTOM_RULE =
  '.hud-voice .mb-pop, .hud-voice .eff-pop, .hud-voice .cp-menu { bottom: var(--cp-pop-bottom, calc(100% + 6px)); }';

let failures = 0;
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  ' + detail;
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failures++;
}
const firstMatch = (text, pattern) => (text.match(pattern) || [''])[0];

// ===== Markup: the row must be a direct child of the card so offsetTop is relative to it =====
const cardMarkup = firstMatch(
  INDEX_HTML,
  /<div class="hud-voice" id="hudVoice">[\s\S]*?<!-- \/hudVoice -->/,
);
check('index.html has the composer card', !!cardMarkup);
check(
  'all four popovers are inside the card',
  POPOVER_IDS.every((id) => cardMarkup.includes('id="' + id + '"')),
);
const cardWithoutComments = cardMarkup.replace(/<!--[\s\S]*?-->/g, '');
check(
  '#cpRow opens straight after the textarea, as a direct child of the card',
  /<\/textarea>\s*<div class="cp-row" id="cpRow">/.test(cardWithoutComments),
);
// #cpRow is a single line without a box of its own (display: contents), so #cpRight, the mic and
// send group inside it, is measured against the card.
check(
  "#cpRight (mic, send) is inside #cpRow, so its offsetTop gives the row's position in the card",
  /<div class="cp-row" id="cpRow">[\s\S]*?<div class="cp-right" id="cpRight">/.test(
    cardWithoutComments,
  ),
);

// The model chip hangs under the right side of the card; its list opens over it, inside the card.
check(
  'the model list is lined up over its chip instead of the left edge of the card',
  /function openModelList\(\) \{[\s\S]*?pop\.hidden = false;\s*drawModelList\(\);\s*alignOverChip\(pop, byId\('mbOpen'\)\);/.test(
    PICKER_JS,
  ) &&
    /function alignOverChip\(pop, chipButton\) \{\s*const card = pop\.offsetParent;[\s\S]*?const left = chipButton \? Math\.min\(chipButton\.offsetLeft, maxLeft\) : 8;\s*pop\.style\.left = left \+ 'px';/.test(
      PICKER_JS,
    ),
);

// ===== style.css =====
check(
  'inside the card the popover bottom reads --cp-pop-bottom, old value as fallback',
  STYLE_CSS.includes(SHARED_BOTTOM_RULE),
);
check(
  'model list and + menu are capped at the room above the row',
  STYLE_CSS.includes('.hud-voice .mb-pop { max-height: min(62vh, var(--cp-pop-room, 62vh)); }') &&
    STYLE_CSS.includes(
      '.hud-voice .cp-menu { max-height: min(60vh, 440px, var(--cp-pop-room, 60vh)); }',
    ),
);
check(
  'on a phone the bottom sheet still overrides (static panels, no height cap)',
  /\.cp-sheet\.is-open \.mb-pop, \.cp-sheet\.is-open \.eff-pop \{ position: static; width: auto; max-height: none;/.test(
    STYLE_CSS,
  ),
);

// ===== model-picker.js, read as text =====
const anchorBlock = firstMatch(PICKER_JS, /\/\/ POP_ANCHOR_BEGIN[\s\S]*?\/\/ POP_ANCHOR_END/);
check('model-picker.js has the POP_ANCHOR block', !!anchorBlock);
check(
  'the block handles model list, Effort, plan usage and + menu',
  anchorBlock.includes("const ANCHORED_POPOVERS = ['mbPop', 'effPop', 'limitPop', 'plusMenu'];"),
);
check(
  'a popover is placed as soon as it is unhidden, by any code',
  /new MutationObserver\(/.test(anchorBlock) && anchorBlock.includes("attributeFilter: ['hidden']"),
);
check(
  'placement is redone when the card or the window resizes',
  /new ResizeObserver\(/.test(anchorBlock) && anchorBlock.includes("addEventListener('resize'"),
);

// ===== model-picker.js, executed against a pretend page =====

// layout:
//   clipTop        top of the nearest ancestor that clips (overflow hidden)
//   cardH          card clientHeight
//   rowTop         #cpRight offsetTop in the card;  rowScreenTop   its top on screen
//   underTop       #cpUnder offsetTop (chips below the card), left out when there is none;
//   underScreenTop its top on screen
// Returns the two exported functions, the CSS variables the block writes, and the popovers.
function runOnFakePage(layout) {
  const cssVars = {};
  const pageBody = {};
  const clipper = {
    overflow: 'hidden',
    parentElement: pageBody,
    getBoundingClientRect: () => ({ top: layout.clipTop }),
  };
  const wrapper = {
    overflow: 'visible',
    parentElement: clipper,
    getBoundingClientRect: () => ({ top: 0 }),
  };
  const card = {
    clientHeight: layout.cardH,
    parentElement: wrapper,
    style: {
      setProperty: (name, value) => {
        cssVars[name] = value;
      },
    },
  };
  const positioned = (offsetTop, screenTop) => ({
    offsetTop,
    offsetParent: card,
    getBoundingClientRect: () => ({ top: screenTop }),
  });
  // Without #cpUnder the code is expected to fall back to the row.
  const chipsUnder =
    layout.underTop === undefined ? null : positioned(layout.underTop, layout.underScreenTop);
  const popovers = {};
  for (const id of POPOVER_IDS) popovers[id] = { hidden: id !== 'mbPop' };
  const elements = {
    hudVoice: card,
    cpRight: positioned(layout.rowTop, layout.rowScreenTop),
    cpUnder: chipsUnder,
    ...popovers,
  };
  const header = { getBoundingClientRect: () => ({ height: 52, bottom: 52 }) };
  const fakeDocument = {
    readyState: 'complete',
    body: pageBody,
    querySelector: (selector) => (selector === '.hud-top' ? header : null),
    addEventListener: () => {},
  };
  class NoopObserver {
    observe() {}
  }
  const exported = new Function(
    'byId',
    'document',
    'getComputedStyle',
    'window',
    'MutationObserver',
    'ResizeObserver',
    anchorBlock + '\nreturn { placePops: positionPopovers, anyPopOpen: somePopoverOpen };',
  )(
    (id) => elements[id] || null,
    fakeDocument,
    (el) => ({ overflowX: el.overflow, overflowY: el.overflow }),
    { addEventListener: () => {} },
    NoopObserver,
    NoopObserver,
  );
  return { exported, cssVars, popovers };
}

// The page from the report: 52px header, console view clipping from 52px, a 258px card whose chip
// row begins 210px down and is at 884px on screen.
let reported = null;
try {
  reported = runOnFakePage({ clipTop: 52, cardH: 258, rowTop: 210, rowScreenTop: 884 });
} catch (err) {
  check('the block runs', false, String(err));
}
if (reported) {
  reported.exported.placePops();
  const vars = reported.cssVars;
  check(
    'bottom is 6px above the chip row rather than the card (258 - 210 + 6 = 54px)',
    vars['--cp-pop-bottom'] === '54px',
    vars['--cp-pop-bottom'],
  );
  check(
    'room reaches from the row to the visible top minus gap and margin (884 - 6 - 52 - 8 = 818px)',
    vars['--cp-pop-room'] === '818px',
    vars['--cp-pop-room'],
  );
  check('somePopoverOpen() sees the open popover', reported.exported.anyPopOpen() === true);
  reported.popovers.mbPop.hidden = true;
  check('with every popover closed it reports none open', reported.exported.anyPopOpen() === false);
}

// When a box clips lower than the header, the popover has to fit under that box instead.
try {
  const deepClip = runOnFakePage({ clipTop: 300, cardH: 80, rowTop: 38, rowScreenTop: 500 });
  deepClip.exported.placePops();
  check(
    'the lowest clipping edge decides (500 - 6 - 300 - 8 = 186px)',
    deepClip.cssVars['--cp-pop-room'] === '186px',
    deepClip.cssVars['--cp-pop-room'],
  );
  const cramped = runOnFakePage({ clipTop: 52, cardH: 80, rowTop: 38, rowScreenTop: 120 });
  cramped.exported.placePops();
  check(
    'the room never drops under a minimum of 160px',
    cramped.cssVars['--cp-pop-room'] === '160px',
    cramped.cssVars['--cp-pop-room'],
  );
} catch (err) {
  check('the block runs on other layouts', false, String(err));
}

// A single-row card of 54px: row at 6px, chips 5px below its border (offsetTop 59) and at 754px
// on screen. Model, Effort and usage open 6px above the chips, over the card; the + menu still
// opens above the row inside the card.
try {
  const chipsBelow = runOnFakePage({
    clipTop: 52,
    cardH: 54,
    rowTop: 6,
    rowScreenTop: 701,
    underTop: 59,
    underScreenTop: 754,
  });
  chipsBelow.exported.placePops();
  const vars = chipsBelow.cssVars;
  check(
    "chip popovers end 6px above the chips (54 - 59 + 6 = 1px from the card's bottom)",
    vars['--cp-chip-pop-bottom'] === '1px',
    vars['--cp-chip-pop-bottom'],
  );
  check(
    'their room is measured up from the chips (754 - 6 - 52 - 8 = 688px)',
    vars['--cp-chip-pop-room'] === '688px',
    vars['--cp-chip-pop-room'],
  );
  check(
    "the + menu stays above the card's row (54 - 6 + 6 = 54px)",
    vars['--cp-pop-bottom'] === '54px',
    vars['--cp-pop-bottom'],
  );
} catch (err) {
  check('the block runs with chips under the card', false, String(err));
}
const chipBottomRule =
  '.hud-voice .mb-pop, .hud-voice .eff-pop { bottom: var(--cp-chip-pop-bottom, var(--cp-pop-bottom, calc(100% + 6px))); }';
check(
  'CSS: model and Effort (usage is an .eff-pop too) use the chip values, declared after the shared rule',
  STYLE_CSS.indexOf(chipBottomRule) > STYLE_CSS.indexOf(SHARED_BOTTOM_RULE) &&
    STYLE_CSS.includes(
      '.hud-voice .mb-pop { max-height: min(62vh, var(--cp-chip-pop-room, var(--cp-pop-room, 62vh))); }',
    ),
);

// ===== Team chat follows the same rule =====
const renderComposerSrc = firstMatch(TEAMS_JS, /function renderComposer\(\) \{[\s\S]*?\n\t\}\n/);
check(
  'Team chat: an open + menu is positioned once the composer has been drawn',
  /autoGrow\(boxEl\.querySelector\('\.tm-input'\)\);[\s\S]*?if \(state\.plusOpen\) positionPlusMenu\(boxEl\);/.test(
    renderComposerSrc,
  ),
);
check(
  'Team chat: the + menu ends 6px above the + button',
  /function positionPlusMenu\(boxEl\) \{[\s\S]*?menuEl\.style\.bottom = Math\.max\(0, boxEl\.clientHeight - progressBar\.offsetTop \+ 6\) \+ 'px';/.test(
    TEAMS_JS,
  ),
);
const abovePlusCalls = TEAMS_JS.match(/positionAbovePlus\(popEl, composerEl\);/g) || [];
check(
  'Team chat: folder and GitHub panels also open above the + button',
  abovePlusCalls.length === 2 && !TEAMS_JS.includes('window.innerHeight - resp.top'),
);

// ===== No long dashes in the new code =====
const cssBlock = firstMatch(
  STYLE_CSS,
  /\/\* In the composer card \(owner, 14\/11\/2026\)[\s\S]*?var\(--cp-pop-room, 60vh\)\); \}/,
);
check('style.css has the composer card block', !!cssBlock);
const longDashes = [String.fromCharCode(0x2014), String.fromCharCode(0x2013)];
check(
  'neither block contains an em or en dash',
  ![anchorBlock, cssBlock].some((text) => longDashes.some((dash) => text.includes(dash))),
);

if (failures) {
  console.log('\nFAIL - test_composer_pop_anchor: ' + failures);
  process.exit(1);
}
console.log('\nOK - test_composer_pop_anchor: all pass');
