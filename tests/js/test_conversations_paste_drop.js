/* Chatbot > Conversations: a file pasted or dropped into a customer reply must stay in that reply.

   The report: pressing Ctrl+V with a picture, or dragging one onto the reply box of a customer
   chat, did not attach it to the reply. The main chat grabbed it instead, because it listens for
   paste on the whole document and for drop on the whole window, and it did so even while hidden
   behind the Conversations page.

   Both sides run for real here, on stub DOM objects:
   1. Reply box: takes the pasted or dropped file itself (into the same list its + button fills),
      stops the event, carries data-localdrop, and in a Facebook comment thread accepts pictures
      only, exactly like its + button.
   2. Main chat: ignores pasted or dropped files while it is off screen, but still accepts them on
      the Naota screen and on the pages that borrow it (Chat, Coding and Workspace put "on-chat" on
      the body).

   Run:  node tests/js/test_conversations_paste_drop.js */
'use strict';
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (name) => fs.readFileSync(path.join(DASHBOARD, name), 'utf8');
const conversationsJs = readDashboard('conversations.js');
const appJs = readDashboard('app.js');
const consoleCss = readDashboard('console.css');

const failedLabels = [];
function expect(label, passed, detail) {
  let line = (passed ? 'ok   ' : 'FAIL ') + label;
  if (!passed && detail !== undefined) line += '  [' + JSON.stringify(detail) + ']';
  console.log(line);
  if (!passed) failedLabels.push(label);
}
const nextTurn = () => new Promise((resolve) => setTimeout(resolve, 0));
// The reply box copies files asynchronously; two turns of the event loop let it finish.
const settle = async () => {
  await nextTurn();
  await nextTurn();
};

// ---------- stubs ----------
function stubElement() {
  const attrs = {};
  const cls = new Set();
  return {
    attrs,
    cls,
    setAttribute(name, value) {
      attrs[name] = value;
    },
    classList: {
      add: (name) => cls.add(name),
      remove: (name) => cls.delete(name),
      contains: (name) => cls.has(name),
    },
  };
}

function stubFile(name, type) {
  const content = new Uint8Array([1, 2, 3]);
  return {
    name,
    type,
    size: 3,
    lastModified: 1,
    arrayBuffer: () => Promise.resolve(content.buffer),
  };
}

// An event that records whether preventDefault / stopPropagation were called.
function stubEvent(fields) {
  const event = { prevented: false, stopped: false, ...fields };
  event.preventDefault = () => {
    event.prevented = true;
    event.defaultPrevented = true;
  };
  event.stopPropagation = () => {
    event.stopped = true;
  };
  return event;
}

function pasteOf(files, withText) {
  const items = files.map((file) => ({ kind: 'file', getAsFile: () => file }));
  if (withText) items.push({ kind: 'string', getAsFile: () => null });
  return stubEvent({ clipboardData: { items } });
}

// `files` null means a drag of plain text, not of files.
function dragOf(files) {
  const dataTransfer = {
    types: files ? ['Files'] : ['text/plain'],
    files: files || [],
    dropEffect: '',
  };
  return stubEvent({ dataTransfer });
}

// ---------- 1. the customer reply box ----------
const replyCodeStart = conversationsJs.indexOf('\tfunction grabFile(file) {');
const replyCodeEnd = conversationsJs.indexOf('\tfunction addFiles(conv, incoming) {');
const replyCodeFound = replyCodeStart > 0 && replyCodeEnd > replyCodeStart;

function checkReplyWiring() {
  expect('conversations.js carries its own paste/drop handling', replyCodeFound);
  expect(
    'the composer setup passes the reply box to wireFileDrop',
    /fileInput\.onchange = function \(\) \{\s*addFiles\(conv, fileInput\.files\);\s*\};\s*(\/\/[^\n]*\s*)?wireFileDrop\(conv, threadEl\.querySelector\('\.ht-compose'\)\);/.test(
      conversationsJs,
    ),
  );
  expect(
    'CSS highlights the reply box as a drop target, as Teams does',
    /\.ht-compose\.is-drop\b/.test(consoleCss),
  );
}

// Evaluates grabFile..wireFileDrop from conversations.js with our own collaborators.
function buildReplyBox() {
  const harness = { mode: 'any', alerts: [], added: [] };
  class CopiedFile {
    constructor(parts, name, options) {
      this.name = name;
      this.type = options.type;
      this.size = parts[0].byteLength;
      this.copied = true;
    }
  }
  const factory = new Function(
    'fileMode',
    'privOn',
    'addFiles',
    'alert',
    'window',
    'File',
    conversationsJs.slice(replyCodeStart, replyCodeEnd) +
      '\nreturn { wireFileDrop: wireFileDrop };',
  );
  const exported = factory(
    () => harness.mode,
    () => false,
    (chat, list) => harness.added.push(...Array.from(list)),
    (message) => harness.alerts.push(message),
    { t: (key, vars) => key + ':' + ((vars && vars.ten) || '') },
    CopiedFile,
  );
  harness.box = stubElement();
  exported.wireFileDrop({ id: 'c1' }, harness.box);
  return harness;
}

