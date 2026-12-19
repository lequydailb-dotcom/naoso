/*
 * A second "response" frame must NOT make the speaker read the answer a second time.
 *
 *   node tests/js/test_response_tts_resend.js
 *
 * The second frame is the corrected copy sent after the NAOTA_LESSON line of an assistant session
 * on the Cộng sự page is stripped. The server first sends a "response" frame with the RAW text
 * (lesson line included), then another one with the clean text and "tts": false so the bubble is
 * redrawn with the right words.
 *
 * The "response" branch of app.js ends with a FALLBACK voice.speak() for engines that only speak
 * once (API keys, assistant sessions...). The `t.spoke` flag was only set from the "stream"
 * branch (docCum), never by that fallback, so the second frame called speak() again: the speech
 * was cut off and restarted from the top. app.js must therefore:
 *   1. set t.spoke = true right after the fallback voice.speak(), so later frames of the SAME
 *      turn stay silent;
 *   2. skip the whole TTS block (docCum and speak) when data.tts === false, the same way the
 *      "stream" branch already honours data.tts !== false.
 */
const fs = require('fs');
const path = require('path');

// app.js contains NUL bytes (inlined SVG icons). Reading it as utf8 still yields text that string
// search and regexes handle, which is how the other tests in tests/js/ read it too.
const appSource = fs.readFileSync(path.join(__dirname, '../../dashboard/app.js'), 'utf8');

const failures = [];
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failures.push(label);
}

// Locate the "response" branch: from its own else-if to the "error" branch that follows it.
const branchStart = appSource.indexOf("else if (pkt.type === 'response')");
check('the data.type === "response" branch was found', branchStart !== -1);
const branchEnd = appSource.indexOf("else if (pkt.type === 'error')", branchStart);
check('its end (the next "error" branch) was found', branchEnd !== -1 && branchEnd > branchStart);
const responseBranch = appSource.slice(branchStart, branchEnd);

// Rule 2 above: data.tts === false turns the TTS block off, as in the "stream" branch.
check(
  'CANARY: the TTS block of the response branch is gated on data.tts !== false',
  /voice\.ttsEnabled\s*&&\s*run\s*&&\s*pkt\.tts\s*!==\s*false/.test(responseBranch),
);

// Rule 1 above. The pattern matches `if (!t.spoke && finalText) ... voice.speak(finalText) ...
// t.spoke = true` whether the body is braced or chained with &&; all that matters is that the
// flag is set AFTER the call within that one statement.
const fallbackSpeak =
  /if\s*\(!run\.spoke\s*&&\s*answerText\)\s*\{?\s*voice\.speak\(answerText\);\s*run\.spoke\s*=\s*true;/;
check(
  'CANARY: the fallback voice.speak(finalText) sets t.spoke = true in the same statement',
  fallbackSpeak.test(responseBranch),
);

if (failures.length) {
  console.log(`\nFAIL - test_response_tts_resend: ${failures.length} lỗi: ${failures.join(', ')}`);
  process.exit(1);
}
console.log('\nOK - test_response_tts_resend: tất cả pass');
