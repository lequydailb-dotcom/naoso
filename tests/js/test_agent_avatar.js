/* Hình đại diện của trợ lý (dashboard/agent-avatar.js).

   Kiểm: nhân dạng đã lưu giữ nguyên, trợ lý cũ không có avatar vẫn ra hình cố định, SVG dựng ra
   an toàn, đổi chủ đề vẽ lại được cả khi DOM mang tên bảng màu lạ, nhịp chớp mắt lệch nhau,
   và ô xem thử liếc đúng hướng.

       node tests/js/test_agent_avatar.js */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.join(__dirname, '../..');
const readDashboard = (file) => fs.readFileSync(path.join(repoRoot, 'dashboard', file), 'utf8');

// Cắt khối khai báo hình và bảng màu THẬT trong pet.js: thư viện linh vật đổi hình hay đổi màu
// thì test này thấy ngay.
const petSource = readDashboard('pet.js');
const petCatalog = petSource.slice(
  petSource.indexOf('const outline ='),
  petSource.indexOf('// END OF CATALOGUE'),
);

// Trang giả: chỉ đủ hai bộ chọn mà avatar dùng lúc đổi chủ đề, và nơi giữ listener của window.
const windowListeners = {};
const fakeQueryResults = { '.agent-avatar': [], '.aa-colors [data-palette]': [] };
const sandbox = {
  window: {
    addEventListener(eventName, handler) {
      windowListeners[eventName] = handler;
    },
  },
  document: {
    addEventListener() {},
    querySelectorAll: (selector) => fakeQueryResults[selector] || [],
  },
};
vm.createContext(sandbox);
vm.runInContext(petCatalog, sandbox);

const fakeSvg = '<svg><path/><ellipse/><ellipse/></svg>';
// Như pet.js thật: tên bảng màu không có thì toneOf trả null.
sandbox.window.NaotaPet = {
  shapes: () => sandbox.SHAPES,
  palettes: () => sandbox.PALETTES,
  previewSvg: () => fakeSvg,
  toneOf: (paletteName) => (sandbox.PALETTES[paletteName] ? ['#112233', '#445566'] : null),
};
const avatarSource = readDashboard('agent-avatar.js');
vm.runInContext(avatarSource, sandbox);
const Avatar = sandbox.window.NaotaAvatar;

const owns = (table, key) => Object.prototype.hasOwnProperty.call(table, key);
const isKnownShape = (name) => owns(sandbox.SHAPES, name);
const isKnownPalette = (name) => owns(sandbox.PALETTES, name);

// ----- Nhân dạng và markup -----
const storedLook = { shape: 'pentagon', palette: 'pink' };
assert.equal(JSON.stringify(Avatar.of({ avatar: storedLook })), JSON.stringify(storedLook));
// Trợ lý cũ chỉ có slug: hai lần hỏi phải ra cùng một hình.
const legacyFirst = JSON.stringify(Avatar.of({ slug: 'legacy' }));
assert.equal(legacyFirst, JSON.stringify(Avatar.of({ slug: 'legacy' })));
for (let round = 0; round < 40; round++) {
  const picked = Avatar.random();
  assert(isKnownShape(picked.shape));
  assert(isKnownPalette(picked.palette));
}
// Giá trị độc trong frontmatter phải bị thay bằng hình và màu có thật.
const poisoned = Avatar.of({ slug: 'legacy', avatar: { shape: '__proto__', palette: '<script>' } });
assert(isKnownShape(poisoned.shape));
assert(isKnownPalette(poisoned.palette));

const thinkingMarkup = Avatar.html({ avatar: storedLook }, 26, 'thinking');
assert(
  thinkingMarkup.includes('data-shape="pentagon"') &&
    thinkingMarkup.includes('data-state="thinking"'),
);
const countMatches = (text, pattern) => (text.match(pattern) || []).length;
assert.equal(countMatches(thinkingMarkup, /<g\b/g), countMatches(thinkingMarkup, /<\/g>/g));
assert(thinkingMarkup.includes('aa-eyes') && thinkingMarkup.includes('aa-gaze'));

