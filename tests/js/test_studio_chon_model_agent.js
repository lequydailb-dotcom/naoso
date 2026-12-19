/* The Agent model field (Studio) must be as complete as the main model picker.

       node tests/js/test_studio_chon_model_agent.js

   The ask: this field used to hard-code exactly two providers (Claude + ChatGPT).
   Getting it right takes three parts, and missing any one is a silent bug:

     1. Take the list from the SAME source as the main picker (/settings -> model.providers), so a
        provider connected on the Models page shows up here too, with no second place to edit.
     2. Filter on the `agent_ok` flag the server sends: the server can build an agent engine for only
        some providers, and offering more is an empty promise (the agent would quietly run Claude).
     3. The value must carry the PROVIDER, not only the model name: the same model name exists at two
        providers (gemini-2.5-pro under Gemini CLI and Gemini API), and storing the name alone forces
        the server to guess.

   A follow-up: the field's UI differed from the real model picker, with no search and no locking of
   models that cannot be chosen.
     4. No more bare <select>: it uses the SAME picker body as the model bar under the chat box
        (window.NaotaModelList in model-list.js), so it has search and locked providers.
     5. Providers WITHOUT a key are no longer filtered out; they show with a lock, drawn by
        model-list.js. Filtering on `configured` like the old version hid choices the user needs to see. */
const fs = require('fs');
const path = require('path');
const { napTruoc } = require('./_thu_tu_nap.js');

const repoRoot = path.join(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(repoRoot, 'dashboard', name), 'utf8');
const studioJs = readDashboard('studio.js');
const modelListJs = readDashboard('model-list.js');
const indexHtml = readDashboard('index.html');

const failed = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

// Cut out exactly the assistant editor (model choice, form building, editAgent), so nothing elsewhere
// in the file is matched by accident.
const editStart = studioJs.indexOf('// ---------- Assistant model choice ----------');
const editEnd = studioJs.indexOf('// ---------- Skill picker inside the assistant form', editStart);
const editAgent = studioJs.slice(editStart, editEnd > editStart ? editEnd : undefined);
const editAgentFn = editAgent.slice(editAgent.indexOf('async function editAgent('));
check(
  'editAgent found',
  editStart !== -1 && editAgentFn.length > 0 && editAgent.length > editAgentFn.length,
);
// Drop comment lines: canaries must look at RUNNING code, not at a note explaining why it was removed.
const editAgentCode = editAgent
  .split('\n')
  .filter((line) => !line.trim().startsWith('//'))
  .join('\n');

// The form's two background requests (skill list + /settings) live in loadFormSources(), which caches
// the result briefly because the Partners page rebuilds this form every time another assistant is
// clicked.
const formDataStart = studioJs.indexOf('async function loadFormSources(');
const formData = studioJs.slice(
  formDataStart,
  studioJs.indexOf('\n\tfunction forgetFormCache', formDataStart),
);

