/* Trang Cộng sự không còn "thi thoảng không thấy gì" vì một lượt tải danh sách CŨ về muộn.

       node tests/js/test_cong_su_danh_sach_cu.js

   Lỗi đã gặp: brain "My Second Brain" có trợ lý mà trang Cộng sự hiện "Chưa có cộng sự
   nào". Mở app thẳng vào trang này: danh sách brain từ server chưa về nên ô chọn brain tạm là brain mặc định,
   trang tải danh sách của brain đó (rỗng); brain thật về thì trang dựng lại và tải đúng. Lượt tải cũ vẫn đang
   bay, và nếu nó về SAU thì nó đè danh sách đúng bằng danh sách rỗng. Ngoài ra server trả {"error"} cũng bị
   coi là "không có ai", thay vì báo lỗi kèm nút Thử lại.

   Chạy THẬT hàm taiDanhSach (cắt từ workspace.js) với mạng giả điều khiển được thứ tự trả về. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const WS = fs.readFileSync(path.join(__dirname, '..', '..', 'dashboard', 'workspace.js'), 'utf8');
const fails = [];
const check = (name, cond, detail) => {
  console.log((cond ? 'ok   ' : 'FAIL ') + name + (cond ? '' : '  [' + detail + ']'));
  if (!cond) fails.push(name);
};

// fetchLists plus refreshSideState, the helper it calls to start the side requests.
const i = WS.indexOf('\tasync function fetchLists() {');
const j = WS.indexOf('\tfunction refreshSideState() {', i);
const fn = WS.slice(i, WS.indexOf('\n\t}\n', j) + 4);
check('tìm thấy fetchLists', i !== -1 && j !== -1 && fn.length > 100, fn.slice(0, 80));

function dung() {
  const cho = []; // các lời gọi mạng đang chờ: {url, resolve}
  const ctx = {
    view: { agents: [], workflows: [] },
    listLoaded: false,
    mountCount: 1,
    _brain: 'brain',
    brainKey() {
      return ctx._brain;
    },
    sortByRecent: (ds) => ds,
    getJson: (url) => new Promise((res) => cho.push({ url, res })),
    cho,
    // T0 nhóm chat team: taiDanhSach mở lượt đọc trạng thái Cộng hưởng riêng sau khi có danh sách. Test này chỉ soi
    // thứ tự trả về của danh sách nên lượt đó không làm gì.
    fetchAutoState: () => Promise.resolve(false),
    pageShown: false,
    drawList() {},
    // taiDanhSach cũng đọc số việc của từng trợ lý (badge riêng, khác công tắc Auto). Không liên quan thứ tự.
    fetchJobCounts: () => Promise.resolve(false),
    // and the unread counts and mute of every partner (one request). Not about the order either.
    fetchUnread: () => Promise.resolve(false),
  };
  vm.createContext(ctx);
  vm.runInContext(fn + '\nglobalThis.fetchLists = fetchLists;', ctx);
  return ctx;
}
const traLoi = (ctx, brainPart, agents) =>
  ctx.cho
    .filter((c) => c.url.indexOf(brainPart) !== -1 && !c.xong)
    .forEach((c) => {
      c.xong = true;
      c.res(c.url.indexOf('/agents') === 0 ? { agents } : { workflows: [] });
    });

(async () => {
  // ---- 1. Lượt cũ (brain mặc định) về SAU lượt mới (brain thật) ----
  const c = dung();
  const cu = c.fetchLists(); // lần dựng 1, brain mặc định
  c.mountCount = 2;
  c._brain = 'path:D:/brains/My Second Brain';
  const moi = c.fetchLists(); // lần dựng 2, brain thật
  traLoi(c, 'Bullet', [{ slug: 'thu-ky', name: 'Thư ký' }]);
  const kqMoi = await moi;
  traLoi(c, 'brain=brain', []); // lượt cũ về muộn, danh sách rỗng
  const kqCu = await cu;
  check('lượt mới ghi danh sách thật', kqMoi === true, kqMoi);
  check(
    'lượt cũ về muộn bị bỏ, không đè thành rỗng',
    kqCu === false && c.view.agents.length === 1,
    JSON.stringify(c.view.agents),
  );

  // ---- 2. Đổi brain mà không dựng lại (vẫn phải bỏ kết quả của brain cũ) ----
  const c2 = dung();
  const p = c2.fetchLists();
  c2._brain = 'path:D:/brains/Khac';
  traLoi(c2, 'brain=brain', []);
  check(
    'kết quả của brain cũ bị bỏ khi brain đã đổi',
    (await p) === false && c2.listLoaded === false,
  );

  // ---- 3. Server trả lỗi: báo lỗi, không giả làm danh sách rỗng ----
  const c3 = dung();
  const p3 = c3.fetchLists();
  c3.cho.forEach((x) => {
    x.res(x.url.indexOf('/agents') === 0 ? { error: 'Không đọc được thư mục' } : { workflows: [] });
  });
  let nem = null;
  try {
    await p3;
  } catch (e) {
    nem = e;
  }
  check(
    'server trả {error}: ném lỗi để trang hiện Thử lại',
    !!nem && /Không đọc được/.test(String(nem.message)),
    String(nem),
  );
  check('server trả lỗi: không đánh dấu đã tải', c3.listLoaded === false);

  // ---- 4. Hợp đồng với nơi gọi ----
  check('mountPage tăng mountCount mỗi lần dựng', /openTicket\+\+;\s*mountCount\+\+;/.test(WS));
  check(
    'nơi gọi lúc dựng trang bỏ qua kết quả cũ',
    /fetchLists\(\)\s*\.then\(function \(fresh\) \{\s*if \(fresh === false \|\| mountNow !== mountCount\) return;/.test(
      WS,
    ),
  );
  check(
    'lỗi của lượt cũ không vẽ đè lên trang mới',
    /\.catch\(function \(\) \{\s*if \(mountNow !== mountCount\) return;/.test(WS),
  );

  if (fails.length) {
    console.log('\nĐỎ ' + fails.length + ' mục: ' + fails.join(', '));
    process.exit(1);
  }
  console.log('\nTất cả xanh.');
})();
