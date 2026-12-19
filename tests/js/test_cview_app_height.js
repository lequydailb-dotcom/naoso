/*
 * Teams inside the iPhone app showed a long empty band under the input.
 *
 *   node tests/js/test_cview_app_height.js
 *
 * The page layer (.cview) was pinned with bottom: 0, and in an app installed on an iPhone that
 * edge can sit well above the real bottom of the screen. On a phone the layer now takes the same
 * measured height as the main chat (--app-h, set by mobile-chat.js), while the keyboard rule
 * still takes precedence.
 */
'use strict';
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const consoleCss = fs.readFileSync(path.join(DASHBOARD, 'console.css'), 'utf8');
const mobileChat = fs.readFileSync(path.join(DASHBOARD, 'mobile-chat.js'), 'utf8');

let failureCount = 0;
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failureCount++;
}

// The phone media block that holds the page layer rule; there are several 860px blocks, so the
// search walks back from the rule itself to the nearest opening.
function phoneBlockWithPageLayer() {
  const ruleAt = consoleCss.search(/\n\s+\.cview \{ left: 0;/);
  const blockStart = consoleCss.lastIndexOf('@media (max-width: 860px) {', ruleAt);
  if (ruleAt < 0 || blockStart < 0) return '';
  return consoleCss.slice(blockStart, consoleCss.indexOf('\n@media', ruleAt));
}
const phoneBlock = phoneBlockWithPageLayer();
const pageLayerRule = (phoneBlock.match(/\n\s*\.cview \{([^}]*)\}/) || [])[1] || '';

check(
  'on a phone .cview takes the measured height instead of pinning the bottom edge',
  /bottom:\s*auto/.test(pageLayerRule) &&
    /height:\s*calc\(var\(--app-h,\s*100dvh\)\s*-\s*var\(--topbar-h\)\)/.test(pageLayerRule),
);
check(
  'the main chat uses that same measured height',
  /\.hud \{[^}]*height:\s*var\(--app-h, 100dvh\)/.test(phoneBlock),
);
check(
  'the keyboard rule still sizes the page layer to the visible area',
  /body\.kb-open \.cview \{[^}]*height:\s*calc\(var\(--vv-h/.test(consoleCss),
);
check(
  'mobile-chat.js still measures --app-h',
  mobileChat.includes("rootStyle.setProperty('--app-h'"),
);

if (failureCount) {
  console.log(`${failureCount} FAIL`);
  process.exit(1);
}
console.log('all ok');
