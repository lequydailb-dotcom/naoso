/* Theme: dark, light, or Auto (light by day, dark by night on a schedule).

   Run:  node tests/js/test_theme_schedule.js

   Everything here executes the shipped code instead of reading it:
   1. dashboard/theme.js runs inside a hand-made window/document with a clock we move ourselves,
      so we can walk across the morning and evening switch points, overnight schedules,
      a schedule where both times are equal, a corrupted saved schedule, the 30 second poll and
      the top-bar button that turns Auto back into a manual pick.
   2. index.html carries a one-line script that paints the theme before any CSS loads. It must
      reach the same verdict as theme.js at every minute of the day, otherwise every page load
      in Auto mode flickers into the wrong tone first. Only this test would notice.
   3. console.js renders the Settings card (three choices, two time inputs), and every label it
      asks for must exist in both language files. */
const fs = require('fs');
const path = require('path');

const REPO = path.resolve(__dirname, '..', '..');
const readRepoFile = (...parts) => fs.readFileSync(path.join(REPO, ...parts), 'utf8');

const failedLabels = [];
function expect(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failedLabels.push(label);
}

// A Date whose no-argument form reads the current time from a callback we control.
function dateFrozenAt(readNow) {
  return class ControlledDate extends Date {
    constructor(...args) {
      if (args.length) super(...args);
      else super(readNow());
    }
  };
}

// Small event registry: on(type, fn) and emit(type, event).
function eventHub() {
  const byType = {};
  return {
    on(type, handler) {
      if (!byType[type]) byType[type] = [];
      byType[type].push(handler);
    },
    emit(type, event) {
      for (const handler of byType[type] || []) handler(event);
    },
  };
}

// Loads theme.js against fake browser objects. `saved` doubles as localStorage, `clock.now`
// is the epoch ms the page believes it is.
function loadTheme(saved, clock) {
  const htmlAttrs = {};
  const windowEvents = eventHub();
  const documentEvents = eventHub();
  const pollers = [];
  const dispatched = [];

  const themeColorMeta = {
    attrs: {},
    setAttribute(name, value) {
      this.attrs[name] = value;
    },
  };
  const toggleButton = {
    attrs: {},
    title: '',
    setAttribute(name, value) {
      this.attrs[name] = value;
    },
    addEventListener(type, handler) {
      this.click = handler;
    },
  };
  const htmlElement = {
    getAttribute: (name) => (name in htmlAttrs ? htmlAttrs[name] : null),
    setAttribute: (name, value) => {
      htmlAttrs[name] = String(value);
    },
    removeAttribute: (name) => {
      delete htmlAttrs[name];
    },
  };
  const fakeDocument = {
    documentElement: htmlElement,
    readyState: 'complete',
    hidden: false,
    head: { appendChild() {} },
    querySelector: (selector) => (selector.includes('theme-color') ? themeColorMeta : null),
    getElementById: (id) => (id === 'themeToggle' ? toggleButton : null),
    createElement: () => themeColorMeta,
    addEventListener: documentEvents.on,
  };
  const fakeWindow = {
    addEventListener: windowEvents.on,
    dispatchEvent: (event) => {
      dispatched.push(event);
      windowEvents.emit(event.type, event);
    },
  };
  class FakeCustomEvent {
    constructor(type, init) {
      this.type = type;
      this.detail = init && init.detail;
    }
  }
  const fakeStorage = {
    getItem: (key) => (key in saved ? saved[key] : null),
    setItem: (key, value) => {
      saved[key] = String(value);
    },
  };
  const recordInterval = (handler, ms) => {
    pollers.push({ fn: handler, ms });
    return pollers.length;
  };

  const runThemeScript = new Function(
    'window',
    'document',
    'localStorage',
    'CustomEvent',
    'Date',
    'setInterval',
    readRepoFile('dashboard', 'theme.js'),
  );
  runThemeScript(
    fakeWindow,
    fakeDocument,
    fakeStorage,
    FakeCustomEvent,
    dateFrozenAt(() => clock.now),
    recordInterval,
  );

  return {
    api: fakeWindow.naotaTheme,
    button: toggleButton,
    meta: themeColorMeta,
    saved,
    dispatched,
    pollers,
    isLight: () => htmlElement.getAttribute('data-theme') === 'light',
    tick: () => pollers[0].fn(),
    emitWindow: (type, event) => windowEvents.emit(type, event || {}),
    emitDocument: (type) => documentEvents.emit(type, {}),
  };
}

// Epoch ms for a fixed day (4 Oct 2026) at hour:minute local time.
const clockAt = (hour, minute) => new Date(2026, 9, 4, hour, minute || 0).getTime();
const themeAt = (saved, hour) => loadTheme(saved, { now: clockAt(hour) });

