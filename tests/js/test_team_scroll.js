// Team chat scrolling uses the same module as the main chat (dashboard/chat-scroll.js). It follows
// the newest message only when already at the end, shows the jump button and its "New messages"
// pill, pauses while the mouse sits on a message's buttons, keeps the reader on the same message
// when older ones load above, and keeps the end visible while pictures finish loading.
//
//     node tests/js/test_team_scroll.js
'use strict';
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const chatScroll = require(path.join(dashboardDir, 'chat-scroll.js'));
const readDashboard = (file) => fs.readFileSync(path.join(dashboardDir, file), 'utf8');
const teamsSrc = readDashboard('teams.js');
const styleSrc = readDashboard('style.css');
const indexSrc = readDashboard('index.html');

let failCount = 0;
function check(label, passed, detail) {
  const note = passed || !detail ? '' : '  ' + detail;
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failCount++;
}

// Fake button element with a working classList, as chat-scroll.js creates for the jump button.
function fakeButton() {
  const classes = new Set();
  return {
    parentNode: null,
    attrs: {},
    classList: {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      contains: (name) => classes.has(name),
      toggle: (name, force) => {
        const on = force === undefined ? !classes.has(name) : force;
        if (on) classes.add(name);
        else classes.delete(name);
        return on;
      },
    },
    setAttribute(name, value) {
      this.attrs[name] = value;
    },
    addEventListener(eventName, handler) {
      this['on' + eventName] = handler;
    },
    removeEventListener() {},
  };
}

// Fake message list. Messages are boxes stacked from y = 0 inside the area, and the area's top
// edge sits at screen y = 100. `area.set(list)` replaces the messages, like a redraw.
function fakeMessageArea(messages) {
  const listeners = {};
  const area = {
    msgs: [],
    clientHeight: 400,
    scrollTop: 0,
    top: 100,
    get scrollHeight() {
      return this.msgs.reduce((total, msg) => total + msg.h, 0);
    },
    addEventListener(eventName, handler) {
      listeners[eventName] = handler;
    },
    removeEventListener(eventName) {
      delete listeners[eventName];
    },
    fire(eventName, event) {
      if (listeners[eventName]) listeners[eventName](event || {});
    },
    getBoundingClientRect() {
      return { top: this.top };
    },
    querySelector: () => null,
    querySelectorAll() {
      return this.msgs.map((msg) => msg.el);
    },
    ownerDocument: { createElement: () => fakeButton() },
  };
  area.set = (list) => {
    let offset = 0;
    area.msgs = list.map(({ id, h }) => {
      const msgTop = offset;
      offset += h;
      const msg = { h, id, el: null };
      msg.el = {
        getAttribute: (name) => (name === 'data-mid' ? String(id) : null),
        getBoundingClientRect: () => ({
          top: area.top + msgTop - area.scrollTop,
          bottom: area.top + msgTop + msg.h - area.scrollTop,
        }),
      };
      return msg;
    });
  };
  area.set(messages);
  return area;
}

const plainWindow = {
  matchMedia: () => ({ matches: false }),
  addEventListener() {},
  removeEventListener() {},
};
// Messages with ids first..last, all the same height.
function messageRange(first, last, height) {
  const list = [];
  for (let id = first; id <= last; id++) list.push({ id, h: height });
  return list;
}
const scrollToEnd = (area) => {
  area.scrollTop = area.scrollHeight - area.clientHeight;
  area.fire('scroll');
};
const pictureLoaded = (area) => area.fire('load', { target: { tagName: 'IMG' } });

// ----- keep(): older messages land above, the reader stays on the same message -----
// Holds even when a picture further down has not loaded yet.
{
  const area = fakeMessageArea(messageRange(41, 80, 100));
  const scroller = chatScroll.attach(area, {
    buttonClass: 'nt-new-msg',
    msg: '.tm-msg',
    key: 'data-mid',
    win: plainWindow,
  });
  area.scrollTop = 250; // message 43 is the first visible, with 50 px of it cut off
  scroller.keep(() => {
    // 40 older messages of 120 px go in above; the redraw also left the last picture at 0 px.
    const redrawn = messageRange(1, 40, 120).concat(messageRange(41, 80, 100));
    redrawn[redrawn.length - 1].h = 0;
    area.set(redrawn);
  });
  const msg43 = area.msgs.find((msg) => msg.id === 43);
  const msg43Offset = msg43.el.getBoundingClientRect().top - area.top;
  check(
    'older messages above: the same message stays at the same height (anchored by data-mid)',
    msg43Offset === -50,
    String(msg43Offset),
  );
}
{
  const area = fakeMessageArea(messageRange(41, 80, 100));
  const scroller = chatScroll.attach(area, { msg: '.tm-msg', win: plainWindow });
  area.scrollTop = 250;
  scroller.keep(() => area.set(messageRange(1, 40, 120).concat(messageRange(41, 80, 100))));
  check(
    'no anchor key: the position is measured from the bottom',
    area.scrollTop === 250 + 40 * 120,
  );
}

