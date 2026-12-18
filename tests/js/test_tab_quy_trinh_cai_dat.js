/* Trang Cộng sự: mở một QUY TRÌNH là cột phải về tab Cài đặt (nút Chạy quy trình nằm ở đó),
   còn trợ lý vẫn mở ở Lịch sử như đã chốt. Hai loại NHỚ TAB RIÊNG, và tab của quy trình
   không ghi xuống localStorage: "khởi đầu vào luôn cài đặt" là điều yêu cầu,
   nhớ tab cũ qua F5 là làm ngược lại.

   Chạy: node tests/js/test_tab_quy_trinh_cai_dat.js
   Ghi chú: KHÔNG dùng ký tự em dash. */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const root = path.join(__dirname, '..', '..');
const ws = fs.readFileSync(path.join(root, 'dashboard', 'workspace.js'), 'utf8');

let fails = [];
function check(name, cond) {
  console.log((cond ? 'ok   ' : 'FAIL ') + name);
  if (!cond) fails.push(name);
}

// ---- 1. Hình dạng nguồn: hai ô nhớ riêng, mặc định đúng ----
check(
  'S có ô nhớ tab theo loại, quy trình mặc định Cài đặt, trợ lý mặc định Lịch sử',
  /tabCua: \{ agent: 'lichsu', workflow: 'cai' \}/.test(ws),
);
check(
  'mở trang: tab trợ lý lấy từ localStorage, tab quy trình LUÔN về Cài đặt',
  /view\.tabCua = \{ agent: view\.tabPhai, workflow: 'cai' \};\s*\n\s*view\.tabPhai = view\.tabCua\[view\.loai\] \|\| view\.tabPhai;/.test(
    ws,
  ),
);
check(
  'CANARY: mặc định của trợ lý vẫn là Lịch sử (quyết định này không bị lật)',
  /tabPhai: 'lichsu'/.test(ws) &&
    /RIGHT_TABS\.indexOf\(savedTab\) >= 0 \? savedTab : 'lichsu'/.test(ws),
);
check(
  'vẽ cột phải chọn tab THEO LOẠI đang xem (cả khi có mục lẫn khi trống)',
  (ws.match(/pickRightTab\(rightTabForKind\(\)\)/g) || []).length >= 2 &&
    /function rightTabForKind\(\) \{\s*return \(view\.tabCua && view\.tabCua\[view\.loai\]\) \|\| view\.tabPhai;\s*\}/.test(
      ws,
    ),
);
check(
  'chỉ tab của trợ lý mới ghi xuống localStorage',
  /if \(view\.loai !== 'workflow'\) \{\s*try \{\s*localStorage\.setItem\('naota_ws_rtab', view\.tabPhai\);\s*\}/.test(
    ws,
  ),
);

// ---- 2. Hành vi: bóc chonTabPhai ra chạy thật ----
const iBat = ws.indexOf('\tfunction pickRightTab(tab) {');
const iKet = ws.indexOf('\n\t}\n', iBat) + 4;
const doan = ws.slice(iBat, iKet);
check(
  'bóc được pickRightTab',
  iBat > 0 && /function pickRightTab/.test(doan) && /returnVaultTree\(\)/.test(doan),
);

function dungCtx(loai, tabCua) {
  const kho = {};
  const nut = [],
    khung = [];
  const el = {
    querySelectorAll: (q) => (q === '[data-rtab]' ? nut : q === '[data-rpane]' ? khung : []),
    querySelector: () => null,
  };
  const ctx = {
    view: { loai: loai, el: el, tabPhai: 'lichsu', tabCua: tabCua },
    RIGHT_TABS: ['lichsu', 'files', 'cai'],
    localStorage: {
      getItem: (k) => (k in kho ? kho[k] : null),
      setItem(k, v) {
        kho[k] = String(v);
      },
    },
    window: {
      NaotaVaultPanel: {
        borrow() {
          return true;
        },
        giveBack() {},
      },
    },
    returnVaultTree() {},
    // The red dots on the History and Jobs tabs (workspace.js helper, outside the cut).
    paintRightTabDots() {},
    // rời tab Công việc thì gỡ tab đó (biến của workspace.js, ngoài đoạn được bóc).
    jobsPanel: null,
    kho: kho,
  };
  vm.createContext(ctx);
  vm.runInContext(doan, ctx);
  return ctx;
}

// Quy trình: đổi tab thì nhớ TRONG PHIÊN (S.tabCua.workflow) nhưng KHÔNG ghi localStorage.
{
  const c = dungCtx('workflow', { agent: 'lichsu', workflow: 'cai' });
  c.pickRightTab('lichsu');
  check(
    'quy trình: đổi sang Lịch sử thì S.tabCua.workflow nhớ',
    c.view.tabCua.workflow === 'lichsu' && c.view.tabPhai === 'lichsu',
  );
  check('quy trình: KHÔNG ghi naota_ws_rtab (F5 là về Cài đặt)', !('naota_ws_rtab' in c.kho));
  check('quy trình: ô nhớ của trợ lý không bị đè', c.view.tabCua.agent === 'lichsu');
}
// Trợ lý: vẫn nhớ qua localStorage như trước.
{
  const c = dungCtx('agent', { agent: 'lichsu', workflow: 'cai' });
  c.pickRightTab('files');
  check(
    'trợ lý: đổi tab thì ghi naota_ws_rtab như cũ',
    c.kho['naota_ws_rtab'] === 'files' && c.view.tabCua.agent === 'files',
  );
  check('trợ lý: ô nhớ của quy trình vẫn là Cài đặt', c.view.tabCua.workflow === 'cai');
}
// Không có S.tabCua (khung test cũ) thì vẫn chạy, không ném lỗi.
{
  const c = dungCtx('agent', undefined);
  let loi = null;
  try {
    c.pickRightTab('cai');
  } catch (e) {
    loi = e;
  }
  check('thiếu S.tabCua vẫn không ném lỗi', !loi && c.view.tabPhai === 'cai');
}

if (fails.length) {
  console.log('\nFAIL:', fails.length, fails);
  process.exit(1);
}
console.log('\nOK - tab quy trình mở ở Cài đặt');
