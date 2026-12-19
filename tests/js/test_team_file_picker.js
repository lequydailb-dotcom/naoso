// Ô chọn file của chat Team phải được gắn VÀO trang trước khi mở, và ở yên đó tới khi chọn xong.
// Lỗi chủ gặp trên iPhone ngày 15/11/2026: chọn mấy tấm ảnh trong chat Team mà không đính kèm được
// tấm nào. Thẻ input được bấm khi chưa nằm trong trang, nên Safari iOS có thể vứt nó đi trong lúc
// chuẩn bị ảnh, và sự kiện change không bao giờ tới.
//
// Run: node tests/js/test_team_file_picker.js
'use strict';
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const teamsSource = fs.readFileSync(path.join(dashboardDir, 'teams.js'), 'utf8');

let failCount = 0;
function check(label, passed, detail) {
  const suffix = passed || !detail ? '' : '  ' + detail;
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failCount++;
}

// DOM tí hon: chỉ đủ cho một <input type="file"> và document.body. Mọi thao tác được ghi vào
// domEvents theo dạng [tên, phần tử, ...] để kiểm thứ tự gắn rồi mới bấm.
const domEvents = [];

const fakeBody = {
  kids: [],
  appendChild(node) {
    node.parentNode = fakeBody;
    this.kids.push(node);
    domEvents.push(['append', node]);
    return node;
  },
  removeChild(node) {
    this.kids = this.kids.filter((kid) => kid !== node);
    node.parentNode = null;
    domEvents.push(['remove', node]);
    return node;
  },
};

function makeFileInput() {
  const listeners = {};
  const input = {
    tagName: 'INPUT',
    type: '',
    accept: '',
    multiple: false,
    className: '',
    style: {},
    files: [],
    parentNode: null,
    addEventListener(eventName, handler) {
      if (!listeners[eventName]) listeners[eventName] = [];
      listeners[eventName].push(handler);
    },
    fire(eventName) {
      for (const handler of listeners[eventName] || []) handler({ target: input });
    },
    click() {
      domEvents.push(['click', input, input.parentNode === fakeBody]);
    },
  };
  return input;
}

global.document = {
  body: fakeBody,
  createElement: (tag) => (tag === 'input' ? makeFileInput() : {}),
};

const Teams = require(path.join(dashboardDir, 'teams.js'));
check('pickFiles is exported so tests can reach it', typeof Teams.pickFiles === 'function');

// Ca 1: chọn nhiều ảnh. Ô chọn đã nằm trong trang lúc mở, nhận nhiều file và trao hết đi.
let received = null;
const firstPicker = Teams.pickFiles((files) => {
  received = files;
});
const firstClick = domEvents.find((event) => event[0] === 'click');
check(
  'the picker is in the page BEFORE it is opened',
  firstClick && firstClick[1] === firstPicker && firstClick[2] === true,
  JSON.stringify(domEvents.map((event) => event[0])),
);
check(
  'the picker accepts several files',
  firstPicker.type === 'file' && firstPicker.multiple === true && !firstPicker.accept,
);
check('the picker is invisible', firstPicker.style.display === 'none');

firstPicker.files = ['IMG_1.jpeg', 'IMG_2.jpeg', 'IMG_3.jpeg'].map((name) => ({ name }));
firstPicker.fire('change');
check(
  'every chosen photo arrives at the composer',
  received && received.length === 3 && received[2].name === 'IMG_3.jpeg',
  JSON.stringify(received),
);
check(
  'the picker remains in the page after picking (files may still be uploading)',
  firstPicker.parentNode === fakeBody,
);

// Ca 2: vài trình duyệt bắn change rỗng; khi đó không được gọi gì.
received = null;
firstPicker.files = [];
firstPicker.fire('change');
check('an empty change calls nothing', received === null);

// Ca 3: lần chọn sau thay ô cũ, lúc nào cũng chỉ một input ẩn.
const secondPicker = Teams.pickFiles(() => {});
check(
  'a new pick takes the old picker out of the page',
  firstPicker.parentNode === null &&
    secondPicker.parentNode === fakeBody &&
    fakeBody.kids.length === 1,
);

// Ca 4: đóng hộp chọn mà không chọn gì thì ô chọn bị gỡ.
secondPicker.fire('cancel');
check(
  'cancelling removes the picker',
  secondPicker.parentNode === null && fakeBody.kids.length === 0,
);

// Ca 5: ô chọn cho một loại file (nhập Team từ .zip) chỉ nhận một file.
const zipPicker = Teams.pickFiles(() => {}, '.zip,application/zip');
check(
  'a typed picker accepts a single file of that type',
  zipPicker.accept === '.zip,application/zip' && zipPicker.multiple === false,
);
zipPicker.fire('cancel');

// Ca 6: không để ô chọn tách rời quay lại. teams.js chỉ tạo input ở pickFiles, và mọi chỗ cần
// chọn file đều gọi qua nó.
check(
  'teams.js creates an <input> in exactly one place',
  (teamsSource.match(/createElement\('input'\)/g) || []).length === 1,
);
const callerPatterns = [
  [
    'chat attachments go through pickFiles',
    /data\.plusAttach\) \{\s*setPlusMenu\(false\);\s*return pickFiles\(addAttachments\);\s*\}/,
  ],
  [
    'adding team documents goes through pickFiles',
    /data\.infoAddFile\) return pickFiles\(uploadTeamDocs\)/,
  ],
  [
    'documents in the create dialog go through pickFiles',
    /tmp-doc-upload'\)\) return pickFiles\(pickerUploadDocs\)/,
  ],
  ['team import goes through pickFiles', /pickFiles\(function \(fileList\) \{\s*var fileObj = fileList\[0\];/],
];
for (const [label, pattern] of callerPatterns) {
  check(label, pattern.test(teamsSource));
}

delete global.document;
if (failCount) {
  console.log('\nFAIL - test_team_file_picker: ' + failCount);
  process.exit(1);
}
console.log('\nOK - test_team_file_picker');
