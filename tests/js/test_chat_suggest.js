// chat-suggest.js: the grey "what you will probably say next" shown in an empty chat box.
//
// Modelled on Claude's own box: after an answer, a likely next message sits there in grey and Tab
// takes it (asked as "em xem có thêm được vào naota không?"). What is pinned here:
//   - Tab takes it only in an EMPTY box, with no modifier held and no IME composition open;
//   - the suggestion lives in the placeholder, never as text in the box, so nothing is sent by mistake;
//   - typing hides it, emptying the box brings it back, Tab and the ">" both take it;
//   - a newer request or a send throws away an older answer that arrives late;
//   - switched off on the server, nothing shows;
//   - both chat screens (main chat and Teams) are wired to it.
//
//     node tests/js/test_chat_suggest.js
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (name) => fs.readFileSync(path.join(DASHBOARD, name), 'utf8');
const suggestSrc = readDashboard('chat-suggest.js');
const pure = require(path.join(DASHBOARD, 'chat-suggest.js'));

let failCount = 0;
function check(label, passed, detail) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label + (passed || !detail ? '' : '  ' + detail));
  if (!passed) failCount++;
}

// ================================================================ pure helpers
const NO_MODIFIERS = { shiftKey: false, ctrlKey: false, altKey: false, metaKey: false };
const tabKey = (extra) => ({ key: 'Tab', ...NO_MODIFIERS, ...extra });
const rightKey = (extra) => ({ key: 'ArrowRight', ...NO_MODIFIERS, ...extra });

check(
  'Tab in an empty box with a suggestion accepts',
  pure.acceptsKey(tabKey(), '', 'ok', false) === true,
);
check(
  'Tab in a box with text does not (normal Tab)',
  pure.acceptsKey(tabKey(), 'abc', 'ok', false) === false,
);
check(
  'Shift+Tab never accepts (focus goes back)',
  pure.acceptsKey(tabKey({ shiftKey: true }), '', 'ok', false) === false,
);
check(
  'no suggestion: Tab moves focus as usual',
  pure.acceptsKey(tabKey(), '', '', false) === false,
);
check('mid IME composition: no', pure.acceptsKey(tabKey(), '', 'ok', true) === false);
check('another key: no', pure.acceptsKey(tabKey({ key: 'Enter' }), '', 'ok', false) === false);
check(
  'Tab with the start of the suggestion typed accepts the rest',
  pure.acceptsKey(tabKey(), 'ok d', 'ok do both', false) === true,
);
check(
  'Tab with the whole suggestion typed is a normal Tab',
  pure.acceptsKey(tabKey(), 'ok do both', 'ok do both', false) === false,
);

// Since 2026-11-13 a suggestion also follows text already typed: restOf() is what is still to come.
const SUG = 'Em sửa kỹ năng nối hạ tầng luôn nhé';
check('rest: an empty box gets the whole suggestion', pure.restOf('', SUG) === SUG);
check(
  'rest: typed along, the rest follows',
  pure.restOf('Em sửa kỹ', SUG) === ' năng nối hạ tầng luôn nhé',
);
check(
  "rest: case and Vietnamese marks do not count (half typed 'su' follows 'sửa')",
  pure.restOf('em su', SUG) === 'a kỹ năng nối hạ tầng luôn nhé' &&
    pure.restOf('EM SUA KY NANG', SUG) === ' nối hạ tầng luôn nhé',
);
check('rest: đ and d are the same letter', pure.restOf('danh d', 'đánh dấu') === 'ấu');
check(
  'rest: decomposed marks (a Mac keyboard) line up with composed ones',
  pure.restOf('Em su\u031b\u0309a', SUG) === ' kỹ năng nối hạ tầng luôn nhé',
);
check(
  'rest: other text is not the start of it',
  pure.restOf('Anh', SUG) === '' && pure.restOf('Em sửa xong', SUG) === '',
);
check(
  'rest: nothing left once all of it is typed',
  pure.restOf(SUG, SUG) === '' && pure.restOf(SUG + ' ạ', SUG) === '',
);
check(
  'rest: letters of other scripts are compared as they are',
  pure.restOf('か', 'がんばって') === '',
);
{
  const folded = pure.fold('Đường SỬA');
  check('fold keeps one character per character', folded.length === 9 && folded === 'duong sua');
}
check(
  'next word comes with the space before it',
  pure.nextWord(' năng nối') === ' năng' &&
    pure.nextWord('a kỹ') === 'a' &&
    pure.nextWord('nhé') === 'nhé',
);

