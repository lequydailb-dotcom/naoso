/* The jump-to-bottom button must appear as soon as the reader scrolls up, not on the next message.

       node tests/js/test_nut_xuong_day.js

   The request: add a "go to the bottom" button when scrolling up, because getting back down
   after rereading a long chat took far too long.

   Before: #newMsgBtn existed, but only scrollBottom() switched it on, and scrollBottom() ran only
   when a NEW message arrived. Scrolling up through a long conversation left no button at all, so
   the whole way back down had to be dragged by hand.

   The behaviour was checked in the real app under Chromium (15 probes: scrolling up shows the
   button, pressing it lands on the bottom, a new message widens it with a label, reaching the
   bottom hides it and drops the new-message look, and it follows the chat into zoom). CI has
   node only, so this file pins the contract that can be read from the source, plus the shared
   scroll module run against a fake chat area. */
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '../../dashboard');
const readDashboard = (name) => fs.readFileSync(path.join(DASHBOARD, name), 'utf8');
const appSource = readDashboard('app.js');
const styleSheet = readDashboard('style.css');
const scrollSource = readDashboard('chat-scroll.js');
// The button's Vietnamese wording lives in the i18n dictionary, so wording checks look at both
// halves: app.js and chat-scroll.js use the right key, and vi.json holds the right sentence.
const vi = JSON.parse(readDashboard('i18n/vi.json'));
const chatScroll = require(path.join(DASHBOARD, 'chat-scroll.js'));

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// Body of the CSS rule whose selector is exactly `selector`, so ".x.y" or ".x:hover" rules are
// not picked up by mistake. The main chat's #newMsgBtn shares its rule with the Team chat's
// .nt-new-msg ("#newMsgBtn, .nt-new-msg { ... }"), hence the optional second selector.
function cssRule(selector) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const rule = styleSheet.match(new RegExp(escaped + '(?:, [.#][\\w.-]+)?\\s*\\{[^}]*\\}'));
  return rule ? rule[0] : '';
}

function fakeClassList() {
  const names = new Set();
  return {
    add: (name) => names.add(name),
    remove: (name) => names.delete(name),
    contains: (name) => names.has(name),
    toggle: (name, force) => {
      const wanted = force === undefined ? !names.has(name) : force;
      if (wanted) names.add(name);
      else names.delete(name);
      return wanted;
    },
  };
}

function fakeButton() {
  const button = {
    parentNode: null,
    innerHTML: '',
    title: '',
    attrs: {},
    listeners: {},
    classList: fakeClassList(),
    setAttribute(name, value) {
      button.attrs[name] = value;
    },
    addEventListener(type, handler) {
      button.listeners[type] = handler;
    },
    removeEventListener() {},
  };
  return button;
}

// A chat area 3000px tall showing 500px, scrolled to the very bottom.
function fakeChatArea() {
  const handlers = {};
  const area = {
    scrollHeight: 3000,
    clientHeight: 500,
    scrollTop: 2500,
    hover: {},
    querySelector: (selector) => area.hover[selector] || null,
    addEventListener(type, handler) {
      if (!handlers[type]) handlers[type] = [];
      handlers[type].push(handler);
    },
    removeEventListener() {},
    fire(type, event) {
      for (const handler of handlers[type] || []) handler(event || {});
    },
  };
  return area;
}

const area = fakeChatArea();
const button = fakeButton();
const scroller = chatScroll.attach(area, {
  button,
  msg: '.msg',
  hold: '.msg-acts:hover, .jr-chat:hover',
  near: 90,
  win: {
    t: (key) => vi[key] || key,
    ic: (name) => '<svg data-ic="' + name + '"></svg>',
    addEventListener() {},
    matchMedia: () => ({ matches: false }),
  },
});
const isShown = () => button.classList.contains('show');
function scrollTo(top) {
  area.scrollTop = top;
  area.fire('scroll');
}

// The button appears straight from the scroll handler.
scrollTo(2400);
check('no message yet (button not placed): the button is left alone', !isShown());
button.parentNode = area; // app.js inserts it together with the first message (chatAppend)
scrollTo(1500);
check(
  'CANARY: scrolling up shows the button right in the scroll handler',
  isShown() && scroller.stuck() === false,
);
scrollTo(2450);
check(
  'back within 90px of the end: hidden, following again',
  !isShown() && scroller.stuck() === true,
);

