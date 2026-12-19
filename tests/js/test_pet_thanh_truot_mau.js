/* Linh vật: kích cỡ kéo bằng thanh trượt, màu gõ theo mã, và bộ chỉnh dùng chung với avatar
   trợ lý. File này chạy THẬT dashboard/pet.js trong một trang giả rồi gọi API công khai của
   nó (window.NaotaPet), không dò chữ trong mã.

       node tests/js/test_pet_thanh_truot_mau.js

   Đổi đã làm:
     - Kích cỡ và Cỡ mắt là thanh trượt, không còn vài nấc cố định.
     - Bảng màu thân và màu mắt có thêm ô nhập mã màu.
     - Màu mắt chỉ còn Trắng, Đen và Tùy chọn.
   Chỗ dễ hỏng mà không ai thấy, được giữ chặt ở đây:
     1. Cấu hình đời cũ ("rat_lon", "to", mắt "nau") phải đổi sang giá trị mới tương ứng chứ
        không về mặc định, để pet của người đang dùng không tự đổi dáng sau khi cập nhật.
     2. Đang kéo thanh trượt thì không gửi máy chủ ở mỗi nhịp kéo.
     3. Màu tự chọn đi qua cùng luật làm tối như các màu có sẵn: giữ sắc, không chói.
     4. Mã màu bậy không được lọt vào thuộc tính style hay HTML. */
const fs = require('fs');
const path = require('path');

const REPO = path.resolve(__dirname, '..', '..');
const PET_SOURCE = fs.readFileSync(path.join(REPO, 'dashboard', 'pet.js'), 'utf8');

const failed = [];
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

const noop = () => {};

// An element stub that accepts whatever pet.js does to it.
function fakeElement() {
  return {
    _html: '',
    dataset: {},
    hidden: false,
    classList: { add: noop, remove: noop, contains: () => false },
    style: {
      setProperty(name, value) {
        this[name] = value;
      },
    },
    setAttribute: noop,
    addEventListener: noop,
    appendChild: noop,
    querySelector: () => fakeElement(),
    querySelectorAll: () => [],
    getBoundingClientRect: () => ({ width: 72, height: 72, top: 0 }),
    get innerHTML() {
      return this._html;
    },
    set innerHTML(markup) {
      this._html = String(markup);
    },
  };
}

// Runs pet.js in a fresh fake page and returns its API plus a log of network calls.
// Every request fails, as if offline, so only the calls themselves are observed.
function bootPet(theme) {
  const requests = [];
  const fakeWindow = {
    matchMedia: () => ({ matches: false, addEventListener: noop }),
    addEventListener: noop,
    dispatchEvent: noop,
    innerWidth: 1280,
    innerHeight: 800,
    naotaTheme: { isLight: () => theme === 'light', on: noop },
  };
  const fakeDocument = {
    readyState: 'complete',
    addEventListener: noop,
    querySelectorAll: () => [],
    querySelector: () => fakeElement(),
    getElementById: () => null,
    createElement: () => fakeElement(),
    body: fakeElement(),
    activeElement: null,
  };
  const fakeFetch = (url, options) => {
    requests.push([url, options && options.method]);
    return Promise.reject(new Error('offline'));
  };
  const globals = {
    window: fakeWindow,
    document: fakeDocument,
    localStorage: { getItem: () => null, setItem: noop },
    fetch: fakeFetch,
    requestAnimationFrame: () => 0,
    cancelAnimationFrame: noop,
    performance: { now: () => 0 },
    CustomEvent: function () {},
    FormData: function () {
      this.append = noop;
    },
  };
  const names = Object.keys(globals);
  new Function(...names, PET_SOURCE)(...names.map((name) => globals[name]));
  return { pet: fakeWindow.NaotaPet, requests };
}

// '#rrggbb' to hue in degrees, saturation and lightness in 0..1.
function toHsl(hex) {
  const [red, green, blue] = [1, 3, 5].map((at) => parseInt(hex.slice(at, at + 2), 16) / 255);
  const high = Math.max(red, green, blue);
  const low = Math.min(red, green, blue);
  const lightness = (high + low) / 2;
  if (high === low) return { h: 0, s: 0, l: lightness };
  const spread = high - low;
  const saturation = lightness > 0.5 ? spread / (2 - high - low) : spread / (high + low);
  let hue;
  if (high === red) hue = (green - blue) / spread + (green < blue ? 6 : 0);
  else if (high === green) hue = (blue - red) / spread + 2;
  else hue = (red - green) / spread + 4;
  return { h: hue * 60, s: saturation, l: lightness };
}

