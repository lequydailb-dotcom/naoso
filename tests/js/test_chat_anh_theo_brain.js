/*
 * Images in a message resolve against the brain OF THE CONVERSATION, not the brain picked now.
 *
 *   node tests/js/test_chat_anh_theo_brain.js
 *
 * A real user reported that images and documents in the chat vanished after switching away and
 * back, as if the chat had deleted what it sent.
 *
 * Naota never deleted them. Image paths in a message are relative ("attachments/x.png") and carry
 * no brain, and every render joined them to the brain selected in the toolbar. Reopening an old
 * conversation while another brain was selected pointed the URL at the wrong place, the <img>
 * hit onerror, and it was swapped for a grey box that looked like a deleted image.
 *
 * Pinned here: a given brain is used, no brain keeps the old behaviour, and the brain of one
 * render never leaks into the next.
 */
const { mdToHtml } = require('../../dashboard/chat-render.js');

const failures = [];
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failures.push(label);
}

// The decoded brain= value of the first file URL in the HTML, or null.
function brainIn(html) {
  const found = /brain=([^&"]*)/.exec(html);
  return found ? decodeURIComponent(found[1]) : null;
}

const SELECTED_BRAIN = 'brains/Brain Default';
const CHAT_BRAIN = 'brains/My Second Brain';
global.currentBrainPath = () => SELECTED_BRAIN;

const IMAGE_FILE = 'attachments/naota-img-20260730-195818-65ea9f.png';
const MARKDOWN_IMAGE = `![so do](${IMAGE_FILE})`;
const WIKILINK_IMAGE = `![[${IMAGE_FILE}]]`;

// 1. Without a brain argument nothing changes: a new message uses the selected brain.
const noBrain = mdToHtml(MARKDOWN_IMAGE);
check('no brain given -> the selected brain is used', brainIn(noBrain) === SELECTED_BRAIN);
check('an img tag still comes out', noBrain.includes('<img') && noBrain.includes('/files/raw?'));

// 2. With the conversation's brain, that brain is used.
const withBrain = mdToHtml(MARKDOWN_IMAGE, CHAT_BRAIN);
check(
  'brain given -> the image points at the conversation brain',
  brainIn(withBrain) === CHAT_BRAIN,
);
check('the relative path is kept', withBrain.includes('naota-img-20260730-195818-65ea9f.png'));
// Wikilink images ![[...]] follow the same brain, not only the markdown syntax.
check(
  'a wikilink image follows the conversation brain too',
  brainIn(mdToHtml(WIKILINK_IMAGE, CHAT_BRAIN)) === CHAT_BRAIN,
);
// A document link is a relative path as well, so it follows the same brain.
check(
  'a document link follows the conversation brain too',
  brainIn(mdToHtml('[Bao cao.pdf](exports/bao-cao.pdf)', CHAT_BRAIN)) === CHAT_BRAIN,
);

// 3. Nothing leaks into the next render: the module-level brain must be restored.
mdToHtml(MARKDOWN_IMAGE, CHAT_BRAIN);
check(
  'CANARY: the next render does not keep the previous brain',
  brainIn(mdToHtml(MARKDOWN_IMAGE)) === SELECTED_BRAIN,
);
// A render that throws half-way is the riskier case: it must restore the brain as well.
try {
  mdToHtml(null, CHAT_BRAIN);
} catch (ignored) {
  // Only the state left behind matters here.
}
check(
  'CANARY: a render that throws does not leave the brain stuck',
  brainIn(mdToHtml(MARKDOWN_IMAGE)) === SELECTED_BRAIN,
);

// 4. An empty or null brain counts as none; an empty "brain=" must never be produced.
check(
  'empty brain -> falls back to the selected brain',
  brainIn(mdToHtml(MARKDOWN_IMAGE, '')) === SELECTED_BRAIN,
);
check(
  'null brain -> falls back to the selected brain',
  brainIn(mdToHtml(MARKDOWN_IMAGE, null)) === SELECTED_BRAIN,
);

// 5. Outside URLs get no brain; only vault paths need one.
const outside = mdToHtml('![ngoai](https://example.com/a.png)', CHAT_BRAIN);
check(
  'an outside image URL is left alone, no /files/raw added',
  outside.includes('src="https://example.com/a.png"') && !outside.includes('files/raw'),
);

if (failures.length) {
  console.log(`\nFAIL - test_chat_anh_theo_brain: ${failures.length} loi: ${failures.join(', ')}`);
  process.exit(1);
}
console.log('\nOK - test_chat_anh_theo_brain: tat ca pass');
