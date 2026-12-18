/* Đường LƯU của trang Cộng sự: mở lại phiên sau khi lưu, danh sách rỗng thì khoá chat,
   và lưu hỏng phải nói ra chứ không giả vờ xong.

       node tests/js/test_workspace_save.js */
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const root = path.join(__dirname, '../..');
const src = fs.readFileSync(path.join(root, 'dashboard/workspace.js'), 'utf8');
const code = src.slice(
  src.indexOf('\tfunction foldRight('),
  src.indexOf('\tfunction rightTabForKind('),
);
(async () => {
  for (const narrow of [true, false]) {
    let collapsed,
      focused = 0,
      opens = 0,
      success = true;
    const ctx = {
      dongBoNhomForm() {}, // đồng bộ ô nhóm của form cột phải, ngoài đoạn được bóc
      // chủ đã chọn hiện cột phải ở màn rộng thì lưu xong không thu cột (hàm ngoài đoạn được bóc).
      isWide: () => !narrow,
      rightRemembered: () => false,
      pageShown: true,
      chatUsable: false,
      view: {
        loai: 'agent',
        chon: { agent: 'a' },
        el: {
          querySelector: () => ({
            classList: {
              toggle: (name, value) => {
                collapsed = value;
              },
            },
          }),
        },
      },
      fetchLists: async () => {},
      drawLeft() {},
      drawHeader() {},
      selectedItem: () => ({ slug: 'a' }),
      openChat: async () => {
        opens++;
        return success;
      },
      window: { matchMedia: () => ({ matches: narrow }) },
      document: { getElementById: () => ({ focus: () => focused++ }) },
    };
    vm.createContext(ctx);
    vm.runInContext(code, ctx);
    await ctx.afterSave({ slug: 'a' }, 'agent');
    assert.equal(opens, 1);
    assert.equal(focused, 1);
    assert.equal(collapsed, !narrow);
    success = false;
    await ctx.afterSave({ slug: 'a' }, 'agent');
    assert.equal(focused, 1);
    ctx.view.chon.agent = 'b';
    await ctx.afterSave({ slug: 'a' }, 'agent');
    assert.equal(opens, 2);
  }

  // ---- Danh sách RỖNG (brain mới, tab Quy trình chưa có gì): ô nhập phải KHOÁ và nói vì sao.
  // Để nó sáng thì người dùng gõ xong bấm gửi mà canSend() trả false: không có gì xảy ra, và
  // cũng không có câu nào giải thích.
  {
    const phan =
      src.slice(src.indexOf('\tfunction openDefault('), src.indexOf('\tasync function openChat(')) +
      src.slice(src.indexOf('\tfunction drawHeader('), src.indexOf('\tfunction foldRight('));
    let ds = [],
      opens = 0;
    const o = { disabled: false, placeholder: 'cũ' },
      iden = { innerHTML: '' };
    const ctx = {
      // daTai: danh sách đã tải xong (chỉ là rỗng thật). veGiua() đọc cờ này để biết có bày màn
      // khởi đầu hay không; khung #wsOnboard không có trong DOM giả nên veKhoiDau() tự lui ra.
      listLoaded: true,
      createNew() {},
      currentList: () => ds,
      drawList() {},
      drawRight() {},
      openChat: async () => {
        opens++;
        return true;
      },
      readSpot: () => null,
      setChatUsable(v) {
        o.disabled = !v;
      },
      escapeHtml: (s) => String(s),
      t: (k) => k,
      avatarHtml: () => '',
      iconHtml: () => '',
      view: {
        loai: 'agent',
        chon: { agent: null },
        el: { querySelector: (sel) => (sel === '#wsIdentity' ? iden : null) },
      },
      selectedItem: () => ds[0] || null,
      stepsOf: () => [],
      document: { getElementById: () => o },
    };
    vm.createContext(ctx);
    vm.runInContext(phan, ctx);
    ctx.openDefault();
    assert.equal(o.disabled, true, 'empty list must disable the chat box');
    assert.equal(opens, 0);
    assert.ok(iden.innerHTML.includes('ws.none_yet'), 'empty list explains itself');
    assert.equal(o.placeholder, 'ws.none_yet');
    ds = [{ slug: 'a', name: 'X' }];
    await ctx.openDefault();
    assert.equal(opens, 1, 'a non-empty list still opens the first session');
  }

  // ---- studio.js: lưu quy trình phải hành xử y như lưu trợ lý ----
  const studio = fs.readFileSync(path.join(root, 'dashboard/studio.js'), 'utf8');
  const saveWf = studio.slice(
    studio.indexOf('\t\tasync function save() {', studio.indexOf('async function editWorkflow(')),
    studio.indexOf('\t\tfunction draw() {', studio.indexOf('async function editWorkflow(')),
  );
  assert.ok(
    /box\.querySelector\('#saveWf'\)\.onclick = save;/.test(studio),
    'the Save button runs this function',
  );
  assert.ok(
    /const saveButton = box\.querySelector\('#saveWf'\);\s*saveButton\.disabled = true/.test(
      saveWf,
    ),
    'saving must lock the button',
  );
  assert.ok(/if \(!saved\.ok\)/.test(saveWf), 'a failed save must not look like a success');
  assert.ok(
    /alert\(saveErrorText\(saved\.error\)\)/.test(saveWf),
    'server codes go through the dictionary',
  );
  assert.ok(
    /catch \(err\) \{\s*alert\(t\('ws\.save_failed'\)\)/.test(saveWf),
    'a thrown save must be reported',
  );
  assert.ok(
    /settings\.onSaved\(saved\)/.test(saveWf),
    'onSaved needs the response to select the new workflow',
  );
  assert.ok(
    saveWf.indexOf("editor.classList.remove('open')") > saveWf.indexOf('if (!saved.ok)') &&
      saveWf.indexOf('if (!saved.ok)') !== -1,
    'the editor closes only after the save is confirmed',
  );
  // Mã máy của server ("avatar_shape") KHÔNG được rơi thẳng vào alert.
  assert.ok(!/alert\(saved\.error \|\|/.test(studio), 'no raw server token in an alert');
  const bang = studio.slice(
    studio.indexOf('\tconst SAVE_ERROR_KEYS'),
    studio.indexOf('\t// ---------- Group frame shared'),
  );
  const cd = { t: (k) => k };
  vm.createContext(cd);
  // `const` trong vm là biến lexical, không thành thuộc tính của context - phải tự phơi ra.
  vm.runInContext(bang + '\nglobalThis.loiLuu = saveErrorText;', cd);
  assert.equal(cd.loiLuu('avatar_shape'), 'ws.err_avatar_shape');
  assert.equal(cd.loiLuu('avatar_palette'), 'ws.err_avatar_palette');
  for (const la of ['', undefined, null, 'boom', '__proto__', 'toString'])
    assert.equal(cd.loiLuu(la), 'ws.save_failed', 'unknown codes fall back to the generic line');
  // Từ điển phải có đủ cả hai thứ tiếng, không thì người dùng đọc trơ tên key.
  for (const f of ['vi', 'en']) {
    const tu = JSON.parse(
      fs.readFileSync(path.join(root, 'dashboard/i18n/' + f + '.json'), 'utf8'),
    );
    for (const k of [
      'ws.none_yet',
      'ws.err_avatar_shape',
      'ws.err_avatar_palette',
      'qs.tts_can_mic',
    ])
      assert.ok(tu[k], f + ' thiếu key ' + k);
  }
  console.log(
    'OK save retries unavailable session, locks chat when empty, workflow save reports failures',
  );
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