async function checkReplyBoxBehaviour() {
  const reply = buildReplyBox();
  const { box, added } = reply;
  const resetCollected = () => {
    added.length = 0;
    reply.alerts = [];
  };

  expect(
    'reply box is marked data-localdrop so the main chat drop skips it',
    'data-localdrop' in box.attrs,
  );

  // Paste a picture.
  const pastePicture = pasteOf([stubFile('anh.png', 'image/png')]);
  box.onpaste(pastePicture);
  await settle();
  expect(
    'a pasted picture is added to the reply',
    added.length === 1 && added[0].name === 'anh.png',
    added,
  );
  expect(
    '... as a copy made during the event (phones discard the original later)',
    added[0] && added[0].copied === true,
  );
  expect(
    '... and the event is stopped so the main chat never gets it',
    pastePicture.prevented && pastePicture.stopped,
  );

  // Paste plain text.
  added.length = 0;
  const pasteText = pasteOf([], 'plain words');
  box.onpaste(pasteText);
  expect(
    'pasting text is left to the browser',
    !pasteText.prevented && !pasteText.stopped && added.length === 0,
  );

  // Drag a PDF in and drop it.
  added.length = 0;
  const pdf = () => [stubFile('bao-gia.pdf', 'application/pdf')];
  box.ondragenter(dragOf(pdf()));
  expect('dragging a file over the box highlights it', box.cls.has('is-drop'));
  const dragOver = dragOf(pdf());
  box.ondragover(dragOver);
  expect(
    '... and allows the drop with a copy effect',
    dragOver.prevented && dragOver.dataTransfer.dropEffect === 'copy',
  );
  const dropPdf = dragOf(pdf());
  box.ondrop(dropPdf);
  await settle();
  expect(
    'a dropped file is added to the reply',
    added.length === 1 && added[0].name === 'bao-gia.pdf',
    added,
  );
  expect('... the drop event is stopped', dropPdf.prevented && dropPdf.stopped);
  expect('... and the highlight is removed', !box.cls.has('is-drop'));

  // Drop dragged text.
  added.length = 0;
  const dropText = dragOf(null);
  box.ondrop(dropText);
  expect('dropping dragged text is not handled', !dropText.prevented && added.length === 0);

  // Facebook comment threads accept pictures only, same as the + button there.
  resetCollected();
  reply.mode = 'image';
  box.onpaste(
    pasteOf([stubFile('anh.jpg', 'image/jpeg'), stubFile('hop-dong.docx', 'application/msword')]),
  );
  await settle();
  expect(
    'a comment thread accepts the picture',
    added.length === 1 && added[0].name === 'anh.jpg',
    added,
  );
  expect(
    '... and explains why the document was skipped',
    reply.alerts.length === 1 && /ht\.file_img_only:hop-dong\.docx/.test(reply.alerts[0]),
    reply.alerts,
  );

  // This reply cannot carry files at all (private reply, channel without attachments).
  resetCollected();
  reply.mode = '';
  box.onpaste(pasteOf([stubFile('anh.png', 'image/png')]));
  await settle();
  expect(
    'when files cannot be sent, nothing is added',
    added.length === 0 && reply.alerts.length === 0,
  );
}

// ---------- 2. the main chat stays out of the way when hidden ----------
const firstMatch = (source, pattern) => (source.match(pattern) || [''])[0];

const onScreenSource = firstMatch(appJs, /function chatIsVisible\(\) \{[\s\S]*?\n\}/);
const pasteHandlerSource = firstMatch(
  appJs,
  /document\.addEventListener\('paste', \(ev\) => \{[\s\S]*?\n\}\);/,
);
const dropHandlerSource = firstMatch(
  appJs,
  /window\.addEventListener\('drop', \(ev\) => \{[\s\S]*?\n\}\);/,
);
// The reply box stops its drop, so the bubbling drop handler on window never fires. Without a
// reset in the capture phase the drag counter stayed at 1, and the next drag over the Naota screen
// left the full-screen drop overlay stuck on top of every button.
const dropResetSource = firstMatch(
  appJs,
  /window\.addEventListener\(\s*'drop',\s*\(\) => \{[^}]*\},\s*true,?\s*\);/,
);

