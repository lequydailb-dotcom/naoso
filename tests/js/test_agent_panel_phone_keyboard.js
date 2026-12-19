/* "Bàn với Agent" on a phone while the on-screen keyboard is open.

       node tests/js/test_agent_panel_phone_keyboard.js

   Before the fix the panel kept all of its rows while the owner typed. The composer
   was pushed under the keyboard and cut off, the caret ended up in the hidden part,
   the message list lost sight of the newest message, and iOS scrolled the whole page
   hunting for the caret, so taps missed their buttons and the page seemed frozen.
   The checks below hold that fix in place. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (fileName) => fs.readFileSync(path.join(dashboardDir, fileName), 'utf8');
const agentChatJs = readDashboard('inbox-agent-chat.js');
const inboxCss = readDashboard('inbox-v5.css');

let failureCount = 0;
function check(label, passed, detail) {
  const suffix = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failureCount++;
}

// The phone-only block of inbox-v5.css (max-width: 900px) that carries the agent
// panel's keyboard rules; '' when the block is missing.
function phoneMediaBlock() {
  const opener = '@media (max-width: 900px) {\n  .ib-v5 .ht-info.ag-on { width: 100%; }';
  const from = inboxCss.indexOf(opener);
  if (from < 0) return '';
  return inboxCss.slice(from, inboxCss.indexOf('\n}\n', from));
}
const phoneCss = phoneMediaBlock();
check('agent panel has its phone media block', phoneCss.length > 0);

// While typing with the keyboard up, only the name, the messages and the box remain.
const hiddenWhileTyping = [
  '.ag-ctx',
  '.ag-chips',
  '.ag-modes',
  '.ag-foot',
  '.ag-head small',
  '.ag-head .ag-swap',
];
for (const selector of hiddenWhileTyping) {
  check(
    'keyboard open and typing hides ' + selector,
    phoneCss.includes('body.kb-open .ag-pane.is-typing ' + selector),
  );
}
check(
  'keyboard open and typing hides the tab row of the panel',
  phoneCss.includes('body.kb-open .ht-info.ag-on:has(> .ag-pane.is-typing) > .ib-ih-tabs'),
);
check(
  'these rules need body.kb-open, so a desktop is never affected',
  !/^\s*\.ag-pane\.is-typing/m.test(inboxCss),
);

// The box shrinks to fit the screen that is left, which keeps the caret in view.
check(
  'every inbox reply box is limited to part of the visible height with the keyboard open',
  /body\.kb-open \.ib-v5 \.ib-cin textarea \{ max-height: max\(72px, calc\(var\(--vv-h, 100dvh\) \* 0\.28\)\); \}/.test(
    phoneCss,
  ),
);
// Specificity: body.kb-open .ib-v5 .ib-cin textarea is (0,3,2) and outranks
// .ib-v5 .ib-cin textarea at (0,2,1), whatever order the sheets load in.
check(
  'that limit outranks the 200px rule of the compact sheet',
  /\.ib-v5 \.ib-cin textarea \{[^}]*max-height: 200px/.test(readDashboard('inbox-compact.css')),
);

// The is-typing flag and the scroll-follow logic both live inside wireComposer(), the composer
// and message-list wiring that runs up to the call section after it.
const wireSource = agentChatJs.slice(
  agentChatJs.indexOf('\tfunction wireComposer(box, c, area) {'),
  agentChatJs.indexOf(
    '// ---------------------------------------------------------------- calling the agent',
  ),
);
check(
  'focusing the box puts .is-typing on the pane',
  /area\.addEventListener\('focus', function \(\) \{\s*clearTimeout\(box\._typingOff\);\s*box\.classList\.add\('is-typing'\);\s*\}\);/.test(
    wireSource,
  ),
);
check(
  'flag is dropped a little after blur, so Send does not jump under the finger',
  /area\.addEventListener\('blur'[\s\S]{0,160}setTimeout\(function \(\) \{\s*box\.classList\.remove\('is-typing'\);\s*\}, 300\)/.test(
    wireSource,
  ),
);

// The message list keeps following the newest message.
check(
  'list records whether it was scrolled to the bottom',
  /list\._atEnd = list\.scrollHeight - list\.scrollTop - list\.clientHeight < 80;/.test(wireSource),
);
check(
  'a shrinking list stays at the bottom unless a reply card is open for editing',
  /new ResizeObserver\(function \(\) \{[\s\S]{0,200}if \(!list\._atEnd \|\| \(isCardEditor\(active\) && list\.contains\(active\)\)\) return;\s*list\.scrollTop = list\.scrollHeight;/.test(
    wireSource,
  ) &&
    /return !!\(node && node\.classList && node\.classList\.contains\('ag-edit'\)\);/.test(
      agentChatJs,
    ),
);

if (failureCount) {
  console.log('\n' + failureCount + ' FAIL');
  process.exit(1);
}
console.log('\nOK - test_agent_panel_phone_keyboard: every check passed');