// html() ai cũng gọi được, có thể truyền chuỗi bất kỳ, nên hai thuộc tính data-* phải qua esc().
assert(/data-shape="' \+\s*esc\(identity\.shape\)/.test(avatarSource), 'data-shape chưa được escape');
assert(/data-palette="' \+\s*esc\(identity\.palette\)/.test(avatarSource), 'data-palette chưa được escape');
// Object.hasOwn đòi Safari 15.4 trở lên, mà dashboard còn phục vụ iPhone đời cũ.
assert(!/Object\.hasOwn\b/.test(avatarSource), 'dashboard không được dùng Object.hasOwn');

// ----- Đổi chủ đề khi có bảng màu lạ -----
// Một data-palette lạc (brain cũ, hay người dùng sửa tay DOM) làm toneOf trả null; lấy [0] của
// null là TypeError, cả vòng vẽ lại dừng và các avatar sau giữ nguyên màu cũ. Không được thế.
const redrawnMarkup = [];
const swatchColors = [];
const avatarNode = (shape, palette) => ({
  dataset: { shape, palette },
  set innerHTML(markup) {
    redrawnMarkup.push(markup);
  },
});
const swatchNode = (palette) => ({
  dataset: { palette },
  style: { setProperty: (_prop, color) => swatchColors.push(color) },
});
fakeQueryResults['.agent-avatar'] = [
  avatarNode('circle', 'amber'),
  avatarNode('la', 'khong-co'),
  avatarNode('square', 'jade'),
];
fakeQueryResults['.aa-colors [data-palette]'] = [swatchNode('khong-co'), swatchNode('jade')];
assert.doesNotThrow(
  () => windowListeners['naota-theme-change']({}),
  'bảng màu lạ làm vòng vẽ lại ném lỗi',
);
assert.equal(redrawnMarkup.length, 3, 'còn avatar chưa được vẽ lại');
assert.equal(swatchColors.length, 2);
assert.equal(swatchColors[0], 'transparent', 'ô màu có tên lạ phải về trong suốt');
assert.equal(swatchColors[1], '#112233');

// ----- Mỗi trợ lý chớp mắt theo nhịp riêng -----
// Hồi trước mọi avatar chung `animation: aa-blink 6s`, cả danh sách chớp cùng lúc như một đàn
// bản sao.
{
  const blinkRhythm = (slug) => {
    const markup = Avatar.html({ slug }, 40);
    const delay = /--aa-blink-delay:(-?[\d.]+)s/.exec(markup)[1];
    const duration = /--aa-blink-dur:([\d.]+)s/.exec(markup)[1];
    return delay + '|' + duration;
  };
  const slugs = ['viet-bai', 'ke-toan', 'chay-ads', 'tro-ly-zalo', 'bien-tap'];
  const rhythms = slugs.map(blinkRhythm);
  assert.equal(new Set(rhythms).size, rhythms.length, 'có hai trợ lý chớp mắt trùng nhịp');
  // Nhưng nhịp phải cố định theo slug: cùng một trợ lý ở hàng danh sách và ở đầu khung chat
  // chớp cùng lúc, vẽ lại danh sách cũng không đổi nhịp.
  assert.equal(
    blinkRhythm('viet-bai'),
    blinkRhythm('viet-bai'),
    'nhịp chớp đổi giữa hai lần vẽ cùng slug',
  );
  const delays = rhythms.map((rhythm) => Number(rhythm.split('|')[0]));
  const durations = rhythms.map((rhythm) => Number(rhythm.split('|')[1]));
  assert(
    delays.every((delay) => delay <= 0 && delay > -7),
    'độ trễ phải âm (vào giữa chu kỳ) và không quá một vòng',
  );
  assert(
    durations.every((duration) => duration >= 5 && duration <= 8.5),
    'chu kỳ chớp mắt ra ngoài khoảng tự nhiên',
  );
}

// ----- Hướng liếc của ô xem thử lớn trong cài đặt trợ lý -----
// Đã chốt: ô này liếc sang trái và hơi xuống, khác dáng liếc chéo lên phải thường dùng.
{
  const previewOptions = [];
  sandbox.window.NaotaPet.previewSvg = (_shape, _palette, options) => {
    previewOptions.push(options || {});
    return fakeSvg;
  };
  Avatar.html({ slug: 'x' }, 40);
  assert.deepEqual(previewOptions.pop(), {}, 'avatar thường bị đổi dáng liếc');
  Avatar.html({ slug: 'x' }, 100, 'idle', { liec: 'trai_duoi' });
  const gaze = previewOptions.pop();
  assert(gaze.liecX < 0, 'không liếc sang trái');
  assert(gaze.liecY > 0, 'không liếc xuống');
  assert(
    /html\(\{ avatar: value \}, 100, 'idle', \{ liec: 'trai_duoi' \}\)/.test(avatarSource),
    'ô xem thử trong picker không truyền hướng liếc',
  );
  // Tâm co của nhịp chớp phải nằm theo mắt, nếu không mắt vừa nhắm vừa trôi.
  const previewMarkup = Avatar.html({ slug: 'x' }, 100, 'idle', { liec: 'trai_duoi' });
  assert(
    /--aa-eye-x:144px/.test(previewMarkup) && /--aa-eye-y:169px/.test(previewMarkup),
    'tâm chớp mắt không theo mắt',
  );
}

// ----- Avatar dùng chung bộ chỉnh với linh vật -----
{
  // Bốc ngẫu nhiên: hình và bảng màu có sẵn, mắt trắng hoặc đen.
  const realToneOf = sandbox.window.NaotaPet.toneOf;
  // Thân màu tầm trung: mắt trắng hay đen đều nhìn rõ, nên cả hai phải xuất hiện.
  sandbox.window.NaotaPet.toneOf = () => ['#c0703a'];
  const eyeColorsSeen = new Set();
  for (let round = 0; round < 80; round++) {
    const picked = Avatar.random();
    eyeColorsSeen.add(picked.eye);
    assert(isKnownPalette(picked.palette), 'random bốc trúng màu tự chọn');
  }
  assert.deepEqual(
    [...eyeColorsSeen].sort(),
    ['den', 'trang'],
    'mắt ngẫu nhiên phải có cả trắng lẫn đen, ngoài ra không màu nào khác',
  );
  // Thân rất sáng mà mắt trắng thì mất mặt, nên luôn là mắt đen.
  sandbox.window.NaotaPet.toneOf = () => ['#fafafa'];
  for (let round = 0; round < 40; round++) {
    assert.equal(Avatar.random().eye, 'den', 'thân sáng mà ra mắt trắng');
  }
  sandbox.window.NaotaPet.toneOf = realToneOf;

  // Màu thân, màu mắt và cỡ mắt tự chọn: of() chuẩn hoá, formFields() ra đúng tên ô form.
  const customLook = Avatar.of({
    avatar: {
      shape: 'star',
      palette: 'custom',
      color: '#FA4F05',
      eye: 'custom',
      eyeColor: '#2A62B0',
      eyeSize: 1.3,
    },
  });
  const normalizedLook = {
    shape: 'star',
    palette: 'custom',
    color: '#fa4f05',
    eye: 'custom',
    eyeColor: '#2a62b0',
    eyeSize: 1.3,
  };
  assert.equal(JSON.stringify(customLook), JSON.stringify(normalizedLook));
  assert.deepEqual(Avatar.formFields(customLook), {
    avatar_shape: 'star',
    avatar_palette: 'custom',
    avatar_eye_size: '1.3',
    avatar_color: '#fa4f05',
    avatar_eye: 'custom',
    avatar_eye_color: '#2a62b0',
    avatar_image: 'none',
  });

  // Ảnh tải lên: of() chỉ nhận tên đúng kiểu kho ảnh đặt ra, html() vẽ <img> thay cho hình,
  // formFields gửi tên ảnh hoặc "none" khi không có (FastAPI coi ô rỗng là không gửi, nên gỡ
  // ảnh phải gửi chữ none).
  const uploadName = '0123456789abcdef0123.webp';
  const photoLook = Avatar.of({ avatar: { shape: 'star', palette: 'jade', image: uploadName } });
  assert.equal(photoLook.image, uploadName);
  const withImage = (image) => Avatar.of({ avatar: { shape: 'star', palette: 'jade', image } });
  assert(!('image' in withImage('../x.png')), 'tên ảnh sai dạng vẫn được giữ');
  assert(!('image' in withImage('"><img onerror=alert(1)>.png')));
  const photoMarkup = Avatar.html({ avatar: photoLook }, 32);
  assert(
    photoMarkup.includes('class="agent-avatar has-img"') &&
      photoMarkup.includes('src="/avatars/' + uploadName + '"') &&
      !photoMarkup.includes('<svg'),
    photoMarkup,
  );
  assert.equal(Avatar.formFields(photoLook).avatar_image, uploadName);

  // Mã màu rác không lọt qua: "custom" mà mã hỏng thì quay về bảng màu theo slug.
  const brokenLook = Avatar.of({
    slug: 'legacy',
    avatar: { palette: 'custom', color: '"><script>', eye: 'custom' },
  });
  assert(isKnownPalette(brokenLook.palette) && !brokenLook.color && !brokenLook.eye);

  // html() ghi lại màu mắt và mã màu vào data-*, để lúc đổi chủ đề vẽ lại đúng.
  const customMarkup = Avatar.html({ avatar: customLook }, 40);
  assert(
    /data-color="#fa4f05"/.test(customMarkup) &&
      /data-eye="custom"/.test(customMarkup) &&
      /data-eye-color="#2a62b0"/.test(customMarkup) &&
      /data-eye-size="1.3"/.test(customMarkup),
  );
  // Picker phải dùng bộ chỉnh của linh vật chứ không tự dựng bản khác.
  assert(
    /editor\.editorHtml\(value, \{\}\)/.test(avatarSource) &&
      /editor\.editorBind\(\s*host\.querySelector\('\.aa-editor'\)/.test(avatarSource),
    'cài đặt avatar không dùng bộ chỉnh chung NaotaPet.editorHtml/editorBind',
  );
}

console.log(
  'OK - saved identity, stable legacy avatar, escaped markup, theme redraw survives a stray palette, staggered blink, preview gaze',
);
