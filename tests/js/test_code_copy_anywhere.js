// A code block's Copy button works in every place that renders markdown (main chat, Team chat, file
// viewer), not only inside #chatArea of the main chat. chat-render.js owns a single delegated listener
// on the document.
//
//     node tests/js/test_code_copy_anywhere.js
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (name) => fs.readFileSync(path.join(dashboardDir, name), 'utf8');
const renderJs = readDashboard('chat-render.js');
const chatActsJs = readDashboard('chat-acts.js');
const appJs = readDashboard('app.js');
const indexHtml = readDashboard('index.html');

let failures = 0;
function check(label, passed, detail) {
  const note = !passed && detail ? '  ' + detail : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures++;
}

// The smallest browser chat-render.js can load in: it only registers listeners on document and window.
// `secure` toggles window.isSecureContext, which decides between the clipboard API and execCommand.
function loadPage(secure) {
  const listeners = { click: [] };
  const clipboardWrites = [];
  const domCalls = [];
  const fakeDocument = {
    addEventListener(type, handler) {
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(handler);
    },
    querySelector: () => null,
    execCommand(command) {
      domCalls.push(command);
      return true;
    },
    createElement: () => ({
      style: {},
      select() {},
      remove() {},
      get value() {
        return this._v;
      },
      set value(text) {
        this._v = text;
      },
    }),
    body: {
      classList: { add() {}, remove() {} },
      appendChild(node) {
        domCalls.push('append:' + node.value);
      },
    },
  };
  const fakeWindow = {
    document: fakeDocument,
    isSecureContext: secure,
    addEventListener() {},
    t: (key) => (key === 'app.copied' ? 'Copied' : key),
    ic: (name) => '<svg data-ic="' + name + '"></svg>',
  };
  const clipboard = {
    writeText: (text) => {
      clipboardWrites.push(text);
      return Promise.resolve();
    },
  };
  const sandbox = vm.createContext({
    window: fakeWindow,
    document: fakeDocument,
    navigator: { clipboard },
    history: {},
    setTimeout,
    clearTimeout,
    console,
    Promise,
  });
  vm.runInContext(renderJs, sandbox);
  // index.html loads chat-acts.js (the shared copy helper) right after chat-render.js.
  vm.runInContext(chatActsJs, sandbox);
  return { listeners, copied: clipboardWrites, execs: domCalls };
}

// The button the way chat-render.js draws it: .code-wrap > .code-head > button.code-copy, with a <pre>
// inside the same wrap.
function makeCopyButton(container) {
  const pre = { innerText: 'print(1)\n' };
  const wrap = {
    parentNode: container,
    querySelector: (selector) => (selector === 'pre' ? pre : null),
  };
  return {
    tagName: 'BUTTON',
    textContent: '⧉ Copy',
    innerHTML: '⧉ Copy',
    classList: { contains: (name) => name === 'code-copy' },
    closest: (selector) => (selector === '.code-wrap' ? wrap : null),
  };
}

function clickOn(page, target) {
  const event = {
    target,
    button: 0,
    defaultPrevented: false,
    preventDefault() {},
    stopPropagation() {},
  };
  for (const handler of page.listeners.click) {
    try {
      handler(event);
    } catch (error) {
      // Other click handlers in the file expect more DOM than this fake offers.
    }
  }
}
const settle = () => new Promise((resolve) => setTimeout(resolve, 5));

(async () => {
  const securePage = loadPage(true);
  check(
    'chat-render.js registers click listeners on the document',
    securePage.listeners.click.length > 0,
  );
  const teamButton = makeCopyButton({ id: 'team-msgs' }); // a Team message list, not #chatArea
  clickOn(securePage, teamButton);
  await settle();
  check(
    'Copy on a code block in the Team chat copies the code',
    securePage.copied.length === 1 && securePage.copied[0] === 'print(1)\n',
    JSON.stringify(securePage.copied),
  );
  check(
    'the button then says Copied',
    /data-ic="check"/.test(teamButton.innerHTML) && /Copied/.test(teamButton.innerHTML),
    teamButton.innerHTML,
  );

  const httpPage = loadPage(false);
  clickOn(httpPage, makeCopyButton({}));
  await settle();
  check(
    'plain HTTP (no secure context): falls back to a hidden textarea plus execCommand',
    httpPage.copied.length === 0 &&
      httpPage.execs.indexOf('copy') >= 0 &&
      httpPage.execs.indexOf('append:print(1)\n') >= 0,
    JSON.stringify(httpPage.execs),
  );

  const elsewherePage = loadPage(true);
  clickOn(elsewherePage, {
    tagName: 'SPAN',
    classList: { contains: () => false },
    closest: () => null,
  });
  check('a click anywhere else copies nothing', elsewherePage.copied.length === 0);

  check(
    'app.js no longer has its own code-copy handler on #chatArea',
    !/classList\.contains\("code-copy"\)/.test(appJs),
  );
  check(
    'the document-level handler lives in chat-render.js',
    /const codeCopyClicked = \(event\) => \{\s*var button = event\.target;\s*if \(!button \|\| !button\.classList \|\| !button\.classList\.contains\('code-copy'\)\) return;/.test(
      renderJs,
    ) && /document\.addEventListener\('click', codeCopyClicked\);/.test(renderJs),
  );
  const renderVersion = Number((indexHtml.match(/chat-render\.js\?v=(\d+)/) || [])[1] || 0);
  check('chat-render.js cache version bumped', renderVersion >= 22);

  if (failures) {
    console.log('\nFAIL - test_code_copy_anywhere: ' + failures);
    process.exit(1);
  }
  console.log('\nOK - test_code_copy_anywhere');
})();