// ----- followLoads: a picture loading at the end keeps the end in view; higher up nothing moves -----
{
  const area = fakeMessageArea(messageRange(1, 20, 100));
  const scroller = chatScroll.attach(area, {
    msg: '.tm-msg',
    key: 'data-mid',
    followLoads: true,
    win: plainWindow,
  });
  scrollToEnd(area);
  area.msgs[19].h = 300;
  pictureLoaded(area);
  check('a picture loads while at the end: still at the end', area.scrollTop === area.scrollHeight);
  area.scrollTop = 200;
  area.fire('scroll');
  area.msgs[19].h = 500;
  pictureLoaded(area);
  check('a picture loads while reading higher up: the view stays put', area.scrollTop === 200);
  scroller.detach();
  check(
    'detach drops the listeners',
    area.fire('scroll') === undefined && scroller.stuck() === false,
  );
}

// ----- How teams.js wires it up -----
check(
  'Team attaches the shared scroll to its list with its selectors, anchor key and picture follow',
  /state\.scroll =\s*COLUMN_STATE && msgsEl\s*\? COLUMN_STATE\.attach\(msgsEl, \{\s*buttonClass: 'nt-new-msg tm-new-msg',\s*msg: '\.tm-msg',\s*hold: '\.tm-hacts:hover, \.tm-rx:hover',\s*key: 'data-mid',\s*followLoads: true,\s*\}\)\s*: null;/.test(
    teamsSrc,
  ),
);
check(
  'Team moves the jump button to the end of the list on every redraw',
  /if \(state\.scroll\) \{\s*if \(boxEl\.lastChild !== state\.scroll\.button\) boxEl\.appendChild\(state\.scroll\.button\);\s*state\.scroll\.update\(\);\s*\}/.test(
    teamsSrc,
  ),
);
check(
  'Team: opening or sending jumps; any other redraw follows only at the end',
  /if \(stickToBottom\) scrollToLatest\(true\);\s*else if \(!state\.scroll \|\| state\.scroll\.stuck\(\)\) scrollToLatest\(false\);/.test(
    teamsSrc,
  ) && !/var isAtEnd = boxEl\.scrollHeight - boxEl\.scrollTop - boxEl\.clientHeight < 80;/.test(teamsSrc),
);
check(
  'Team: a new message while reading higher up turns the button into New messages',
  /if \(idx < 0 && state\.scroll && !state\.scroll\.stuck\(\)\) scrollToLatest\(false\);/.test(teamsSrc),
);
check(
  'Team: loading older messages keeps the reading position',
  /if \(olderList && state\.scroll\)\s*state\.scroll\.keep\(function \(\) \{\s*renderMessages\(false\);\s*\}\);/.test(
    teamsSrc,
  ),
);
check(
  'Team: rendering again detaches the previous scroll listeners',
  /if \(state && state\.scroll\) state\.scroll\.detach\(\);/.test(teamsSrc),
);
check(
  "CSS: the Team jump button is styled like the main chat's",
  /#newMsgBtn, \.nt-new-msg \{ position: sticky;/.test(styleSrc) &&
    /#newMsgBtn\.has-new, \.nt-new-msg\.has-new \{/.test(styleSrc),
);
const scrollScriptAt = indexSrc.indexOf('/static/chat-scroll.js?v=');
check(
  'chat-scroll.js is loaded before app.js and teams.js',
  scrollScriptAt > 0 && scrollScriptAt < indexSrc.indexOf('/static/app.js?v='),
);

// ----- The list gets shorter without a scroll event -----
// A phone keyboard opening or a taller composer only fires ResizeObserver. While following the end
// the end must stay visible; while reading higher up nothing should move.
{
  let resizeCallback = null;
  let watchedElement = null;
  let disconnected = false;
  const resizeWindow = {
    ...plainWindow,
    ResizeObserver: function (callback) {
      resizeCallback = callback;
      this.observe = (element) => {
        watchedElement = element;
      };
      this.disconnect = () => {
        disconnected = true;
      };
    },
  };
  const area = fakeMessageArea(messageRange(1, 20, 100));
  const scroller = chatScroll.attach(area, { msg: '.tm-msg', win: resizeWindow });
  scrollToEnd(area);
  area.clientHeight = 339; // the composer grew by 61 px
  resizeCallback();
  check(
    'resized while at the end: the newest message stays above the composer',
    watchedElement === area && scroller.stuck() && area.scrollTop === area.scrollHeight,
    area.scrollTop,
  );
  area.scrollTop = 200;
  area.fire('scroll');
  area.clientHeight = 300;
  resizeCallback();
  check(
    'resized while reading higher up: the view stays put',
    area.scrollTop === 200 && !scroller.stuck(),
  );
  scroller.detach();
  check('detach stops watching the size', disconnected);
}

if (failCount) {
  console.log('\nFAIL - test_team_scroll: ' + failCount);
  process.exit(1);
}
console.log('\nOK - test_team_scroll');
