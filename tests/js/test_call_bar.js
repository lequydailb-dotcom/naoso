// The call bar (call-bar.js) and the wiring behind "press the mic to start a call" (spec section 4).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { create, clock } = require('../../dashboard/call-bar.js');

const repoRoot = path.join(__dirname, '..', '..');
const readRepo = (rel) => fs.readFileSync(path.join(repoRoot, rel), 'utf8');

// A bare DOM element: just enough for call-bar.js to build its children and set attributes.
class FakeElement {
  constructor(tag) {
    this.tag = tag;
    this.className = '';
    this.textContent = '';
    this.hidden = false;
    this.children = [];
    this.dataset = {};
    this.attrs = {};
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  set innerHTML(_html) {
    this.children = [];
  }
  setAttribute(name, value) {
    this.attrs[name] = value;
  }
  getAttribute(name) {
    return this.attrs[name];
  }
}
const translate = (key, vars) => (vars && vars.tool ? `${key}(${vars.tool})` : key);

// ---------- 1. display, state, clock, buttons ----------
let now = 1000;
const intervalCallbacks = [];
const userActions = [];
const host = new FakeElement('div');
host.hidden = true;
const bar = create({
  el: host,
  document: { createElement: (tag) => new FakeElement(tag) },
  t: translate,
  now: () => now,
  setInterval: (callback) => intervalCallbacks.push(callback),
  clearInterval: () => {},
  onMute: (wanted) => userActions.push(['mute', wanted]),
  onHangup: () => userActions.push(['hangup']),
});
const [, engineLabel, stateLabel, clockLabel, muteButton, hangupButton] = host.children;

bar.show('ChatGPT Live');
assert.equal(host.hidden, false);
assert.equal(engineLabel.textContent, 'ChatGPT Live');
assert.equal(host.dataset.state, 'connecting');
assert.equal(stateLabel.textContent, 'call.connecting');
assert.equal(hangupButton.textContent, 'call.hangup');
assert.equal(clockLabel.textContent, '00:00');

now += 65000;
intervalCallbacks[0]();
assert.equal(clockLabel.textContent, '01:05', 'clock advances');

bar.setState('working', 'POS');
assert.equal(stateLabel.textContent, 'call.working(POS)');
bar.setState('working');
assert.equal(stateLabel.textContent, 'call.working_plain');
bar.setState('nonsense');
assert.equal(host.dataset.state, 'listening', 'unknown state falls back to listening');

muteButton.onclick();
assert.deepEqual(userActions.at(-1), ['mute', true]);
bar.setMuted(true);
assert.equal(host.dataset.state, 'muted');
assert.equal(muteButton.textContent, 'call.unmute');
assert.equal(muteButton.getAttribute('aria-pressed'), 'true');

hangupButton.onclick();
assert.deepEqual(userActions.at(-1), ['hangup']);
bar.hide();
assert.equal(host.hidden, true);
assert.equal(bar.isVisible(), false);
assert.equal(clock(3725), '1:02:05');

// ---------- 2. wiring in app.js / index.html / console.js ----------
const appJs = readRepo('dashboard/app.js');
const indexHtml = readRepo('dashboard/index.html');
const consoleJs = readRepo('dashboard/console.js');
assert.match(
  indexHtml,
  /<div class="call-bar" id="callBar" hidden><\/div>\s*<div class="transcript" id="chatArea"[^>]*>/,
  'call bar sits right above the chat',
);
assert.match(
  indexHtml,
  /call-bar\.js\?v=\d+"><\/script>\s*<script src="\/static\/app\.js/,
  'call-bar.js loads before app.js',
);
assert.match(
  consoleJs,
  /CHAT_NODE_IDS = \[['"]callBar['"], ['"]chatArea['"]/,
  'call bar follows the chat to the Chat page',
);
assert.ok(!/\.code === ['"]Space['"]/.test(appJs), 'Space no longer opens the mic');
assert.match(
  appJs,
  /if \(ev\.code === 'Escape'\) \{\s*\n[\s\S]{0,400}stopHandsFree\(\)/,
  'Esc still hangs up',
);
assert.match(appJs, /fetch\('\/voice\/call'\)/, 'mode comes from the call engine');
// Only a call's FIRST connection falls back to Basic; mid-call it retries and waits
// (test_voice_focus_app.js runs both cases).
assert.match(
  appJs,
  /if \(talkMode && !sawReady\)\s*return callConnected \? reconnectBroken\(wakePhrase, tryNo\) : fallBackToStandard\(\);/,
  'Live that cannot start falls back to Basic only before the call has connected',
);
assert.match(appJs, /voice\.muted = callMicMuted/, 'mute stops the basic path from reopening the mic');
assert.match(appJs, /refreshCallBar\(\);\s*\n\}/, 'orb updates also update the call bar');

const viDictionary = JSON.parse(readRepo('dashboard/i18n/vi.json'));
const enDictionary = JSON.parse(readRepo('dashboard/i18n/en.json'));
const callKeys = [
  'call.connecting',
  'call.listening',
  'call.speaking',
  'call.working',
  'call.working_plain',
  'call.waiting_wake',
  'call.reconnecting',
  'call.muted',
  'call.mute',
  'call.unmute',
  'call.hangup',
  'call.engine_basic',
  'call.engine_api',
  'call.fallback',
];
for (const key of callKeys) {
  assert.equal(typeof viDictionary[key], 'string', 'vi ' + key);
  assert.equal(typeof enDictionary[key], 'string', 'en ' + key);
}
assert.ok(
  !/song công/i.test(JSON.stringify(viDictionary)),
  'no "song công" in user-facing strings',
);
assert.ok(!/Space/.test(viDictionary['bar.mic']), 'mic tooltip no longer mentions Space');
console.log('OK - call bar');
