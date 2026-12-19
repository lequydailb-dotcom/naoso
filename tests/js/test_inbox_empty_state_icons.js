/*
 * In the empty Chatbot inbox, only the illustration at the top is drawn large and faded.
 *
 *   node tests/js/test_inbox_empty_state_icons.js
 *
 * The sizing rule was written as `.ht-empty svg`, a descendant selector, so it also caught the
 * other icons in the block: the (i) help icon beside the sentence and the plug icon in the
 * "Add channel" button came out 34px wide and half transparent. On a phone the (i) then wrapped
 * under the sentence and the button looked broken. The rule now targets the direct child; this
 * file keeps it so and checks the nested icons are still nested.
 */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const consoleCss = fs.readFileSync(path.join(ROOT, 'dashboard/console.css'), 'utf8');
const conversationsSource = fs.readFileSync(path.join(ROOT, 'dashboard/conversations.js'), 'utf8');

const failures = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : `  [${detail}]`;
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}${note}`);
  if (!passed) failures.push(label);
}

// Each single selector that sizes an svg inside .ht-empty, paired with its declarations.
const svgRules = [];
for (const [, selectorList, declarations] of consoleCss.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
  const selectors = selectorList.replace(/\/\*[\s\S]*?\*\//g, '').split(',');
  for (const raw of selectors) {
    const selector = raw.trim();
    if (/\.ht-empty\b/.test(selector) && /svg$/.test(selector)) {
      svgRules.push({ selector, declarations });
    }
  }
}
const selectorList = JSON.stringify(svgRules.map((rule) => rule.selector));
const illustrationRules = svgRules.filter((rule) => /width:\s*34px/.test(rule.declarations));
const illustrationSelector = illustrationRules[0] && illustrationRules[0].selector;

check('there is one 34px illustration rule', illustrationRules.length === 1, selectorList);
check(
  'that rule targets the direct child only',
  illustrationRules.length === 1 && /^\.ht-empty\s*>\s*svg$/.test(illustrationSelector),
  illustrationSelector,
);
check(
  'no descendant rule enlarges or fades every svg in the block',
  !svgRules.some((rule) => /^\.ht-empty\s+svg$/.test(rule.selector)),
  selectorList,
);

// The nested icons being protected are still there, and the illustration is still first.
const emptyStart = conversationsSource.search(
  /listEl\.innerHTML =\s*'<div class="ht-empty">' \+\s*ic\('messages-square'\)/,
);
check('the empty inbox starts with the illustration as a direct child', emptyStart !== -1);
const emptyMarkup = conversationsSource.slice(emptyStart, emptyStart + 1200);
check(
  'the help icon sits inside the sentence',
  /'<b>'[^;]*infoBtn\(\)[^;]*'<\/b>'/.test(emptyMarkup),
);
check(
  'the Add channel button has its own icon',
  /class="s-btn ht-mo-kenh"[^;]*ic\('plug'\)/.test(emptyMarkup),
);
check(
  'the sentence and its help icon share one centred line',
  /\.ht-empty b\s*\{[^}]*display:\s*inline-flex[^}]*align-items:\s*center/.test(consoleCss),
);

console.log();
if (failures.length) {
  console.log(`FAILED ${failures.length}: ${failures.join(', ')}`);
  process.exit(1);
}
console.log('OK - test_inbox_empty_state_icons: all pass');