// Runs the capture-phase reset with dragNesting starting at 1 and the overlay shown.
function runDropReset() {
  const probe = { depth: 1, shown: true };
  const registered = [];
  const fakeWindow = {
    addEventListener: (ev, fn, capture) => registered.push({ ev, fn, capture }),
    fire() {
      for (const entry of registered) entry.fn();
    },
  };
  const fakeOverlay = {
    classList: {
      remove: () => {
        probe.shown = false;
      },
    },
  };
  const wrapped =
    'let dragNesting = probe.depth;\n' +
    dropResetSource +
    '\nwindow.fire(); probe.depth = dragNesting;';
  new Function('window', 'dropOverlay', 'probe', wrapped)(fakeWindow, fakeOverlay, probe);
  return { probe, registered };
}

function checkMainChatSources() {
  expect('app.js defines chatIsVisible (was mainChatOnScreen)', onScreenSource.length > 0);
  expect(
    'the paste handler consults it before anything else',
    /^document\.addEventListener\('paste', \(ev\) => \{\s*if \(ev\.defaultPrevented \|\| !chatIsVisible\(\)\) return;/.test(
      pasteHandlerSource,
    ),
  );
  expect(
    'the drop handler consults it before uploading',
    /if \(!chatIsVisible\(\)\) return;[\s\S]*sendFile\(fileObj\)/.test(dropHandlerSource),
  );
  expect(
    'a capture-phase drop listener resets the drag counter and overlay, even for stopped drops',
    /dragNesting = 0;/.test(dropResetSource) &&
      /dropOverlay\.classList\.remove\('show'\)/.test(dropResetSource),
  );
  if (dropResetSource) {
    const { probe, registered } = runDropReset();
    expect(
      '... and executing it clears both',
      registered.length === 1 &&
        registered[0].capture === true &&
        probe.depth === 0 &&
        probe.shown === false,
      probe,
    );
  }
  const preventAt = dropHandlerSource.indexOf('ev.preventDefault()');
  expect(
    '... once the browser is stopped from opening the file over Naota',
    preventAt > 0 && preventAt < dropHandlerSource.indexOf('if (!chatIsVisible()) return;'),
  );
}

async function checkMainChatPaste() {
  const view = { page: 'home' };
  const bodyClasses = new Set();
  const uploaded = [];
  let onPaste = null;
  const fakeDocument = {
    body: { classList: { contains: (name) => bodyClasses.has(name) } },
    addEventListener: (ev, fn) => {
      if (ev === 'paste') onPaste = fn;
    },
  };
  new Function(
    'document',
    'pageContext',
    'snapshotFile',
    'sendFile',
    'chatInput',
    'window',
    onScreenSource + '\n' + pasteHandlerSource,
  )(
    fakeDocument,
    () => view.page,
    (file) => Promise.resolve(file),
    (file) => uploaded.push(file),
    {},
    {},
  );

  // Pastes a picture on `page`; `alreadyTaken` simulates another box having handled it first.
  const pasteOn = async (page, alreadyTaken) => {
    view.page = page;
    uploaded.length = 0;
    const event = pasteOf([stubFile('anh.png', 'image/png')]);
    if (alreadyTaken) event.preventDefault();
    event.target = {};
    onPaste(event);
    await nextTurn();
    return event;
  };

  await pasteOn('home');
  expect('Naota screen: a pasted picture still reaches the main chat', uploaded.length === 1);

  const onChatbots = await pasteOn('chatbots');
  expect(
    'Chatbot > Conversations: the main chat keeps out',
    uploaded.length === 0 && !onChatbots.prevented,
  );

  bodyClasses.add('on-chat');
  await pasteOn('chat');
  expect('Chat page (borrows the main chat): it is accepted', uploaded.length === 1);

  await pasteOn('workspace');
  expect('Workspace page (also borrows it): it is accepted', uploaded.length === 1);

  bodyClasses.clear();
  await pasteOn('home', true);
  expect('a paste some other box already handled is ignored', uploaded.length === 0);
}

async function main() {
  checkReplyWiring();
  if (replyCodeFound) {
    try {
      await checkReplyBoxBehaviour();
    } catch (err) {
      expect('the reply box code ran', false, String((err && err.stack) || err));
    }
  }

  checkMainChatSources();
  if (onScreenSource && pasteHandlerSource) {
    try {
      await checkMainChatPaste();
    } catch (err) {
      expect('the main chat code ran', false, String((err && err.stack) || err));
    }
  }

  if (failedLabels.length) {
    console.log('\n' + failedLabels.length + ' FAIL');
    process.exit(1);
  }
  console.log('\nAll passed.');
}

main();
