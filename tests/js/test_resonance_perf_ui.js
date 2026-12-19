// Thẻ mục tiêu Resonance: không dội request lên máy chủ, không vẽ lại theo bình phương số thẻ.
//
//     python tests/run.py --js resonance_perf_ui -v
//
// Nạp cả file dashboard/chat-resonance.js vào vm, cho DOM và fetch giả biết đếm, rồi đếm số
// request và số lần gán innerHTML (không đo thời gian thật). Trước khi sửa, 50 thẻ của cùng một
// mục tiêu gửi 50 GET và gán innerHTML 2.500 lần.
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const resonanceJs = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'chat-resonance.js'),
  'utf8',
);

let failCount = 0;
function check(label, passed, detail) {
  const extra = passed || detail === undefined ? '' : '  ' + JSON.stringify(detail);
  console.log((passed ? 'ok   ' : 'FAIL ') + label + extra);
  if (!passed) failCount++;
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

// Dựng một trang giả có chat-resonance.js chạy bên trong. `goalsById` là dữ liệu máy chủ giả
// trả về cho GET /goals/<id>. Request không tự xong: phải gọi flush() thì mới trả lời.
function makePage(goalsById) {
  const page = { requests: [], writes: 0, els: [], brain: '/brain-a' };
  const pendingReplies = [];

  function createElement() {
    let html = '';
    return {
      attrs: {},
      classList: { toggle() {} },
      setAttribute(name, value) {
        this.attrs[name] = value;
      },
      getAttribute(name) {
        return this.attrs[name];
      },
      set innerHTML(value) {
        page.writes++;
        html = value;
      },
      get innerHTML() {
        return html || '';
      },
    };
  }

  const document = {
    readyState: 'loading',
    addEventListener() {},
    querySelectorAll(selector) {
      const goalFilter = /data-goal="([^"]+)"/.exec(selector);
      return page.els.filter((el) => !goalFilter || el.attrs['data-goal'] === goalFilter[1]);
    },
    createElement,
  };

  function fetch(url) {
    page.requests.push(url);
    const goalId = decodeURIComponent(/\/goals\/([^?]+)/.exec(url)[1]);
    const body = { goal: goalsById[goalId] };
    return new Promise((resolve) => {
      pendingReplies.push(() => resolve({ status: 200, json: () => Promise.resolve(body) }));
    });
  }

  const sandbox = {
    document,
    window: { t: (key) => key, currentBrainPath: () => page.brain },
    fetch,
  };
  vm.createContext(sandbox);
  vm.runInContext(resonanceJs, sandbox);
  const resonance = sandbox.window.NaotaResonance;

  const chatColumn = { querySelector: () => null, appendChild: (el) => page.els.push(el) };
  page.addCard = (goalId) => resonance.ve(chatColumn, { goal_id: goalId });
  page.flush = async () => {
    for (const reply of pendingReplies.splice(0)) reply();
    for (let round = 0; round < 5; round++) await settle();
  };
  return page;
}

function goal(id, revision) {
  return {
    goal_id: id,
    status: 'active',
    revision: revision || 1,
    criteria: [],
    understanding: 'Mục tiêu ' + id,
  };
}

// Mở lại hội thoại có nhiều tin báo: 50 thẻ cùng một mục tiêu nạp một lúc.
async function checkManyCardsOneGoal() {
  const page = makePage({ g1: goal('g1') });
  for (let n = 0; n < 50; n++) page.addCard('g1');
  const writesWhileLoading = page.writes;
  await page.flush();
  const drawsAfterReply = page.writes - writesWhileLoading;
  check('50 thẻ một mục tiêu: chỉ một GET', page.requests.length === 1, page.requests.length);
  check(
    '50 thẻ: số lần vẽ tăng tuyến tính (50 lần khi có kết quả, không phải 2.500)',
    drawsAfterReply === 50,
    drawsAfterReply,
  );
  const fullCards = page.els.filter((el) => !/see_latest/.test(el.innerHTML));
  check(
    'chỉ thẻ cuối cùng vẽ đầy đủ, các thẻ trước ở dạng gọn',
    fullCards.length === 1 && fullCards[0] === page.els[49],
  );
}

// Hai mục tiêu xen kẽ: mỗi mục tiêu một GET, thẻ nào cũng nhận đúng mục tiêu của mình.
async function checkTwoGoals() {
  const page = makePage({ a: goal('a'), b: goal('b') });
  for (let n = 0; n < 10; n++) {
    page.addCard('a');
    page.addCard('b');
  }
  await page.flush();
  const eachCardRight = page.els.every(
    (el) => el._goal && el._goal.goal_id === el.attrs['data-goal'],
  );
  check(
    'hai mục tiêu: hai GET, thẻ nào cũng mang đúng mục tiêu',
    page.requests.length === 2 && eachCardRight,
  );
}

// Đổi brain lúc request còn đang chờ: kết quả của brain cũ phải bị bỏ.
async function checkBrainSwitch() {
  const page = makePage({ g1: goal('g1') });
  page.addCard('g1');
  const writesBefore = page.writes;
  page.brain = '/brain-b';
  await page.flush();
  check(
    'đổi brain giữa chừng: không vẽ kết quả của brain cũ',
    page.writes === writesBefore && !page.els[0]._goal,
  );
  check(
    'request ghi đúng brain tại lúc gửi',
    page.requests[0].indexOf(encodeURIComponent('/brain-a')) > 0,
  );
  page.addCard('g1');
  check(
    'thẻ thêm sau khi đổi brain gửi request mới cho brain mới, không bám request cũ',
    page.requests.length === 2 && page.requests[1].indexOf(encodeURIComponent('/brain-b')) > 0,
  );
}

// Request đã xong thì thôi; tin báo mới tới thì thẻ mới phải hỏi lại, không lấy bộ nhớ đệm.
async function checkNoStaleReuse() {
  const page = makePage({ g1: goal('g1', 1) });
  page.addCard('g1');
  await page.flush();
  page.addCard('g1');
  check('thẻ mới không dùng lại request đã xong mà đọc trạng thái mới', page.requests.length === 2);
}

async function main() {
  await checkManyCardsOneGoal();
  await checkTwoGoals();
  await checkBrainSwitch();
  await checkNoStaleReuse();
  check(
    'bấm nút xong luôn đọc lại trạng thái mới, không bám vào request đang chạy',
    /load\(el, true\)/.test(resonanceJs) && /if \(cur && !fresh\)/.test(resonanceJs),
  );

  if (failCount) {
    console.log('\n' + failCount + ' FAIL');
    process.exit(1);
  }
  console.log('\nOK');
}

main();