// ---------- first run and manual choices ----------
// NAOTA 1.0.0 changed the default: a device with no saved choice stays light. Auto is opt-in.
{
  const page = themeAt({}, 12);
  expect('nothing saved -> mode is light', page.api.mode() === 'light');
  expect('nothing saved -> light at midday', page.isLight());
  expect('nothing saved -> storage untouched until a pick', !('naota.theme' in page.saved));
  expect('nothing saved -> still light at 22:00', themeAt({}, 22).isLight());
  expect('saved Auto -> dark at 22:00', !themeAt({ 'naota.theme': 'auto' }, 22).isLight());
  expect('saved dark -> stays dark at midday', !themeAt({ 'naota.theme': 'dark' }, 12).isLight());

  const savedAutoNight = () => themeAt({ 'naota.theme': 'auto' }, 22);
  expect(
    'saved Auto is honoured: dark at 22:00 and mode reads auto',
    !savedAutoNight().isLight() && savedAutoNight().api.mode() === 'auto',
  );
  expect(
    'built-in schedule is light 06:00, dark 18:00',
    JSON.stringify(page.api.schedule()) === '{"light":"06:00","dark":"18:00"}',
  );

  page.api.setMode('light');
  expect(
    'setMode(light) paints light and saves it',
    page.isLight() && page.saved['naota.theme'] === 'light',
  );
  expect('theme-color meta turns white for light', page.meta.attrs.content === '#ffffff');

  page.api.setMode('bogus');
  expect(
    'an unknown mode is stored as auto',
    page.saved['naota.theme'] === 'auto' && page.isLight(),
  );
}
{
  // Older builds had a third tone called 'dim'; it now maps to dark.
  const legacy = themeAt({ 'naota.theme': 'dim' }, 12);
  expect(
    "legacy 'dim' is rewritten to dark",
    legacy.saved['naota.theme'] === 'dark' && !legacy.isLight(),
  );
}

// ---------- Auto follows the clock ----------
{
  const clock = { now: clockAt(12) };
  const page = loadTheme({ 'naota.theme': 'auto' }, clock);
  expect('Auto at midday is light', page.isLight());
  expect('upcoming switch is 18:00', page.api.nextChange() === '18:00');
  expect(
    'button title mentions Auto and light',
    /Auto by time, light now/.test(page.button.title),
    page.button.title,
  );
  expect(
    'a single 30 s poller is registered',
    page.pollers.length === 1 && page.pollers[0].ms === 30000,
  );

  const eventsSoFar = page.dispatched.length;
  page.tick();
  expect(
    'a tick that changes nothing fires no repaint event',
    page.dispatched.length === eventsSoFar,
  );

  clock.now = clockAt(18, 0);
  page.tick();
  expect('tick at 18:00 -> dark', !page.isLight());
  expect('exactly one repaint event for the switch', page.dispatched.length === eventsSoFar + 1);
  expect('upcoming switch is now 06:00', page.api.nextChange() === '06:00');

  clock.now = clockAt(6, 0);
  page.emitDocument('visibilitychange');
  expect('tab shown again at 06:00 -> light immediately', page.isLight());

  clock.now = clockAt(5, 59);
  page.emitWindow('focus');
  expect('05:59 counts as night', !page.isLight());

  // The top-bar toggle leaves Auto and pins the opposite tone.
  clock.now = clockAt(12);
  page.emitWindow('focus');
  page.button.click();
  expect(
    'toggle while in Auto pins the opposite tone',
    !page.isLight() && page.api.mode() === 'dark',
  );
  clock.now = clockAt(13);
  page.tick();
  expect('after that the clock leaves it alone', !page.isLight());
}

// ---------- custom, overnight, equal and broken schedules ----------
{
  const page = loadTheme({ 'naota.theme': 'auto' }, { now: clockAt(21) });
  const api = page.api;
  expect(
    'setSchedule refuses invalid times',
    api.setSchedule('25:00', '18:00') === false && api.setSchedule('abc', '18:00') === false,
  );
  expect(
    'setSchedule pads and saves valid times',
    api.setSchedule('7:05', '22:30') === true &&
      page.saved['naota.theme.schedule'] === '07:05-22:30',
  );
  expect('21:00 falls inside 07:05-22:30, light at once', page.isLight());

  // Someone working nights wants light from 20:00 to 04:00.
  api.setSchedule('20:00', '04:00');
  const lightAtTime = (hour, minute) =>
    api.lightAt(new Date(clockAt(hour, minute)), api.schedule());
  expect('overnight 20-04: 21:00 light', page.isLight());
  expect('overnight 20-04: 03:59 light', lightAtTime(3, 59));
  expect('overnight 20-04: 04:00 dark', !lightAtTime(4, 0));
  expect('overnight 20-04: 12:00 dark', !lightAtTime(12));

  api.setSchedule('08:00', '08:00');
  expect(
    'same time twice -> dark all day, no next switch',
    !page.isLight() && api.nextChange() === '',
  );

  const corrupt = loadTheme(
    { 'naota.theme': 'auto', 'naota.theme.schedule': 'nonsense' },
    { now: clockAt(12) },
  );
  expect(
    'unreadable saved schedule -> default schedule',
    corrupt.isLight() && corrupt.api.schedule().light === '06:00',
  );
}