// ---------- 1. where the list comes from ----------
check(
  'editAgent gets its form data through loadFormSources()',
  formDataStart !== -1 && /Promise\.all\(\[loadFormSources\(\)/.test(editAgentFn),
);
check('reads /settings (the main picker source)', formData.indexOf("requestJson('/settings')") !== -1);
check(
  'reads /skills of the selected brain',
  /requestJson\(`\/skills\?brain=\$\{encodeURIComponent\(brain\)\}`\)/.test(formData) &&
    /const brain = currentBrain\(\);/.test(formData),
);
check(
  'the cache is keyed on the brain and expires',
  /formCache\.brain === brain/.test(formData) && /FORM_TTL/.test(formData),
);
check('walks model.providers', /\(settings\.model \|\| \{\}\)\.providers/.test(editAgent));
check(
  'CANARY: the two hard-coded providers Claude + ChatGPT are gone',
  editAgentCode.indexOf('provider=anthropic-cli') === -1,
);

// ---------- 2. filter on agent_ok, but NOT on configured ----------
check(
  'filters on agent_ok so no empty promises are offered',
  /filter\(\(p\) => p\.agent_ok\)/.test(editAgentCode),
);
check(
  'CANARY: no longer filters on `configured` (keyless providers must show with a lock)',
  editAgentCode.indexOf('p.agent_ok && p.configured') === -1,
);
check(
  'still knows which providers are connected, to pick the right lead line',
  /anyConnected: providers\.some\(\(p\) => p\.configured\)/.test(editAgentCode),
);

// ---------- 3. the value carries the provider ----------
check(
  'a provider::model separator constant exists',
  studioJs.indexOf("const MODEL_SEP = '::'") !== -1,
);
check(
  'each model row is joined with its provider',
  /return this\.model \? this\.provider \+ MODEL_SEP \+ this\.model : '';/.test(editAgent),
);
check(
  'saving splits it into model + model_provider',
  /const \{ provider, model \} = splitModelValue\(box\.querySelector\('#agModel'\)\.value\);/.test(
    editAgent,
  ) && /model,\s*model_provider: provider,/.test(editAgent),
);
check(
  'split at the first separator index (model names may contain / or :)',
  editAgent.indexOf('value.indexOf(MODEL_SEP)') !== -1,
);

// ---------- 4. the SAME picker body as the chat model bar ----------
check(
  'calls window.NaotaModelList.render instead of building a second copy',
  /window\.NaotaModelList\.render\(/.test(editAgentCode),
);
check(
  'CANARY: no <select> left for the agent model',
  editAgentCode.indexOf('<select id="agModel">') === -1,
);
check(
  'an element with id agModel remains for the save code to read (now a hidden input)',
  /id="agModel"/.test(editAgent) && editAgent.indexOf("box.querySelector('#agModel').value") !== -1,
);
// studio.js is lazy-loaded (listed in the naota-lazy block near the top of index.html), so its raw
// position no longer tells which runs first. The shared helper knows eager files run before lazy ones.
check(
  'model-list.js loads BEFORE studio.js in index.html',
  napTruoc('model-list.js', ['studio.js'], indexHtml),
);
check(
  'model-list.js also loads before model-picker.js (the chat bar shares it)',
  indexHtml.indexOf('/static/model-list.js') < indexHtml.indexOf('/static/model-picker.js'),
);

// ---------- 5. old agents and saved models keep working ----------
check(
  'an OLD agent that saved only a model name still finds its provider (no jump to Default)',
  /const providerOfModel = \(model\) =>/.test(editAgentCode) &&
    /agent\.model_provider\) \|\| providerOfModel\(model\)/.test(editAgentCode),
);
check(
  "a saved model whose provider was disconnected still says 'saved' (i18n key studio.saved_suffix)",
  editAgentCode.indexOf("t('studio.saved_suffix')") !== -1,
);
check(
  'the Default choice is still there (i18n key studio.model_default)',
  editAgentCode.indexOf("t('studio.model_default')") !== -1,
);

// ---------- 6. one failing provider does not kill the field; Codex still forces live ----------
// A network error during a BACKGROUND refresh keeps the old list; only with nothing yet is an empty
// array stored. Either way the error is swallowed, never thrown.
// Since 2026-11-13 the catch RETURNS the entry (the list in hand, otherwise an empty one) and a single
// place stores it; tests/js/test_model_list_empty_reason.js runs both cases for real.
check(
  "model-list.js swallows one provider's network error and returns an empty array",
  /\.catch\(\(\) => \{[\s\S]{0,400}c && c\.models\.length \? \{ models: c\.models, ts: Date\.now\(\), why: "" \} : \{ models: \[\], ts: Date\.now\(\), why: "" \}/.test(
    modelListJs,
  ),
);
check(
  'Codex still forces the live list (its catalogue is empty by design)',
  modelListJs.indexOf('pid === "openai-oauth" ? "&refresh=1"') !== -1,
);
check(
  'CANARY: studio no longer calls /provider/models itself (delegated to model-list.js, lazy)',
  editAgentCode.indexOf('/provider/models') === -1,
);

// ---------- 7. nothing connected: say so instead of a puzzling empty field ----------
check(
  'a lead line when no provider is connected (i18n key studio.model_none)',
  editAgentCode.indexOf("t('studio.model_none')") !== -1,
);

console.log();
if (failed.length) {
  console.log('THAT BAI ' + failed.length + ': ' + failed.join(', '));
  process.exit(1);
}
console.log('OK - test_studio_chon_model_agent: tat ca pass');
