/*
 * The "/" skill list of a team chat must not overlap (reported by the owner on 17/11/2026).
 *
 *   node tests/js/test_team_skill_menu_layout.js
 *
 * The suggestion box (.tm-sug) is a flex column with a maximum height. With eight skills its rows
 * shrank below their text and ran into each other, and a long skill name wrapped onto its
 * description. Rows keep their height; name and description stay one line each.
 */
'use strict';
const fs = require('fs');
const path = require('path');

const consoleCss = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'console.css'),
  'utf8',
);

let failureCount = 0;
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failureCount++;
}

// All declarations of rules whose selector list contains exactly `selector`, joined with ';'.
function declarationsFor(selector) {
  const bodies = [];
  for (const [, selectorList, body] of consoleCss.matchAll(/([^{}]+)\{([^}]*)\}/g)) {
    const selectors = selectorList
      .replace(/\/\*[\s\S]*?\*\//g, '')
      .split(',')
      .map((part) => part.trim());
    if (selectors.includes(selector)) bodies.push(body);
  }
  return bodies.join(';');
}

// True when `text` shows one-line-with-ellipsis truncation (`withHidden` also needs overflow).
const truncatesOnOneLine = (text, withHidden) =>
  /white-space:\s*nowrap/.test(text) &&
  /text-overflow:\s*ellipsis/.test(text) &&
  (!withHidden || /overflow:\s*hidden/.test(text));

const box = declarationsFor('.tm-sug');
check(
  'the box is a scrolling column with a maximum height',
  /flex-direction:\s*column/.test(box) && /max-height/.test(box) && /overflow-y:\s*auto/.test(box),
);
check(
  'a suggestion row never shrinks below its text (flex: none)',
  /flex:\s*none/.test(declarationsFor('.tm-sug-item')),
);
check(
  'a long skill name stays on one line, cut with ...',
  truncatesOnOneLine(declarationsFor('.tm-sug-skill .tm-sug-name'), true),
);
check(
  'the skill description stays on one line, cut with ...',
  truncatesOnOneLine(declarationsFor('.tm-sug-skill .tm-sug-role'), false),
);
check(
  'the text column may shrink so the ... can show',
  /min-width:\s*0/.test(declarationsFor('.tm-sug-text')),
);

if (failureCount) {
  console.log(`${failureCount} FAIL`);
  process.exit(1);
}
console.log('all ok');
