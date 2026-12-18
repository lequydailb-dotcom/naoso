/* Ô chọn model của Agent (Studio) phải đầy đủ như trình chọn model chính.

       node tests/js/test_studio_chon_model_agent.js

   Yêu cầu: trước đó ô này gõ cứng đúng hai nhà (Claude + ChatGPT).
   Sửa cho đúng gồm ba phần, thiếu phần nào cũng thành lỗi âm thầm:

     1. Lấy danh sách từ CÙNG nguồn với trình chọn model chính (/settings -> model.providers),
        để kết nối thêm nhà ở trang Models là ô này có ngay - không phải nhớ sửa hai chỗ.
     2. Lọc theo cờ `agent_ok` server trả về: server chỉ dựng nổi engine agent cho một số
        nhà, bày thêm là hứa suông (agent sẽ lặng lẽ chạy Claude).
     3. Giá trị phải mang theo TÊN NHÀ, không chỉ tên model: cùng một tên model có ở hai nhà
        (gemini-2.5-pro ở Gemini CLI lẫn Gemini API), lưu mỗi tên là server phải đoán.

   Bổ sung: "phần lựa chọn về ui đang khác với chọn model nền
   thực sự, như việc không có tìm kiếm, không khoá những model không chọn được".
     4. Không còn <select> thuần: dùng CHUNG thân bảng chọn với thanh model dưới khung chat
        (window.NaotaModelList trong model-list.js), nên có ô tìm và có nhà bị khoá.
     5. Nhà CHƯA cắm key không bị lọc mất nữa - nó hiện ra kèm ổ khoá, model-list.js lo phần
        vẽ. Lọc `configured` như bản cũ là giấu mất lựa chọn người dùng cần biết. */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const SRC = fs.readFileSync(path.join(ROOT, 'dashboard', 'studio.js'), 'utf8');
const LIST = fs.readFileSync(path.join(ROOT, 'dashboard', 'model-list.js'), 'utf8');
const HTML = fs.readFileSync(path.join(ROOT, 'dashboard', 'index.html'), 'utf8');

let fails = [];
function check(name, cond, extra) {
  console.log(
    (cond ? 'ok   ' : 'FAIL ') + name + (cond || extra === undefined ? '' : '  [' + extra + ']'),
  );
  if (!cond) fails.push(name);
}

// Bóc đúng phần trình sửa trợ lý (chọn model, dựng form, editAgent) để không bắt nhầm chỗ khác.
const i = SRC.indexOf('// ---------- Assistant model choice ----------');
const j = SRC.indexOf('// ---------- Skill picker inside the assistant form', i);
const FN = SRC.slice(i, j > i ? j : undefined);
const EDIT = FN.slice(FN.indexOf('async function editAgent('));
check('tìm thấy editAgent', i !== -1 && EDIT.length > 0 && FN.length > EDIT.length);
// Bỏ dòng chú thích: canary phải soi MÃ CHẠY, không phải câu giải thích vì sao bỏ nó đi.
const CHAY = FN.split('\n')
  .filter((l) => !l.trim().startsWith('//'))
  .join('\n');

// Hai lượt mạng nền của form (danh sách skill + /settings) nằm trong duLieuForm(): nó giữ
// kết quả một lát vì trang Cộng sự dựng lại form này mỗi lần bấm sang một trợ lý khác.
const k = SRC.indexOf('async function loadFormSources(');
const FORM = SRC.slice(k, SRC.indexOf('\n\tfunction forgetFormCache', k));

