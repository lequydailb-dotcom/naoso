// On the Team page every explanation moves into its (i) tip, team description included
// (anh Vương: "gập nốt dòng giải thích và mô tả ở tên của nhóm ấy").
//
//     node tests/js/test_team_info_tips.js
//
// The real render functions of dashboard/teams.js are called. Node has no info-tip.js, so
// infoBody() falls back to an open <div class="info-body"> block. Each help text has to appear
// inside such a block and never as a visible line elsewhere.
'use strict';
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(path.join(__dirname, '..', '..'), 'dashboard');
const readText = (...parts) => fs.readFileSync(path.join(dashboardDir, ...parts), 'utf8');
const teams = require(path.join(dashboardDir, 'teams.js'));
const teamsSource = readText('teams.js');
const viDict = JSON.parse(readText('i18n', 'vi.json'));
const enDict = JSON.parse(readText('i18n', 'en.json'));

let failureCount = 0;
function check(label, passed, detail) {
  const extra = passed || !detail ? '' : '  ' + String(detail).slice(0, 400);
  console.log((passed ? 'ok   ' : 'FAIL ') + label + extra);
  if (!passed) failureCount++;
}

// In Node teams.js renders with the Vietnamese dictionary; this gives a key's text escaped the
// same way teams.js escapes it, so it can be searched for in the HTML.
const HTML_ESCAPES = [
  [/&/g, '&amp;'],
  [/</g, '&lt;'],
  [/>/g, '&gt;'],
  [/"/g, '&quot;'],
  [/'/g, '&#39;'],
];
function drawnText(key) {
  return HTML_ESCAPES.reduce(
    (text, [pattern, entity]) => text.replace(pattern, entity),
    String(viDict[key]),
  );
}

const INFO_BLOCK = /<div class="info-body"[^>]*>([\s\S]*?)<\/div>/g;
function insideTip(html, needle) {
  return [...html.matchAll(INFO_BLOCK)].some((block) => block[1].includes(needle));
}
function visibleOutsideTip(html, needle) {
  return html.replace(/<div class="info-body"[^>]*>[\s\S]*?<\/div>/g, '').includes(needle);
}
// The help text for `key` is in a tip and nowhere else.
function onlyInTip(html, key) {
  const text = drawnText(key);
  return insideTip(html, text) && !visibleOutsideTip(html, text);
}

const sampleTeam = {
  id: 'tm_x',
  name: 'Shop',
  description: 'Sells online',
  members: [],
  caps: {},
  leader_key: 'a',
  authority: { authority: true, caps: {} },
  mandate: null,
};

// Reply log: what counts as a turn is explained in the tip.
const turnsHtml = teams.turnsHtml([], sampleTeam);
check('reply log keeps its note in the tip', onlyInTip(turnsHtml, 'teams.turns_note'), turnsHtml);

// Authority card: the scope sentence goes in the tip next to the title.
const leaderTeam = { ...sampleTeam, members: [{ agent_key: 'a', slug: 'a', name: 'A' }] };
const authorityHtml = teams.authorityHtml(leaderTeam);
check(
  'authority keeps its scope in the tip',
  onlyInTip(authorityHtml, 'teams.auth.scope'),
  authorityHtml,
);

// Mandate form: source-writing help sits in the tip by the Sources label; the label must still
// target the textarea, not the (i) button nested inside it.
const mandateHtml = teams.mandateHtml({ mandate: null }, true);
check(
  'mandate keeps sources help in the tip',
  onlyInTip(mandateHtml, 'teams.md.sources_help'),
  mandateHtml,
);
check(
  'mandate label is tied to its textarea, not to the (i) button inside it',
  /<label class="tm-field" for="tm-md-sources">/.test(mandateHtml) &&
    /<textarea id="tm-md-sources" name="tm-md-sources"/.test(mandateHtml),
  mandateHtml,
);

// Since 17/11/2026 the Team tab has no Advanced section, so its note must not show up at all.
const teamTabHtml = teams.teamTabHtml(sampleTeam, {});
check(
  'advanced section is gone and its note is not drawn loose',
  !teamTabHtml.includes(drawnText('teams.advanced_note')),
  teamTabHtml,
);

// infoTabMarkup is not exported, so read its source: the description sits in the tip beside the
// name, and the files and links headings each carry their own help tip.
const infoStart = teamsSource.indexOf('function infoTabMarkup(tm)');
const infoTabSource = teamsSource.slice(
  infoStart,
  teamsSource.indexOf('\n\tfunction ', infoStart + 10),
);
check(
  'info panel puts the description in a tip beside the name, not on a line below',
  infoTabSource.includes("(tm.description ? infoButton() : '')") &&
    infoTabSource.includes('(tm.description ? infoBlock(escapeHtml(tm.description)') &&
    !/'<span class="tm-sub">'\s*\+\s*escapeHtml\(tm\.description\)/.test(infoTabSource),
);
check(
  'files and links headings in the info panel have help tips',
  infoTabSource.includes("infoBlock(escapeHtml(tr('teams.info_files_help')))") &&
    infoTabSource.includes("infoBlock(escapeHtml(tr('teams.info_links_help')))"),
);

// Both dictionaries: help moved to its own key, and the empty-state lines are short.
const infoKeys = [
  'teams.info_files_help',
  'teams.info_links_help',
  'teams.info_no_files',
  'teams.info_no_links',
];
for (const key of infoKeys) {
  check(
    'vi and en both define ' + key,
    typeof viDict[key] === 'string' && typeof enDict[key] === 'string',
  );
}
const emptyLineKeys = ['teams.info_no_files', 'teams.info_no_links'];
check(
  'empty files and links lines are one short sentence',
  [viDict, enDict].every((dict) => emptyLineKeys.every((key) => dict[key].length <= 30)),
);

if (failureCount) {
  console.log('\n' + failureCount + ' FAILED');
  process.exit(1);
}
console.log('\nOK - team page explanations live in the (i)');