// ---------- a second tab edits the setting ----------
{
  const shared = { 'naota.theme': 'dark' };
  const page = loadTheme(shared, { now: clockAt(12) });

  shared['naota.theme'] = 'auto';
  page.emitWindow('storage', { key: 'naota.theme' });
  expect('mode edited in another tab is picked up', page.isLight());

  shared['naota.theme.schedule'] = '13:00-14:00';
  page.emitWindow('storage', { key: 'naota.theme.schedule' });
  expect('schedule edited in another tab is picked up', !page.isLight());
}

// ---------- the inline pre-paint script in index.html ----------
const indexHtml = readRepoFile('dashboard', 'index.html');
const prePaintMatch = indexHtml.match(
  /<script>(\(function\(\)\{try\{var m=localStorage\.getItem\('naota\.theme'\)[\s\S]*?)<\/script>/,
);
const prePaintSource = prePaintMatch ? prePaintMatch[1] : undefined;
expect('pre-paint script located in index.html', !!prePaintSource);
expect(
  'theme.js URL carries a fresh cache-busting version',
  /\/static\/theme\.js\?v=([3-9]|\d\d)/.test(indexHtml),
);

if (prePaintSource) {
  // Run the inline script alone and report whether it chose light.
  const prePaintIsLight = (saved, now) => {
    const written = {};
    const htmlElement = {
      setAttribute: (name, value) => {
        written[name] = value;
      },
    };
    const storage = { getItem: (key) => (key in saved ? saved[key] : null) };
    new Function('localStorage', 'document', 'Date', prePaintSource)(
      storage,
      { documentElement: htmlElement },
      dateFrozenAt(() => now),
    );
    return written['data-theme'] === 'light';
  };

  // 'unset' = nothing saved; undefined = Auto with no schedule stored.
  const scheduleVariants = [
    'unset',
    undefined,
    '06:00-18:00',
    '07:05-22:30',
    '20:00-04:00',
    '08:00-08:00',
    'nonsense',
  ];
  let firstDisagreement = '';
  for (const variant of scheduleVariants) {
    const saved = {};
    if (variant !== 'unset') saved['naota.theme'] = 'auto';
    if (variant && variant !== 'unset') saved['naota.theme.schedule'] = variant;
    for (let minute = 0; minute < 1440 && !firstDisagreement; minute += 1) {
      const now = clockAt(0, minute);
      const viaThemeJs = loadTheme({ ...saved }, { now }).isLight();
      if (viaThemeJs !== prePaintIsLight(saved, now)) {
        firstDisagreement = (variant || 'default') + ' @ ' + minute + ' min';
      }
    }
  }
  expect('pre-paint matches theme.js at all 1440 minutes', !firstDisagreement, firstDisagreement);

  expect(
    'pre-paint honours manual light',
    prePaintIsLight({ 'naota.theme': 'light' }, clockAt(23)),
  );
  expect('pre-paint honours manual dark', !prePaintIsLight({ 'naota.theme': 'dark' }, clockAt(12)));
  expect('pre-paint with nothing saved is light at midday', prePaintIsLight({}, clockAt(12)));
  expect('pre-paint with nothing saved is light at 22:00', prePaintIsLight({}, clockAt(22)));
  expect(
    'pre-paint in Auto is dark at 22:00',
    !prePaintIsLight({ 'naota.theme': 'auto' }, clockAt(22)),
  );
  expect(
    "pre-paint treats legacy 'dim' as dark, so no flash before theme.js migrates it",
    !prePaintIsLight({ 'naota.theme': 'dim' }, clockAt(12)) &&
      !themeAt({ 'naota.theme': 'dim' }, 12).isLight(),
  );
}

// ---------- the Settings card drawn by console.js ----------
// Returns the text between the braces that follow `header`, or null if `header` is absent.
// `header` is a RegExp for the function head; its first group is the parameter name.
function functionBody(source, header) {
  const found = header.exec(source);
  const headerAt = found ? found.index : -1;
  if (headerAt < 0) return null;
  const open = source.indexOf('{', headerAt);
  let depth = 0;
  let pos = open;
  while (pos < source.length) {
    const ch = source[pos];
    if (ch === '{') depth += 1;
    else if (ch === '}') {
      depth -= 1;
      if (depth === 0) break;
    }
    pos += 1;
  }
  return source.slice(open + 1, pos);
}

const consoleJs = readRepoFile('dashboard', 'console.js');
const renderThemeBoxHead = /function renderThemeBox\((\w+)\) \{/;
const themeNowTextHead = /function themeNowText\((\w+)\) \{/;
const renderThemeBoxBody = functionBody(consoleJs, renderThemeBoxHead);
const themeNowTextBody = functionBody(consoleJs, themeNowTextHead);
const renderThemeBoxParam = (renderThemeBoxHead.exec(consoleJs) || [])[1];
const themeNowTextParam = (themeNowTextHead.exec(consoleJs) || [])[1];
expect(
  'console.js defines renderThemeBox and themeNowText',
  !!renderThemeBoxBody && !!themeNowTextBody,
);
expect(
  'Settings mounts the card into #vpThemeBox',
  /id="vpThemeBox"/.test(consoleJs) &&
    /renderThemeBox\(document\.getElementById\(['"]vpThemeBox['"]\)\)/.test(consoleJs),
);

const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };
const escapeHtml = (value) =>
  String(value == null ? '' : value).replace(/[&<>"]/g, (ch) => HTML_ESCAPES[ch]);

for (const lang of ['vi', 'en']) {
  const dictionary = JSON.parse(readRepoFile('dashboard', 'i18n', lang + '.json'));
  // Missing keys come back as a loud marker so the label check below can find them.
  const translate = (key, vars) => {
    if (typeof dictionary[key] !== 'string') return '!!MISSING:' + key + '!!';
    return dictionary[key].replace(/\{(\w+)\}/g, (whole, name) =>
      vars && vars[name] != null ? vars[name] : whole,
    );
  };
  const renderCard = (page) => {
    const box = { innerHTML: '', querySelectorAll: () => [], querySelector: () => null };
    const themeNowText = new Function('t', themeNowTextParam, themeNowTextBody).bind(null, translate);
    const render = new Function(
      renderThemeBoxParam,
      'window',
      't',
      'esc',
      'toast',
      'themeNowText',
      renderThemeBoxBody,
    );
    render(box, { naotaTheme: page.api }, translate, escapeHtml, () => {}, themeNowText);
    return box.innerHTML;
  };

  const manualHtml = renderCard(themeAt({ 'naota.theme': 'light' }, 12));
  expect(
    `[${lang}] dark, light and auto buttons are all there`,
    ['dark', 'light', 'auto'].every((mode) => manualHtml.includes(`data-theme-mode="${mode}"`)),
  );
  expect(
    `[${lang}] the saved choice is highlighted`,
    /seg-btn sel" data-theme-mode="light"/.test(manualHtml),
  );
  expect(`[${lang}] manual mode hides the time inputs`, !manualHtml.includes('type="time"'));

  const autoHtml = renderCard(themeAt({ 'naota.theme': 'auto' }, 20));
  expect(
    `[${lang}] Auto shows the light and dark time inputs`,
    autoHtml.includes('id="vpThemeLight" value="06:00"') &&
      autoHtml.includes('id="vpThemeDark" value="18:00"'),
  );
  expect(`[${lang}] Auto names the next switch time`, autoHtml.includes('06:00'));

  const equalTimesHtml = renderCard(
    themeAt({ 'naota.theme': 'auto', 'naota.theme.schedule': '08:00-08:00' }, 20),
  );
  expect(
    `[${lang}] equal times show the always-dark explanation`,
    equalTimesHtml.includes(escapeHtml(dictionary['settings.theme.now_flat'])),
  );

  const everything = manualHtml + autoHtml + equalTimesHtml;
  expect(
    `[${lang}] no label is missing a translation`,
    !everything.includes('!!MISSING:'),
    (everything.match(/!!MISSING:[^!]+!!/g) || []).join(', '),
  );
  expect(
    `[${lang}] top-bar Auto tooltip keys are present`,
    !!dictionary['top.theme_auto_light'] && !!dictionary['top.theme_auto_dark'],
  );
}

console.log(failedLabels.length ? '\nFAIL: ' + failedLabels.join(', ') : '\nAll OK');
process.exit(failedLabels.length ? 1 : 0);