// Compact look versus the "new messages" look.
check(
  'compact look: only the icon, no words',
  button.innerHTML === '<svg data-ic="chevron-down"></svg>' && vi['app.new_msg'] === 'Tin mới',
);
check(
  'accessible label for the compact look',
  button.attrs['aria-label'] === vi['app.scroll_bottom'] &&
    (vi['app.scroll_bottom'] || '').indexOf('Xuống cuối hội thoại') !== -1,
);
scrollTo(1000);
area.scrollHeight = 3200; // someone writes while the reader is further up
scroller.toBottom();
check(
  'a new message while reading: the view does not move, the button grows into New messages',
  area.scrollTop === 1000 &&
    button.classList.contains('has-new') &&
    button.innerHTML.indexOf(vi['app.new_msg']) > 0 &&
    button.attrs['aria-label'] === vi['app.new_msg_title'],
);

// Pressing it goes to the end and resets the look.
button.listeners.click();
check(
  'pressing the button jumps to the end',
  area.scrollTop === area.scrollHeight && scroller.stuck() === true,
);
check(
  'CANARY: at the end the New messages look is dropped',
  !button.classList.contains('has-new') && !isShown(),
);
check(
  'icon through ic() with a fallback when icons.js is missing',
  /typeof win\.ic === 'function' \? win\.ic\('chevron-down'\)/.test(scrollSource),
);
check(
  'main chat uses the shared module on #chatArea with its button, selectors and the 90px threshold',
  /const scrollCtl = window\.NaotaChatScroll\.attach\(chatArea, \{\s*button: newMsgButton,\s*msg: '\.msg',\s*hold: '\.msg-acts:hover, \.jr-chat:hover',\s*near: 90,/.test(
    appSource,
  ) && /function stickToBottom\(forced\) \{\s*scrollCtl\.toBottom\(forced\);\s*\}/.test(appSource),
);

// CSS of the button.
const baseRule = cssRule('#newMsgBtn');
check('tìm được rule #newMsgBtn', baseRule.length > 0);
// .transcript is a vertical flex box, so the button is a flex item that shrinks with the height.
// Without flex:none the 32px circle got squashed to 15px (seen for real in the browser).
check('CANARY: có flex:none, nếu không nút tròn bị bóp méo', /flex:\s*none/.test(baseRule));
check('dạng gọn là hình tròn', /border-radius:\s*50%/.test(baseRule));
check('dạng gọn vuông 32x32', /width:\s*32px/.test(baseRule) && /height:\s*32px/.test(baseRule));
check('dính đáy khung chat', /position:\s*sticky/.test(baseRule) && /bottom:\s*6px/.test(baseRule));
check('mặc định ẩn', /display:\s*none/.test(baseRule));
const newMessagesRule = cssRule('#newMsgBtn.has-new');
check(
  'dạng Tin mới nở ra thành viên thuốc',
  /width:\s*auto/.test(newMessagesRule) && /border-radius:\s*16px/.test(newMessagesRule),
);
check('dạng Tin mới ăn màu nhấn', /var\(--accent\)/.test(newMessagesRule));
check(
  'lớp show mới thực sự hiện',
  /#newMsgBtn\.show(?:, \.nt-new-msg\.show)?\s*\{[^}]*display:\s*inline-flex/.test(styleSheet),
);
// The button floats over message text, so its shadow must be strong enough not to blend in.
check('bóng đủ đậm để tách khỏi chữ bên dưới', /box-shadow:\s*var\(--shadow-2\)/.test(baseRule));

// Placement: the button lives INSIDE #chatArea. chat-zoom.js moves the whole #chatArea into the
// zoom layer, and a child goes along with it.
check(
  'nút được chèn vào chính #chatArea',
  /newMsgButton\.parentNode !== chatArea/.test(appSource) &&
    /chatArea\.appendChild\(newMsgButton\)/.test(appSource),
);
// `_neoChenCu` is the anchor used when older messages load on scroll-up: those bubbles go before
// the oldest one on screen. For every normal turn the anchor is empty, so messages still go in
// before the button, which therefore stays last and sticky keeps working.
check(
  'tin nhắn luôn chèn TRƯỚC nút, để nút nằm cuối mà sticky',
  /chatArea\.insertBefore\(elm, olderAnchor \|\| newMsgButton\)/.test(appSource),
);

if (failed.length) {
  console.log('\nFAIL - test_nut_xuong_day: ' + failed.length + ' lỗi: ' + failed.join(', '));
  process.exit(1);
}
console.log('\nOK - test_nut_xuong_day: tất cả pass');
