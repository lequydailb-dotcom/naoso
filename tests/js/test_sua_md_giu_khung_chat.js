/* Desktop Chat page, .md file opened from the Folders tab: the editor takes the LEFT side and
   the chat shrinks into a RIGHT column like the Naota screen, conversation on top and the input
   along the bottom. (An earlier vertical stack put the chat ABOVE the editor because of DOM
   order, which read backwards.) A button folds the right column away and the choice is
   remembered. Narrow screens keep the old behaviour, editor only, since there is no room.

       node tests/js/test_sua_md_giu_khung_chat.js
*/
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const consoleSource = fs.readFileSync(path.join(dashboardDir, 'console.js'), 'utf8');
const indexHtml = fs.readFileSync(path.join(dashboardDir, 'index.html'), 'utf8');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// Only the Chat page stylesheet (_injectChatCss) is searched, so the Files page rule
// .fm-page.edit-on, which still hides its browser pane, cannot produce a false match.
const cssStart = consoleSource.indexOf('function _injectChatCss()');
const cssEnd = consoleSource.indexOf('function _neoCuon', cssStart);
const chatCss = consoleSource.slice(cssStart, cssEnd);
check('_injectChatCss found', cssStart !== -1 && cssEnd > cssStart);

const cssHas = (rule) => chatCss.indexOf(rule) !== -1;
const cssLacks = (rule) => chatCss.indexOf(rule) === -1;
const consoleHas = (text) => consoleSource.indexOf(text) !== -1;

// ---- Desktop layout: editor left, conversation right, input spanning the bottom
check(
  'edit-on on desktop becomes a two-column grid (editor + conversation column)',
  /\.chatpage-main\.edit-on\{ display:grid;[\s\S]{0,160}grid-template-columns:minmax\(0,1fr\) 340px/.test(
    chatCss,
  ),
);
check(
  'editor sits in the LEFT column',
  cssHas('.chatpage-main.edit-on > .chatpage-edit{ grid-row:2; grid-column:1'),
);
check(
  'the slot dissolves into the grid (display:contents) so each child gets its own cell',
  cssHas('.chatpage-main.edit-on > .chatpage-slot{ display:contents; }'),
);
check(
  'conversation sits in the right column',
  cssHas('.chatpage-main.edit-on > .chatpage-slot > .transcript{ grid-row:2; grid-column:2'),
);
check(
  'input spans the FULL width at the bottom (not squeezed into 340px)',
  cssHas('.chatpage-main.edit-on > .chatpage-slot > .hud-voice{ grid-row:6; grid-column:1 / -1; }'),
);
// The background-work pill now lives in the header status line, so it has no row here.
check(
  'model bar and file chips also span the bottom like the Naota screen',
  cssHas(
    '.chatpage-main.edit-on > .chatpage-slot > .model-bar{ grid-row:5; grid-column:1 / -1; }',
  ) &&
    cssHas(
      '.chatpage-main.edit-on > .chatpage-slot > .attach-bar{ grid-row:4; grid-column:1 / -1; }',
    ) &&
    cssLacks('.chatpage-slot > .bg-strip'),
);
check(
  "the slot's 900px cap is lifted in this mode",
  cssHas('.chatpage-main.edit-on > .chatpage-slot > *{ max-width:none; }'),
);
check(
  'title bar spans both columns',
  cssHas('.chatpage-main.edit-on > .chatpage-bar{ grid-row:1; grid-column:1 / -1; }'),
);

// ---- Fold button for the right column (folds to the right, remembered)
check(
  'CSS has the fold button .cedit-thu-btn and the reopen button .cedit-expand',
  cssHas('.cedit-thu-btn') && cssHas('.cedit-expand'),
);
check(
  'folded: the conversation column shrinks to a 44px strip',
  cssHas('.chatpage-main.edit-on.echat-thu{ grid-template-columns:minmax(0,1fr) 44px; }'),
);
check(
  'folding hides only the conversation; the input still spans (the slot is not display:none)',
  /\.chatpage-main\.edit-on\.echat-thu > \.chatpage-slot > \.transcript,\s*\.chatpage-main\.edit-on\.echat-thu > \.chatpage-slot > \.cedit-thu-btn\{ display:none; \}/.test(
    chatCss,
  ),
);
check(
  'icon is mirrored into panel-right (the icon set has no panel-right)',
  /\.cedit-thu-btn svg, \.cedit-expand svg\{ transform:scaleX\(-1\); \}/.test(chatCss),
);
check(
  'JS adds the button and remembers it in localStorage naota_editchat_thu',
  /localStorage\.setItem\(['"]naota_editchat_thu['"]/.test(consoleSource) &&
    /const (\w+) = document\.createElement\(['"]button['"]\);\s*\1\.className = ['"]cedit-thu-btn['"]/.test(
      consoleSource,
    ),
);

// ---- Narrow screens keep the old way, and the Files page is unaffected
check(
  'narrow screens still hide the chat (no room)',
  /@media \(max-width:860px\)\{[\s\S]{0,200}\.chatpage-main\.edit-on > \.chatpage-slot\{ display:none; \}/.test(
    chatCss,
  ),
);
check(
  'editor is shown while edit-on',
  cssHas('.chatpage-main.edit-on > .chatpage-edit{ display:flex; }'),
);
check(
  'Files page unaffected (fm-page still hides its browser pane)',
  consoleHas('.fm-page.edit-on>.fm-browse{display:none}'),
);
const consoleVersion = Number((indexHtml.match(/console\.js\?v=(\d+)/) || [])[1] || 0);
check('console.js ?v= bumped (>= 114)', consoleVersion >= 114);

console.log();
if (failed.length) {
  console.log('FAILED ' + failed.length + ': ' + failed.join(', '));
  process.exit(1);
}
console.log('OK - test_sua_md_giu_khung_chat: all passed');