// ---- 0. Ngôi sao mặc định đời cũ đổi sang linh vật NAOTA (1.60.0); ai tự chọn thì giữ ----
{
  const { pet } = bootPet('light');
  const shapeAfter = (saved) => {
    pet.hydrate(saved);
    return pet.get();
  };
  let cfg = shapeAfter({ shape: 'star', palette: 'nang' });
  check(
    'ngôi sao vàng mặc định đời cũ đổi thành ô vuông vàng NAOTA',
    cfg.shape === 'square' && cfg.palette === 'naota' && cfg.look === 2,
    cfg.shape + ' ' + cfg.palette,
  );
  cfg = shapeAfter({ shape: 'star', palette: 'cam' });
  check(
    'ngôi sao cam đời cũ cũng đổi thành ô vuông vàng NAOTA',
    cfg.shape === 'square' && cfg.palette === 'naota',
    cfg.shape + ' ' + cfg.palette,
  );
  cfg = shapeAfter({ shape: 'star', palette: 'nang', look: 2 });
  check(
    'đã ở đời 2 mà vẫn chọn ngôi sao thì để nguyên ngôi sao',
    cfg.shape === 'star' && cfg.palette === 'nang',
    cfg.shape + ' ' + cfg.palette,
  );
  cfg = shapeAfter({ shape: 'star', palette: 'ruby' });
  check(
    'ngôi sao mang màu khác do người dùng chọn thì để nguyên',
    cfg.shape === 'star' && cfg.palette === 'ruby',
    cfg.shape + ' ' + cfg.palette,
  );
}

// ---- 1. Cấu hình đời cũ đổi sang giá trị mới ----
{
  const { pet } = bootPet('dark');
  pet.hydrate({ size: 'rat_lon', eyeSize: 'to', eye: 'nau', palette: 'cam' });
  const legacy = pet.get();
  check("nấc cỡ cũ 'rat_lon' thành 124px", legacy.size === 124, legacy.size);
  check("nấc cỡ mắt cũ 'to' thành hệ số 1.25", legacy.eyeSize === 1.25, legacy.eyeSize);
  check(
    'mắt nâu đời cũ thành mắt tự chọn mang đúng mã màu cũ',
    legacy.eye === 'custom' && legacy.eyeColor === '#5a3a28',
    legacy.eye + ' ' + legacy.eyeColor,
  );
  pet.hydrate({ size: 'khong-co', eyeSize: 'la', eye: '<script>', palette: 'khong-co' });
  const junk = pet.get();
  check(
    'giá trị không nhận ra thì về mặc định',
    junk.size === 72 &&
      junk.eyeSize === 1 &&
      junk.eye === 'den' &&
      junk.palette === 'naota' &&
      junk.shape === 'square',
    JSON.stringify(junk),
  );
}

// ---- 2. Thanh trượt: giữ trong khoảng cho phép, và không gửi máy chủ khi đang kéo ----
{
  const { pet, requests } = bootPet('dark');
  const sentBefore = requests.length;
  // Tham số thứ hai true nghĩa là đang kéo (giá trị tạm).
  pet.setCfg({ size: 999 }, true);
  pet.setCfg({ eyeSize: 7 }, true);
  check(
    'đang kéo thì chưa gửi gì lên máy chủ',
    requests.length === sentBefore,
    requests.length - sentBefore + ' request',
  );
  check('cỡ thân dừng ở mức cao nhất 150px', pet.get().size === 150, pet.get().size);
  check('cỡ mắt dừng ở mức cao nhất 1.5', pet.get().eyeSize === 1.5, pet.get().eyeSize);
  pet.setCfg({ size: 3, eyeSize: 0.1 });
  check(
    'buông tay thì lưu lên máy chủ',
    requests.some(([url, method]) => url === '/settings' && method === 'POST'),
  );
  check(
    'cỡ thân dừng ở mức thấp nhất 44px, mắt ở 0.8',
    pet.get().size === 44 && pet.get().eyeSize === 0.8,
    pet.get().size + '/' + pet.get().eyeSize,
  );
  pet.setCfg({ eyeSize: 1.1500000000000001 });
  check(
    'cỡ mắt được làm tròn 2 chữ số, khớp với số máy chủ trả về',
    pet.get().eyeSize === 1.15,
    pet.get().eyeSize,
  );
}