// A text box with the caret at `caret` (the end when left out) and nothing selected.
function caretBox(value, caret) {
  const pos = caret == null ? value.length : caret;
  return { value, selectionStart: pos, selectionEnd: pos };
}
const wordKey = (event, box, composing = false) => pure.acceptsWordKey(event, box, SUG, composing);
check(
  'Right Arrow at the end of the text takes a word',
  wordKey(rightKey(), caretBox('Em sửa')) === true,
);
check(
  'Right Arrow inside the text only moves the caret',
  wordKey(rightKey(), caretBox('Em sửa', 2)) === false,
);
check(
  'Right Arrow with a selection, a modifier or an IME open: no',
  wordKey(rightKey(), { value: 'Em', selectionStart: 0, selectionEnd: 2 }) === false &&
    wordKey(rightKey({ shiftKey: true }), caretBox('Em')) === false &&
    wordKey(rightKey(), caretBox('Em'), true) === false,
);
check('Right Arrow with nothing on offer: no', wordKey(rightKey(), caretBox('Anh')) === false);
{
  const worth = ['ok', 'ok làm '];
  const notWorth = ['a', ' ', 'dòng 1\ndòng 2', 'x'.repeat(201)];
  check(
    'a draft worth finishing: one line, two letters or more, not a long text',
    worth.every((draft) => pure.liveDraft(draft)) &&
      notWorth.every((draft) => !pure.liveDraft(draft)),
  );
}
{
  const history = [
    { role: 'user', text: 'a' },
    { role: 'naota', text: ' ' },
    null,
    ...Array.from({ length: 9 }, (_, i) => ({ role: i % 2 ? 'user' : 'naota', text: 'm' + i })),
  ];
  const shaped = pure.shapeContext(history);
  check(
    'context: at most 6, empty dropped, naota read as assistant',
    shaped.length === 6 &&
      shaped.every((msg) => msg.text.trim()) &&
      shaped[shaped.length - 1].role === 'assistant',
  );
}

// ================================================================ a small fake page
function classSet() {
  const names = new Set();
  return {
    add: (n) => names.add(n),
    remove: (n) => names.delete(n),
    contains: (n) => names.has(n),
  };
}
const siblingsOf = (node) => (node.parentNode ? node.parentNode.children : []);

function fakeElement(tagName) {
  return {
    tagName,
    hidden: false,
    attrs: {},
    listeners: {},
    children: [],
    parentNode: null,
    className: '',
    textContent: '',
    setAttribute(name, value) {
      this.attrs[name] = value;
    },
    getAttribute(name) {
      return this.attrs[name] || null;
    },
    addEventListener(type, handler) {
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(handler);
    },
    appendChild(child) {
      this.insertBefore(child, null);
    },
    insertBefore(child, before) {
      const oldParent = child.parentNode;
      if (oldParent) oldParent.children = oldParent.children.filter((node) => node !== child);
      child.parentNode = this;
      const slot = before ? this.children.indexOf(before) : -1;
      if (slot < 0) this.children.push(child);
      else this.children.splice(slot, 0, child);
    },
    get nextSibling() {
      const row = siblingsOf(this);
      return row[row.indexOf(this) + 1] || null;
    },
    get previousSibling() {
      const row = siblingsOf(this);
      return row[row.indexOf(this) - 1] || null;
    },
    click() {
      for (const handler of this.listeners.click || []) handler({ preventDefault() {} });
    },
  };
}
const USUAL_PLACEHOLDER = 'What should I do?';
function fakeTextarea() {
  const box = fakeElement('TEXTAREA');
  Object.assign(box, {
    value: '',
    placeholder: USUAL_PLACEHOLDER,
    disabled: false,
    isConnected: true,
    classList: classSet(),
    events: [],
    focus() {},
    setSelectionRange() {},
    dispatchEvent(event) {
      this.events.push(event.type);
    },
  });
  box.attrs['data-i18n-ph'] = 'bar.input_ph';
  return box;
}

// Requests the page sends, held open until the case answers them.
const nextAsks = []; // "what will the owner say next": resolve functions
const draftAsks = []; // "finish this draft": { body, answer(reply) }
const settingPosts = [];
let serverEnabled = true;
const WAIT = 15; // the pause the server asks for before finishing a draft, kept short here

function fakeFetch(url, init) {
  const reply = (payload) => ({ ok: true, json: () => Promise.resolve(payload) });
  const isGet = !init || !init.method || init.method === 'GET';
  if (isGet)
    return Promise.resolve(reply({ enabled: serverEnabled, live: { wait_ms: WAIT, max: 3 } }));
  if (url === '/settings') {
    settingPosts.push(init.body);
    return Promise.resolve(reply({ ok: true }));
  }
  const body = JSON.parse(init.body);
  return new Promise((resolve) => {
    const answer = (payload) => resolve(reply(payload));
    if (body.draft) draftAsks.push({ body, answer });
    else nextAsks.push(answer);
  });
}
class FakeFormData {
  constructor() {
    this.data = {};
  }
  append(name, value) {
    this.data[name] = value;
  }
}

