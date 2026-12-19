/*
 * Speech starts OFF and only the microphone can turn it on (dashboard/quick-settings.js).
 *
 *   node tests/js/test_tts_startup.js
 *
 * Runs once for each value ever stored in localStorage, to prove an old preference has no effect
 * any more. While the mic is off the Quick Settings switch must be LOCKED with an explanation: a
 * switch that can be flipped and then springs back looks broken.
 */
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const quickSettingsSource = fs.readFileSync(
  path.join(__dirname, '../../dashboard/quick-settings.js'),
  'utf8',
);

// Load quick-settings.js into a fresh fake page whose stored preference is `storedValue`.
function loadPage(storedValue) {
  const page = { stored: storedValue, stopCount: 0, micOn: false };
  page.toggle = {
    checked: true,
    disabled: false,
    title: '',
    addEventListener(eventName, handler) {
      this.onChange = handler;
    },
    removeAttribute(attribute) {
      if (attribute === 'title') this.title = '';
    },
  };
  page.globals = {
    window: { t: (key) => 'T:' + key },
    voice: {
      ttsEnabled: false,
      stopSpeaking() {
        page.stopCount++;
      },
    },
    handsFreeActive: () => page.micOn,
    localStorage: {
      getItem: () => page.stored,
      setItem(key, value) {
        page.stored = value;
      },
    },
    document: { readyState: 'complete', getElementById: () => page.toggle },
  };
  vm.runInNewContext(quickSettingsSource, page.globals);
  return page;
}

for (const storedValue of ['1', '0', null]) {
  const page = loadPage(storedValue);
  const { toggle } = page;
  const { voice, window: pageWindow } = page.globals;

  assert.strictEqual(voice.ttsEnabled, false);
  assert.strictEqual(toggle.checked, false);

  // Mic off: the switch is locked and says why, instead of springing back without a word.
  assert.strictEqual(toggle.disabled, true, 'switch is locked while the mic is off');
  assert.strictEqual(toggle.title, 'T:qs.tts_can_mic');
  toggle.checked = true;
  toggle.onChange();
  assert.strictEqual(voice.ttsEnabled, false, 'settings cannot enable speech while mic is off');
  assert.strictEqual(toggle.disabled, true);

  // Mic on: speech follows it and the switch unlocks.
  page.micOn = true;
  pageWindow.NaotaTts.set(true);
  assert.strictEqual(voice.ttsEnabled, true);
  assert.strictEqual(toggle.disabled, false, 'mic on unlocks the manual mute switch');
  assert.strictEqual(toggle.title, '');

  // Muting by hand with the mic still open stops speech, and the switch stays usable.
  pageWindow.NaotaTts.set(false);
  assert.strictEqual(voice.ttsEnabled, false);
  assert.ok(page.stopCount > 0);
  assert.strictEqual(toggle.disabled, false);

  assert.strictEqual(page.stored, storedValue, 'no longer writes the old preference key');
}
console.log('TTS starts off even with a saved enabled preference; follows mic activation.');