// ---- 3. Màu do người dùng gõ ----
{
  const { pet } = bootPet('dark');
  check(
    'mã hex được chuẩn hoá, kể cả dạng #abc',
    pet.hex('#ABC') === '#aabbcc' && pet.hex('FA4F05') === '#fa4f05',
  );
  check(
    'chuỗi không phải mã hex thì bị bỏ',
    pet.hex('red') === '' && pet.hex('#12345"><script>') === '' && pet.hex('') === '',
  );
  pet.setCfg({ palette: 'custom', color: '#FA4F05' });
  check(
    'màu thân tự chọn được lưu lại',
    pet.get().palette === 'custom' && pet.get().color === '#fa4f05',
  );
  const darkTone = pet.toneOf('custom', '#fa4f05');
  const picked = toHsl('#fa4f05');
  const darkened = toHsl(darkTone[0]);
  const hueGap = Math.abs(picked.h - darkened.h) % 360;
  check('bản tối của màu tự chọn giữ nguyên sắc', Math.min(hueGap, 360 - hueGap) <= 8, darkTone[0]);
  check(
    'bản tối của màu tự chọn không chói mắt (58-80%)',
    darkened.l >= 0.57 && darkened.l <= 0.8,
    Math.round(darkened.l * 100) + '%',
  );
  pet.setCfg({ color: 'khong-phai-mau' });
  check(
    'mã bậy không đè lên mã đúng đang dùng',
    /^#[0-9a-f]{6}$/.test(pet.get().color),
    pet.get().color,
  );
  const portrait = pet.previewSvg('circle', 'custom', {
    mau: '#123456',
    mat: 'custom',
    mauMat: '#abcdef',
    coMat: 1.5,
  });
  check(
    'hình xem trước tô mắt bằng mã tự chọn',
    (portrait.match(/fill="#abcdef"/g) || []).length === 2,
  );
  check('hình xem trước phóng mắt theo hệ số', /rx="10\.8"/.test(portrait));
  const lightPet = bootPet('light').pet;
  check(
    'nền sáng dùng ĐÚNG mã người dùng gõ',
    /fill="#123456"/.test(lightPet.previewSvg('circle', 'custom', { mau: '#123456' })),
  );
  check(
    'màu mắt có sẵn chỉ còn đen và trắng (thêm ô tự chọn là ba)',
    Object.keys(pet.eyeColors()).join(',') === 'den,trang',
  );
}

// ---- 4. Bộ chỉnh dùng chung ----
{
  const { pet } = bootPet('dark');
  const mascotEditor = pet.editorHtml(
    { shape: 'star', palette: 'custom', color: '#00ff00', eye: 'trang', eyeSize: 1.3, size: 96 },
    { size: true, vanh: true },
  );
  check(
    'thanh trượt cỡ thân mang đúng khoảng và giá trị',
    /data-pet-size min="44" max="150" step="2" value="96"/.test(mascotEditor),
  );
  check(
    'thanh trượt cỡ mắt mang đúng khoảng và giá trị',
    /data-pet-eye-size min="0.8" max="1.5" step="0.05" value="1.3"/.test(mascotEditor),
  );
  check(
    'ô màu thân tự chọn hiện là đang chọn',
    /data-pet-custom="palette" aria-pressed="true"/.test(mascotEditor),
  );
  check('ô nhập mã màu hiện mã đang dùng', /data-pet-color-hex value="#00FF00"/.test(mascotEditor));
  check(
    'mắt trắng hiện là đang chọn',
    /data-pet-eye="trang" aria-pressed="true"/.test(mascotEditor),
  );
  const avatarEditor = pet.editorHtml({ shape: 'circle', palette: 'amber' }, {});
  check(
    'avatar trợ lý (không truyền opts.size) không có thanh trượt cỡ thân',
    !/data-pet-size /.test(avatarEditor) && /data-pet-eye-size /.test(avatarEditor),
  );
  check(
    'ô nhập mã màu thân gợi ý màu của bảng đang chọn',
    /data-pet-color-hex value="#F28C28"/.test(avatarEditor),
  );
  const hostile = pet.editorHtml(
    { shape: 'circle', palette: 'custom', color: '"><img src=x onerror=alert(1)>' },
    {},
  );
  check('mã màu có mã độc không vào được HTML', !/onerror/.test(hostile));
}

console.log(failed.length ? '\nFAIL: ' + failed.join(', ') : '\nTat ca OK');
process.exit(failed.length ? 1 : 0);