const windowListeners = {};
const menuItems = [];
const sandbox = {
  console,
  Promise,
  setTimeout,
  clearTimeout,
  JSON,
  String,
  Array,
  Number,
  Object,
  document: {
    readyState: 'complete',
    createElement: fakeElement,
    addEventListener() {},
    activeElement: null,
  },
  fetch: fakeFetch,
  FormData: FakeFormData,
  AbortController: class {
    abort() {
      this.aborted = true;
    }
  },
  Event: class {
    constructor(type) {
      this.type = type;
    }
  },
};
sandbox.window = {
  t: (key) => 'T(' + key + ')',
  addEventListener: (type, handler) => {
    windowListeners[type] = handler;
  },
  NaotaComposerMenu: { register: (item) => menuItems.push(item) },
};
vm.createContext(sandbox);
vm.runInContext(suggestSrc, sandbox);
const NaotaSuggest = sandbox.window.NaotaSuggest;

const tick = () => new Promise((done) => setTimeout(done, 0));
const twoTicks = async () => {
  await tick();
  await tick();
};
// Longer than the wait before a draft goes to the server.
const pause = () => new Promise((done) => setTimeout(done, WAIT * 4));

async function main() {
  check(
    'the switch sits in the composer + menu',
    menuItems.length === 1 && menuItems[0].id === 'suggest-next',
  );
  check('menu hint says On while on', menuItems[0].hint() === 'T(sug.on)');

  // card > [input, ghost layer (added by the module), button row > gap]
  const input = fakeTextarea();
  const buttonRow = fakeElement('DIV');
  const rowGap = fakeElement('SPAN');
  const card = fakeElement('DIV');
  buttonRow.insertBefore(rowGap, null);
  card.appendChild(input);
  card.appendChild(buttonRow);
  sandbox.document.activeElement = input;

  let composing = false;
  let dictating = false;
  const ctl = NaotaSuggest.attach({
    input: () => input,
    composing: () => composing,
    quiet: () => dictating,
  });

  // The row under the box belongs to the screen: the suggestion neither adds to it nor takes from it.
  const rowUntouched = () => buttonRow.children.length === 1 && buttonRow.children[0] === rowGap;
  // Layer right after the box: [typed part (invisible), rest minus last word, tail [last word, ">"]].
  const ghost = () =>
    card.children.find((node) => String(node.className).split(' ').includes('sug-ghost')) || null;
  const greyRest = () => {
    const layer = ghost();
    if (!layer || layer.hidden) return null;
    return layer.children[1].textContent + layer.children[2].children[0].textContent;
  };
  const ghostTail = () => ghost().children[2];
  const goButton = () => ghostTail().children[1];
  const type = (text) => {
    input.value = text;
    input.selectionStart = input.selectionEnd = text.length;
    ctl.onInput();
  };
  const caretToEnd = () => {
    input.selectionStart = input.selectionEnd = input.value.length;
  };
  // Send a key; `onPrevent` runs if the module calls preventDefault.
  const press = (event, onPrevent = () => {}) =>
    ctl.onKeydown(Object.assign(event, { preventDefault: onPrevent }));
  // A full "what next" round: ask, let it reach the fake server, answer it.
  async function suggestNext(chat, reply) {
    const asking = ctl.request(chat);
    await twoTicks();
    nextAsks.shift()(reply);
    await asking;
  }
  async function answerDraft(reply) {
    draftAsks.shift().answer(reply);
    await twoTicks();
  }

  // ---------------------------------------------------------------- the basic cycle
  {
    const asking = ctl.request([
      { role: 'user', text: 'check 2 PRs' },
      { role: 'assistant', text: 'Which way for each PR?' },
    ]);
    await twoTicks();
    check('a request goes to the server', nextAsks.length === 1);
    nextAsks.shift()({ ok: true, text: 'ok do both' });
    await asking;
  }
  check(
    'the suggestion is the placeholder of the empty box',
    input.placeholder === 'ok do both' && input.value === '',
  );
  check('the box is marked', input.classList.contains('has-suggest'));
  check(
    'no Tab chip: the button row under the box keeps just its own buttons',
    rowUntouched() && !card.children.some((node) => node.className === 'sug-tab'),
  );

  input.value = 'h';
  ctl.onInput();
  check(
    'typing hides it and puts the usual placeholder back',
    input.placeholder === USUAL_PLACEHOLDER,
  );
  check('Tab with text in the box does nothing', press(tabKey()) === false);
  input.value = '';
  ctl.onInput();
  check('an empty box shows it again', input.placeholder === 'ok do both');

  {
    let prevented = false;
    const took = press(tabKey(), () => {
      prevented = true;
    });
    check(
      'Tab fills the box',
      took && prevented && input.value === 'ok do both' && input.events.includes('input'),
    );
  }
  check(
    'nothing shows while the box holds all of it',
    ctl.showing() === '' && input.placeholder === USUAL_PLACEHOLDER,
  );
  // 2026-11-13 on a computer: "xóa vẫn bị mất gợi ý". A sentence taken whole stays on offer until sent.
  type('ok do b');
  check(
    'deleting part of a taken suggestion brings the rest back',
    ctl.showing() === 'oth' && greyRest() === 'oth',
  );
  type('');
  check(
    'emptying the box after taking it shows the suggestion again',
    input.placeholder === 'ok do both' && greyRest() === 'ok do both',
  );

  // ---------------------------------------------------------------- typing along the suggestion
  input.value = '';
  const CHAT = [
    { role: 'user', text: 'rà spec' },
    { role: 'assistant', text: 'Anh muốn em sửa kỹ năng nối hạ tầng không?' },
  ];
  await suggestNext(CHAT, { ok: true, text: SUG });
  check(
    'an empty box: the suggestion is its placeholder, drawn by the layer while the box hides its own copy',
    input.placeholder === SUG &&
      greyRest() === SUG &&
      ghost().children[0].textContent === '' &&
      input.classList.contains('sug-ghosted'),
  );
  // 2026-11-13: "hiện ngay sau cùng khung chữ gợi ý, đừng hiện cùng hàng với voice và các nút. Ví dụ
  // ngay sau chữ 'luôn nhé >' thì có nút đấy".
  check(
    'the > of a touch screen stands right after the last word, tied to it',
    ghostTail().className === 'sug-ghost-tail' &&
      ghostTail().children[0].textContent === 'nhé' &&
      goButton().className === 'sug-go' &&
      ghost().children[1].textContent === 'Em sửa kỹ năng nối hạ tầng luôn ',
  );
  check(
    'the > is a button with a name, out of the Tab order (Tab already takes the suggestion)',
    goButton().type === 'button' &&
      goButton().attrs['aria-label'] === 'T(sug.use)' &&
      goButton().tabIndex === -1,
  );
  type('Em s');
  check(
    'typing along keeps the rest in grey after the typed text',
    greyRest() === 'ửa kỹ năng nối hạ tầng luôn nhé' && ghost().children[0].textContent === 'Em s',
  );
  check(
    'the layer sits right after the box, so it paints over it',
    card.children.indexOf(ghost()) === card.children.indexOf(input) + 1,
  );
  check(
    'the box gets its usual placeholder back and the rest stays',
    input.placeholder === USUAL_PLACEHOLDER &&
      greyRest() !== null &&
      input.classList.contains('has-suggest'),
  );
  type('em sua ky');
  check(
    'typed without marks or capitals it still follows',
    greyRest() === ' năng nối hạ tầng luôn nhé' && ctl.showing() === ' năng nối hạ tầng luôn nhé',
  );
  {
    let stopped = false;
    const took = press(rightKey(), () => {
      stopped = true;
    });
    check(
      "Right Arrow at the end takes ONE word, in the suggestion's own spelling",
      took === true &&
        stopped &&
        input.value === 'Em sửa kỹ năng' &&
        greyRest() === ' nối hạ tầng luôn nhé' &&
        ctl.current() === SUG,
    );
  }
  input.selectionStart = input.selectionEnd = 2;
  check('Right Arrow inside the text is left to the caret', press(rightKey()) === false);
  caretToEnd();
  composing = true;
  check(
    'mid IME composition neither key takes anything',
    press(tabKey()) === false && press(rightKey()) === false,
  );
  composing = false;
  check('Tab with the start typed takes the rest', press(tabKey()) === true && input.value === SUG);
  check(
    'taken whole: nothing shows while the box holds all of it',
    ctl.showing() === '' && greyRest() === null && !input.classList.contains('has-suggest'),
  );
  check(
    'and the box shows its own placeholder text again',
    !input.classList.contains('sug-ghosted'),
  );
  caretToEnd(); // where a real box leaves the caret after the taken text
  ctl.onInput(); // the screen sizes the box to that text, then tells the suggestion
  await pause();
  check(
    'a taken suggestion may be carried on, with no hint of another way to go (it is the draft itself)',
    draftAsks.length === 1 && draftAsks[0].body.draft === SUG && draftAsks[0].body.hint === '',
  );
  await answerDraft({ ok: true, text: '' });
  type(SUG.slice(0, -2));
  check(
    'deleting the end of a taken suggestion brings the rest back in grey',
    greyRest() === 'hé' && ctl.current() === SUG && input.classList.contains('has-suggest'),
  );
  {
    let prevented = false;
    const took = press(tabKey(), () => {
      prevented = true;
    });
    check('and Tab takes it again', took === true && prevented && input.value === SUG);
  }
  type('Em sửa');
  {
    // Take it word by word (at most 9 presses) and then delete the last word.
    let wholeAgain = false;
    for (let presses = 0; presses < 9 && ctl.showing(); presses++) {
      caretToEnd();
      press(rightKey());
    }
    if (input.value === SUG) {
      type(SUG.slice(0, -4));
      wholeAgain = greyRest() === ' nhé';
    }
    check('word by word to the end, then deleted: still on offer', wholeAgain);
  }
  type('');
  check(
    'the box emptied after taking: the suggestion is back whole',
    input.placeholder === SUG && greyRest() === SUG,
  );

  // ---------------------------------------------------------------- a draft going another way
  // Since 2026-11-13 such a draft is finished by the server after a short pause.
  input.value = '';
  await suggestNext(CHAT, { ok: true, text: SUG });
  type('Em sửa kỹ năng code');
  check(
    'typing something else hides the suggestion at once',
    greyRest() === null && input.placeholder === USUAL_PLACEHOLDER,
  );
  check('nothing is asked while the owner is still typing', draftAsks.length === 0);
  await pause();
  {
    const asked = draftAsks[0];
    check(
      'after a pause the server is asked to finish the draft, with the chat and the suggestion that showed',
      draftAsks.length === 1 &&
        asked.body.draft === 'Em sửa kỹ năng code' &&
        asked.body.hint === SUG &&
        asked.body.context.length === 2 &&
        asked.body.context[1].role === 'assistant',
    );
  }
  type('Em sửa kỹ năng code t');
  await pause();
  check(
    'one request at a time: a newer draft waits for the answer on its way',
    draftAsks.length === 1,
  );
  await answerDraft({ ok: true, text: ' trước, hạ tầng để sau' });
  check(
    'the answer still fits the text typed meanwhile: the rest shows in grey',
    greyRest() === 'rước, hạ tầng để sau',
  );
  await pause();
  check('a draft that is being followed asks nothing more', draftAsks.length === 0);
  check('the > follows the rest that is left', ghostTail().children[0].textContent === 'sau');
  goButton().click();
  check(
    'a tap on the > takes it',
    input.value === 'Em sửa kỹ năng code trước, hạ tầng để sau' && greyRest() === null,
  );
  type('');
  check(
    "a finished draft taken whole, then the box emptied: the turn's guess is back",
    input.placeholder === SUG && ctl.current() === SUG,
  );
  type('Em sửa kỹ năng code trước, hạ tầng');
  check('and the finished draft is still on offer for what it starts', greyRest() === ' để sau');
  type('ok');
  await pause();
  check('a second draft is asked', draftAsks.length === 1 && draftAsks[0].body.draft === 'ok');
  await answerDraft({ ok: true, text: '' });
  await pause();
  check(
    'no answer for a draft: it is not asked again',
    draftAsks.length === 0 && greyRest() === null,
  );

  // Drafts that must not be sent at all.
  type('x');
  await pause();
  check('one letter is too little to finish', draftAsks.length === 0);
  type('ok\nthêm dòng');
  await pause();
  check('a text of several lines is not a draft to finish', draftAsks.length === 0);
  dictating = true;
  type('đang đọc chính tả');
  await pause();
  check('while the screen dictates nothing is asked', draftAsks.length === 0);
  dictating = false;
  sandbox.document.activeElement = null;
  type('ô không được chọn');
  await pause();
  check('a box that is not being typed in asks nothing', draftAsks.length === 0);
  sandbox.document.activeElement = input;
  type('con trỏ ở giữa');
  input.selectionStart = input.selectionEnd = 3;
  await pause();
  check(
    'with the caret inside the text nothing is asked (the end is not what is being written)',
    draftAsks.length === 0,
  );
  composing = true;
  type('đang gõ dở');
  await pause();
  check('mid IME composition the draft waits', draftAsks.length === 0);
  composing = false;
  await pause();
  check(
    'and goes once the composition is over',
    draftAsks.length === 1 && draftAsks[0].body.draft === 'đang gõ dở',
  );
  await answerDraft({ ok: true, text: ' thôi', busy: false });
  type('lần thứ tư');
  await pause();
  check('at most live.max requests per turn (3 here)', draftAsks.length === 0);

  // A send (clear) throws away an answer still on its way, and the next turn counts afresh.
  input.value = '';
  await suggestNext(CHAT, { ok: true, text: '' });
  type('gửi luôn');
  await pause();
  check(
    'no suggestion for the turn: a draft is still finished',
    draftAsks.length === 1 && draftAsks[0].body.hint === '',
  );
  ctl.clear();
  await answerDraft({ ok: true, text: ' cho anh' });
  check('an answer arriving after a send is dropped', greyRest() === null && ctl.showing() === '');
  type('sau khi gửi');
  await pause();
  check('after a send nothing is asked until Naota answers again', draftAsks.length === 0);

  // Typed without marks: the server returns the whole sentence spelled properly, and Tab takes that.
  input.value = '';
  await suggestNext(CHAT, { ok: true, text: '' });
  type('chi danh dau luat n');
  await pause();
  await answerDraft({ ok: true, text: 'ền thôi nhé', full: 'Chỉ đánh dấu luật nền thôi nhé' });
  check('the rest shows after the text as typed', greyRest() === 'ền thôi nhé');
  press(tabKey());
  check(
    'Tab takes the properly written sentence',
    input.value === 'Chỉ đánh dấu luật nền thôi nhé',
  );

  input.value = '';
  await suggestNext(CHAT, { ok: true, text: '' });
  type('ok  làm ');
  await pause();
  await answerDraft({ ok: true, text: 'theo đề xuất', full: 'ok làm theo đề xuất' });
  press(tabKey());
  check(
    'a whole sentence that does not line up with the typed text is not used: the rest goes after what was typed',
    input.value === 'ok  làm theo đề xuất',
  );

  // The server was busy finishing another draft: that try cost nothing, so the count comes back.
  input.value = '';
  await suggestNext(CHAT, { ok: true, text: '', live: { wait_ms: WAIT, max: 1 } });
  type('bận 1');
  await pause();
  await answerDraft({ ok: true, text: '', busy: true });
  type('bận 2');
  await pause();
  check(
    "a busy answer does not use up the turn's count (live.max is 1 here)",
    draftAsks.length === 1,
  );
  await answerDraft({ ok: true, text: '' });

  // The server cannot finish drafts (no key, no background brain): it is never asked.
  input.value = '';
  await suggestNext(CHAT, { ok: true, text: SUG, live: null });
  type('không có ai đoán');
  await pause();
  check(
    'live off on the server: typing along still works, nothing is asked',
    draftAsks.length === 0,
  );
  type('Em sửa');
  check('typing along needs no server', greyRest() === ' kỹ năng nối hạ tầng luôn nhé');
  ctl.clear();
  check('clear takes the grey rest away', greyRest() === null);

  // ---------------------------------------------------------------- the ">", stale answers, language, off
  // A phone has no Tab key, and on a computer the ">" is the one thing to click.
  input.value = '';
  await suggestNext([{ role: 'assistant', text: 'Done. Anything else?' }], {
    ok: true,
    text: 'send me the report',
  });
  goButton().click();
  check('the > fills the box', input.value === 'send me the report' && rowUntouched());

  input.value = '';
  {
    const asking = ctl.request([{ role: 'assistant', text: 'one' }]);
    await twoTicks();
    const lateAnswer = nextAsks.shift();
    ctl.clear();
    lateAnswer({ ok: true, text: 'stale' });
    await asking;
  }
  check(
    'an answer arriving after clear() is dropped',
    input.placeholder === USUAL_PLACEHOLDER && ctl.current() === '',
  );

  {
    const queuedBefore = nextAsks.length;
    await ctl.request([{ role: 'user', text: 'hi' }]); // Naota has not answered yet
    check('the owner spoke last: no request', nextAsks.length === queuedBefore);
  }

  await suggestNext([{ role: 'assistant', text: 'two' }], { ok: true, text: 'go' });
  input.placeholder = 'T(bar.input_ph)'; // applyLang wrote the translation over the suggestion
  windowListeners['naota:i18n']();
  check('after a language switch the suggestion shows again', input.placeholder === 'go');
  ctl.clear();
  check(
    'and clearing restores the TRANSLATED placeholder',
    input.placeholder === 'T(bar.input_ph)',
  );

  // Off from the menu: saved on the server, and nothing more is asked.
  menuItems[0].run();
  await twoTicks();
  check(
    'the menu switch saves settings.chat.suggest_next',
    settingPosts.length === 1 &&
      settingPosts[0].data.section === 'chat' &&
      JSON.parse(settingPosts[0].data.data).suggest_next === false,
  );
  check('menu hint says Off', menuItems[0].hint() === 'T(sug.off)');
  {
    const queuedBefore = nextAsks.length;
    await ctl.request([{ role: 'assistant', text: 'three' }]);
    check(
      'off: no request',
      nextAsks.length === queuedBefore && input.placeholder === 'T(bar.input_ph)',
    );
  }

  checkWiring();

  if (failCount) {
    console.log('\n' + failCount + ' FAIL');
    process.exit(1);
  }
  console.log('\nOK - chat_suggest: all pass');
}

