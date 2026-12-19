/* The conversation search box in the left column must not be autofilled by the browser.

       node tests/js/test_chat_search_no_autofill.js

   The bug: <input class="cside-search"> had no type, so Chrome treated it as a username
   field and filled in the login it had saved for the Naota site. The search box reacts
   to input, filters the list by that text, and each row then shows a matching excerpt
   in place of the conversation title. The user had typed nothing, so it looked as if
   the conversation names were broken.

   The fix: the box gets type="search", autocomplete="off", its own name and the
   opt-out flags that password managers honour; and the handler empties the value when
   the box is in the :autofill state. That last step is the safety net, because Chrome's
   own password manager ignores autocomplete="off". */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const sessionsUiJs = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'sessions-ui.js'),
  'utf8',
);

const failedChecks = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedChecks.push(label);
}

// Return the full text of `function fnName(...) {...}` by counting braces, or '' if absent.
function extractFunction(fnName) {
  const from = sessionsUiJs.indexOf('function ' + fnName + '(');
  if (from < 0) return '';
  let nesting = 0;
  let cursor = sessionsUiJs.indexOf('{', from);
  while (cursor < sessionsUiJs.length) {
    const char = sessionsUiJs[cursor];
    if (char === '{') nesting++;
    else if (char === '}' && --nesting === 0) break;
    cursor++;
  }
  return sessionsUiJs.slice(from, cursor + 1);
}

const sandbox = vm.createContext({});
vm.runInContext(
  ['attempt', 'searchInputAttributes', 'wasAutofilled'].map(extractFunction).join('\n'),
  sandbox,
);

// The attribute string the search box is built with.
const searchAttrs = sandbox.searchInputAttributes();
check('search box has type="search"', /\btype="search"/.test(searchAttrs));
check('search box has autocomplete="off"', /\bautocomplete="off"/.test(searchAttrs));
check(
  'search box has its own name, unlike a login field',
  /\bname="naota-chat-q"/.test(searchAttrs),
);
check(
  'password-manager opt-out flags are present',
  /data-lpignore="true"/.test(searchAttrs) && /data-1p-ignore/.test(searchAttrs),
);

// One shared builder makes the search box for both the Chat page and the compact history
// column of a teammate. It must use that attribute set, and both column modes go through it.
const searchInputLines = sessionsUiJs.match(/<input class="cside-search"[^\n]*/g) || [];
check('exactly one shared place builds a search box', searchInputLines.length === 1);
check(
  'that place inserts searchInputAttributes()',
  searchInputLines.every((line) => line.includes('${searchInputAttributes()}')),
);
check(
  'the compact and the full column are both built through chatPaneHtml',
  /compact\s*\? chatPaneHtml\(true, 'on'\)\s*: sideTabsHtml\(\) \+ chatPaneHtml\(false, ''\)/.test(
    sessionsUiJs,
  ),
);

// wasAutofilled has to recognise both the standard :autofill and :-webkit-autofill, and
// must not throw when the browser does not understand one of them.
const knownSelectors = [':autofill', ':-webkit-autofill'];
function fakeInput(matchingSelector) {
  return {
    matches(selector) {
      if (!knownSelectors.includes(selector)) throw new Error('bad selector');
      if (selector === matchingSelector) return true;
      if (matchingSelector === 'throw-std' && selector === ':autofill') {
        throw new Error('unsupported');
      }
      return false;
    },
  };
}
const autofillCases = [
  ['detects :autofill', ':autofill', true],
  ['detects :-webkit-autofill', ':-webkit-autofill', true],
  ['a box the user typed in is not treated as autofilled', null, false],
  ['a browser without :autofill support still does not throw', 'throw-std', false],
];
for (const [label, matchingSelector, expected] of autofillCases) {
  check(label, sandbox.wasAutofilled(fakeInput(matchingSelector)) === expected);
}

// The handler clears autofilled text before searching, and listens to change as well,
// since Chrome fires both events when it autofills.
const wiringSource = extractFunction('wireSearchAndNew');
check(
  'handler listens to both input and change',
  /searchBox\.oninput = searchBox\.onchange = \(\) =>/.test(wiringSource),
);
const clearOffset = wiringSource.indexOf("wasAutofilled(searchBox)) searchBox.value = ''");
const queryOffset = wiringSource.indexOf('const query = searchBox.value.trim()');
check(
  'autofilled text is cleared BEFORE the query is read',
  clearOffset > 0 && queryOffset > clearOffset,
);

if (failedChecks.length) {
  console.error('\n' + failedChecks.length + ' FAIL');
  process.exit(1);
}
console.log('\nOK - conversation search box is safe from browser autofill');