// ---- 1. Nguồn danh sách ----
check(
  'editAgent lấy dữ liệu form qua loadFormSources()',
  k !== -1 && /Promise\.all\(\[loadFormSources\(\)/.test(EDIT),
);
check(
  'đọc /settings (cùng nguồn với trình chọn model chính)',
  FORM.indexOf("requestJson('/settings')") !== -1,
);
check(
  'đọc /skills của đúng brain đang chọn',
  /requestJson\(`\/skills\?brain=\$\{encodeURIComponent\(brain\)\}`\)/.test(FORM) &&
    /const brain = currentBrain\(\);/.test(FORM),
);
check(
  'bộ nhớ tạm khoá theo brain và có hạn dùng',
  /formCache\.brain === brain/.test(FORM) && /FORM_TTL/.test(FORM),
);
check('duyệt model.providers', /\(settings\.model \|\| \{\}\)\.providers/.test(FN));
check(
  'CANARY: không còn gõ cứng riêng hai nhà Claude + ChatGPT',
  CHAY.indexOf('provider=anthropic-cli') === -1,
);

// ---- 2. Lọc agent_ok, nhưng KHÔNG lọc configured ----
check(
  'lọc theo agent_ok để không bày lựa chọn hứa suông',
  /filter\(\(p\) => p\.agent_ok\)/.test(CHAY),
);
check(
  'CANARY: không lọc `configured` nữa (nhà chưa cắm key phải hiện ra có ổ khoá)',
  CHAY.indexOf('p.agent_ok && p.configured') === -1,
);
check(
  'vẫn biết đã kết nối nhà nào để chọn câu dẫn phù hợp',
  /anyConnected: providers\.some\(\(p\) => p\.configured\)/.test(CHAY),
);

// ---- 3. Giá trị mang theo tên nhà ----
check('có hằng ngăn cách provider::model', SRC.indexOf("const MODEL_SEP = '::'") !== -1);
check(
  'mỗi dòng model ghép kèm nhà',
  /return this\.model \? this\.provider \+ MODEL_SEP \+ this\.model : '';/.test(FN),
);
check(
  'lưu thì tách ra thành model + model_provider',
  /const \{ provider, model \} = splitModelValue\(box\.querySelector\('#agModel'\)\.value\);/.test(
    FN,
  ) && /model,\s*model_provider: provider,/.test(FN),
);
check(
  'tách bằng chỉ số ký tự đầu tiên (tên model có thể chứa dấu / hay :)',
  FN.indexOf('value.indexOf(MODEL_SEP)') !== -1,
);

// ---- 4. Dùng CHUNG thân bảng với thanh model dưới khung chat ----
check(
  'gọi window.NaotaModelList.render, không tự dựng bản thứ hai',
  /window\.NaotaModelList\.render\(/.test(CHAY),
);
check(
  'CANARY: không còn <select> cho model của agent',
  CHAY.indexOf('<select id="agModel">') === -1,
);
check(
  'vẫn còn một ô mang id agModel để chỗ lưu đọc ra (nay là input ẩn)',
  /id="agModel"/.test(FN) && FN.indexOf("box.querySelector('#agModel').value") !== -1,
);
check(
  'model-list.js được nạp TRƯỚC studio.js trong index.html',
  // Studio.js is a lazy file, listed in the naota-lazy block near the top of index.html, so a raw
  // position no longer says which runs first. The shared helper knows eager files run before lazy ones.
  require('./_thu_tu_nap.js').napTruoc('model-list.js', ['studio.js'], HTML),
);
check(
  'model-list.js cũng được nạp trước model-picker.js (thanh chat dùng chung)',
  HTML.indexOf('/static/model-list.js') < HTML.indexOf('/static/model-picker.js'),
);

// ---- 5. Không làm hỏng agent cũ / model đã lưu ----
check(
  'agent CŨ chỉ lưu tên model vẫn dò được đúng nhà (không nhảy về Mặc định)',
  /const providerOfModel = \(model\) =>/.test(CHAY) &&
    /agent\.model_provider\) \|\| providerOfModel\(model\)/.test(CHAY),
);
check(
  "model đã lưu mà nhà đã ngắt vẫn nói rõ 'đang lưu' (khoá i18n studio.saved_suffix)",
  CHAY.indexOf("t('studio.saved_suffix')") !== -1,
);
check(
  'vẫn còn lựa chọn Mặc định (khoá i18n studio.model_default)',
  CHAY.indexOf("t('studio.model_default')") !== -1,
);

// ---- 6. Một nhà lỗi không được kéo cả ô chọn chết; Codex vẫn ép lấy live ----
// lỗi mạng khi làm mới NGẦM thì giữ danh sách cũ; chỉ khi chưa từng có gì mới ghi
// mảng rỗng. Vẫn là "nuốt lỗi, không ném".
check(
  'model-list.js nuốt lỗi mạng của một nhà, trả mảng rỗng',
  // 2026-11-13: the catch now RETURNS the entry (the list in hand, else an empty one) and one place stores it;
  // tests/js/test_model_list_empty_reason.js runs both cases for real.
  /\.catch\(\(\) => \{[\s\S]{0,400}c && c\.models\.length \? \{ models: c\.models, ts: Date\.now\(\), why: "" \} : \{ models: \[\], ts: Date\.now\(\), why: "" \}/.test(
    LIST,
  ),
);
check(
  'Codex vẫn ép lấy danh sách live (catalog của nó vốn rỗng)',
  LIST.indexOf('pid === "openai-oauth" ? "&refresh=1"') !== -1,
);
check(
  'CANARY: studio KHÔNG còn tự gọi /provider/models (đã uỷ cho model-list.js, nạp lười)',
  CHAY.indexOf('/provider/models') === -1,
);

// ---- 7. Chưa kết nối nhà nào thì nói thẳng, không để ô trống khó hiểu ----
check(
  'có câu dẫn khi chưa kết nối nhà nào (khoá i18n studio.model_none)',
  CHAY.indexOf("t('studio.model_none')") !== -1,
);

console.log();
if (fails.length) {
  console.log('THAT BAI ' + fails.length + ': ' + fails.join(', '));
  process.exit(1);
}
console.log('OK - test_studio_chon_model_agent: tat ca pass');