// ================================================================ wiring on both chat screens
function checkWiring() {
  const appJs = readDashboard('app.js');
  const teamsJs = readDashboard('teams.js');
  const indexHtml = readDashboard('index.html');
  const styleCss = readDashboard('style.css');

  const suggestAt = indexHtml.indexOf('/static/chat-suggest.js');
  check(
    'index.html loads chat-suggest.js before app.js',
    suggestAt > 0 && suggestAt < indexHtml.indexOf('/static/app.js?v='),
  );
  check(
    'main chat: attached to #chatInput',
    /NaotaSuggest\.attach\(\{\s*input: \(\) => chatInput/.test(appJs),
  );
  // 2026-11-13 on a phone: "làm 1 mũi tên nhỏ theo kiểu > thôi, không cần cả nút", "đừng hiện cùng
  // hàng với voice và các nút hiện tại", "bôi đậm nút đấy lên một chút". Later the same day: "không
  // cần hiện chữ tab đâu em, và nhớ phải giữ lại các nút khác".
  check(
    'no Tab chip on any screen: not made, not styled, no screen hands over its button row',
    !suggestSrc.includes('textContent = "Tab"') &&
      !/sug-tab/.test(suggestSrc + styleCss) &&
      !/chipHost/.test(suggestSrc + appJs + teamsJs),
  );
  check(
    'main chat: the buttons of the composer row are all still there',
    ['plusBtn', 'cpChips', 'mbOpen', 'cpRight', 'cpUnder'].every((id) =>
      indexHtml.includes('id="' + id + '"'),
    ),
  );
  // Later still: "ở phiên bản máy tính ... không có mũi tên >". The ">" is for every screen.
  const goRules = styleCss.slice(styleCss.indexOf('\n.sug-go { display: inline-flex;'));
  check(
    'the > shows on a computer too (no media query hides it), with no border and no background, and takes a click',
    !/\.sug-go \{[^}]*display: none/.test(styleCss) &&
      /^\n\.sug-go \{ display: inline-flex;[^}]*pointer-events: auto;[^}]*border: 0; background: none;/.test(
        goRules,
      ) &&
      suggestSrc.includes("arrowBtn.title = label('sug.use');"),
  );
  check(
    'the > is darker than the grey text and drawn with a heavy stroke',
    /\.sug-go \{[^}]*color: var\(--text2\);/.test(goRules) &&
      /stroke-width="3\.2"/.test(suggestSrc) &&
      suggestSrc.includes('<path d="M9 5l7 7-7 7"/>'),
  );
  check(
    'the > is no taller than a line of text (the lines keep their height), with a little room for a mouse and more for a finger',
    /\.sug-go \{[^}]*width: 1em; height: 1em;/.test(goRules) &&
      /\.sug-go::after \{ content: ""; position: absolute; inset: -4px -6px; \}/.test(goRules) &&
      goRules.includes('@media (pointer: coarse) { .sug-go::after { inset: -8px -10px; } }'),
  );
  check(
    'the > never wraps onto a line of its own',
    styleCss.includes('.sug-ghost-tail { white-space: nowrap; }'),
  );

  const keydownPart = appJs.slice(appJs.indexOf("chatInput.addEventListener('keydown'"));
  check(
    'main chat: Tab is checked before Enter sends',
    keydownPart.indexOf('suggestCtl.onKeydown(ev)') < keydownPart.indexOf('enterSends'),
  );
  const turnDone = appJs.slice(appJs.indexOf("} else if (pkt.type === 'turn_done') {")).slice(0, 6000);
  check(
    'main chat: a suggestion is asked when a turn ends, not during a voice call',
    /suggestCtl\s*\.request\(/.test(turnDone) && turnDone.includes('!handsFreeActive()'),
  );
  const sendAt = appJs.indexOf('function sendMessage(');
  check(
    'main chat: sending drops the suggestion',
    appJs.slice(sendAt, sendAt + 300).includes('hideSuggest()'),
  );
  check('main chat: typing shows or hides it', appJs.includes('suggestCtl.onInput()'));
  check(
    "main chat: the grey rest may grow the box up to the screen's own limit, and stays out of dictation",
    /maxHeight: \(\) => capChatInput\(\)/.test(appJs) &&
      /quiet: \(\) => handsFreeActive\(\)/.test(appJs) &&
      appJs.includes('Math.min(chatInput.scrollHeight, capChatInput())'),
  );
  const inputPart = appJs.slice(appJs.indexOf("chatInput.addEventListener('input'"));
  check(
    'main chat: the suggestion is told AFTER the box is sized to its text',
    inputPart.indexOf('chatInput.style.height = Math.min') <
      inputPart.indexOf('suggestCtl.onInput()'),
  );
  check(
    'Teams: the same limit and dictation rule',
    /maxHeight: function \(\) \{\s*return INPUT_MAX_HEIGHT;\s*\}/.test(teamsJs) &&
      /quiet: function \(\) \{\s*return !!\(state && state\.dictState && state\.dictState !== 'idle'\);\s*\}/.test(
        teamsJs,
      ),
  );
  check(
    'Teams: the suggestion is told AFTER the box is sized to its text',
    /autoGrow\(ev\.target\);[\s\S]{0,120}suggestTeams\.onInput\(\)/.test(teamsJs),
  );
  check(
    'the grey rest is a layer that never takes a click, its typed part unseen',
    /\.sug-ghost \{[^}]*position: absolute;[^}]*pointer-events: none;/.test(styleCss) &&
      /\.sug-ghost-typed \{ visibility: hidden; \}/.test(styleCss),
  );
  check(
    "a suggestion in an empty box is drawn by the layer (it wraps), the box's own placeholder text unseen",
    styleCss.includes('textarea.sug-ghosted::placeholder { color: transparent; }'),
  );
  check(
    'no timer runs while a suggestion just sits there',
    !/setInterval|requestAnimationFrame/.test(suggestSrc),
  );
  check(
    'Teams: attached to .tm-input, the mic row left alone',
    /window\.NaotaSuggest\.attach\(\{\s*input: function \(\) \{\s*return state && state\.el \? state\.el\.querySelector\('\.tm-input'\)/.test(
      teamsJs,
    ),
  );
  check(
    'Teams: Tab handled after the @mention list (which also uses Tab)',
    teamsJs.indexOf('handleSuggestKey(ev))') < teamsJs.indexOf('suggestTeams.onKeydown(ev)'),
  );
  check(
    'Teams: asked after an assistant message',
    /author_kind === 'agent'\) queueNextSuggestion\(/.test(teamsJs),
  );
  check(
    'Teams: sending and switching team drop it',
    /endMic\(\);\s*clearNextSuggestion\(\);/.test(teamsJs) &&
      /rememberTeam\(\);\s*clearNextSuggestion\(\);/.test(teamsJs),
  );
  check(
    'Teams: a composer redraw puts it back',
    teamsJs.includes('if (suggestTeams) suggestTeams.refresh();'),
  );

  const vi = JSON.parse(readDashboard('i18n/vi.json'));
  const en = JSON.parse(readDashboard('i18n/en.json'));
  check(
    'labels in vi and en',
    ['sug.menu', 'sug.on', 'sug.off', 'sug.use'].every((key) => vi[key] && en[key]),
  );

  // 17/11/2026, Teams screenshot with the grey text over the "is typing" line: the layer is placed
  // against the input's own row, which is first made a positioned box, so a line that appears above
  // the input cannot leave the layer behind.
  const drawGhost = suggestSrc.slice(
    suggestSrc.indexOf('function drawGhost('),
    suggestSrc.indexOf('function hide()'),
  );
  const makeRelative = "row.style.position = 'relative'";
  check(
    "the suggestion layer is placed against the input's own row, which is made a positioned box first",
    drawGhost.includes(
      "if (row.style && getComputedStyle(row).position === 'static') row.style.position = 'relative';",
    ) &&
      drawGhost.indexOf(makeRelative) <
        drawGhost.indexOf("overlay.style.top = box.offsetTop + box.clientTop + 'px'"),
  );

  // Pasting an image pushes the box down without resizing it, so the observer must watch the box's
  // position and the card around it, not only its size.
  const followSrc = suggestSrc.slice(
    suggestSrc.indexOf('function follow('),
    suggestSrc.indexOf('function drawGhost('),
  );
  check(
    'a box pushed down with the same size moves the suggestion too: the observer keys on its place and watches the card',
    /offsetTop/.test(followSrc) &&
      /offsetLeft/.test(followSrc) &&
      /ro\.observe\(box\.parentNode\)/.test(followSrc),
  );
}

main();
