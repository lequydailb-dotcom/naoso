// The shared agent editor offers a ChatGPT Live voice per agent and saves the choice.
// Run: node tests/js/test_agent_voice_picker.js (no browser or network needed).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const DASHBOARD = path.resolve(__dirname, '../..', 'dashboard');
const studioSource = fs.readFileSync(path.join(DASHBOARD, 'studio.js'), 'utf8');
const readDictionary = (lang) =>
  JSON.parse(fs.readFileSync(path.join(DASHBOARD, 'i18n', `${lang}.json`), 'utf8'));

// Snippets studio.js must carry, each with the reason it matters (all snippets of a row must be present).
const requiredSnippets = [
  [['id="agCallVoice"'], 'per-agent voice selector exists'],
  [["const current = (agent && agent.chatgpt_voice) || '';"], 'saved agent voice is read'],
  [["fields.chatgpt_voice = (box.querySelector('#agCallVoice') || {}).value"], 'selected voice is saved'],
  [
    ["if (agent && agent.system) return '';", 'if (!(agent && agent.system)) {'],
    'core does not get a misleading partner selector',
  ],
];
for (const [snippets, reason] of requiredSnippets) {
  assert.ok(
    snippets.every((snippet) => studioSource.includes(snippet)),
    reason,
  );
}

const voiceKeys = ['studio.call_voice', 'studio.call_voice_default', 'studio.call_voice_hint'];
for (const words of ['en', 'vi'].map(readDictionary)) {
  for (const key of voiceKeys) {
    assert.ok(words[key] && words[key].trim(), `missing translation: ${key}`);
  }
}

console.log('PASS: per-agent ChatGPT Live voice picker contract');
