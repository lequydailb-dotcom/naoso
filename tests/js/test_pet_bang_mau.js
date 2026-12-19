/* Pet palettes: the dark-theme shade of every colour must keep the hue of its light shade.

       node tests/js/test_pet_bang_mau.js

   Background: a user said the palette felt flat and that there was no orange pet, even though
   they liked orange. Orange did exist: `amber` is #F28C28 in the light theme, a true 30 degree
   orange. Its dark shade had been picked by hand as #E8C97A, which sits at 43 degrees, i.e.
   yellow. All twelve dark shades were hand picked the same way, so the hue drifted, saturation
   was shaved off and lightness piled up between 63 and 83 percent. On a dark screen every pet
   became the same washed-out pastel, and choosing "amber" gave a yellow pet.

   What is pinned here is the RELATIONSHIP between the two shades, so a new hand-picked colour
   cannot drift again. Individual hex codes are left free, since taste may change. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readRepoFile = (rel) => fs.readFileSync(path.join(repoRoot, rel), 'utf8');

const petSource = readRepoFile('dashboard/pet.js');
const consoleSource = readRepoFile('dashboard/console.js');
const dictionaries = [
  ['vi', JSON.parse(readRepoFile('dashboard/i18n/vi.json'))],
  ['en', JSON.parse(readRepoFile('dashboard/i18n/en.json'))],
];

const failed = [];
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

// Hex "#rrggbb" to hue (degrees), saturation and lightness (0..1).
function toHsl(hex) {
  const [red, green, blue] = [1, 3, 5].map((at) => parseInt(hex.slice(at, at + 2), 16) / 255);
  const high = Math.max(red, green, blue);
  const low = Math.min(red, green, blue);
  const lightness = (high + low) / 2;
  if (high === low) return { h: 0, l: lightness, s: 0, grey: true };
  const span = high - low;
  const saturation = lightness > 0.5 ? span / (2 - high - low) : span / (high + low);
  let sector;
  if (high === red) sector = (green - blue) / span + (green < blue ? 6 : 0);
  else if (high === green) sector = (blue - red) / span + 2;
  else sector = (red - green) / span + 4;
  return { h: sector * 60, l: lightness, s: saturation, grey: false };
}

// Distance between two hues around the colour wheel, 0..180 degrees.
function hueGap(first, second) {
  const raw = Math.abs(first - second) % 360;
  return raw > 180 ? 360 - raw : raw;
}

const percent = (fraction) => Math.round(fraction * 100) + '%';
const lightMain = (palette) => toHsl(palette.sun[0]);
const darkMain = (palette) => toHsl(palette.moon[0]);

// ---- The palette table, parsed straight out of pet.js ----
const paletteBlock = petSource.slice(
  petSource.indexOf('var PALETTES = {'),
  petSource.indexOf('// END OF CATALOGUE'),
);
const paletteLine =
  /(\w+): tones\(\s*'pet\.color\.(\w+)',\s*'(#\w{6}) (#\w{6}) (#\w{6})',\s*'(#\w{6}) (#\w{6}) (#\w{6})',?\s*\)/g;
const palettes = Array.from(paletteBlock.matchAll(paletteLine), (found) => ({
  name: found[1],
  key: found[2],
  sun: found.slice(3, 6),
  moon: found.slice(6, 9),
}));

check('đọc được bảng màu từ pet.js', palettes.length >= 20, `thấy ${palettes.length}`);
check(
  'khoá `key` luôn khớp tên bảng màu',
  palettes.every((palette) => palette.name === palette.key),
);

// ---- 1. Dark shade keeps the light hue ----
// The core rule. Past 8 degrees people call it a different colour (the original bug was 30 vs
// 43). Greys have no hue and are exempt.
const hueDrifted = palettes.filter((palette) => {
  const light = lightMain(palette);
  const dark = darkMain(palette);
  if (light.grey || dark.grey || light.s <= 0.12) return false;
  return hueGap(light.h, dark.h) > 8;
});
check(
  'không màu nào trôi sắc giữa hai giao diện',
  hueDrifted.length === 0,
  hueDrifted
    .map(
      (palette) =>
        `${palette.name} ${Math.round(lightMain(palette).h)}do->${Math.round(darkMain(palette).h)}do`,
    )
    .join(', '),
);

// ---- 2. Dark shade is neither glaring nor washed out ----
const glaring = palettes.filter((palette) => darkMain(palette).l > 0.8);
check(
  'tông tối không màu nào chói lên giữa nền tối (độ sáng <= 80%)',
  glaring.length === 0,
  glaring.map((palette) => `${palette.name} ${percent(darkMain(palette).l)}`).join(', '),
);

// Saturation has to follow the light shade. Shaving it off is exactly what made every colour
// look alike.
const desaturated = palettes.filter((palette) => {
  const light = lightMain(palette);
  return light.s > 0.3 && darkMain(palette).s < light.s * 0.7;
});
check(
  'tông tối không bị gọt bão hoà thành pastel',
  desaturated.length === 0,
  desaturated
    .map(
      (palette) =>
        `${palette.name} ${percent(lightMain(palette).s)}->${percent(darkMain(palette).s)}`,
    )
    .join(', '),
);

// ---- 3. A real orange exists in both themes ----
// Orange here means a hue of 15 to 40 degrees with enough saturation to read as orange.
function isOrange(hex) {
  const colour = toHsl(hex);
  return colour.h >= 15 && colour.h <= 40 && colour.s >= 0.6;
}
const findPalette = (name) => palettes.find((palette) => palette.name === name);

check(
  "có bảng màu tên 'cam'",
  palettes.some((palette) => palette.name === 'cam'),
);
const orange = findPalette('cam') || { sun: ['#000000'], moon: ['#000000'] };
check("màu 'cam' ra cam ở giao diện SÁNG", isOrange(orange.sun[0]), orange.sun[0]);
check("màu 'cam' ra cam ở giao diện TỐI", isOrange(orange.moon[0]), orange.moon[0]);
const amberDark = (findPalette('amber') || { moon: ['#000'] }).moon[0];
check(
  "và 'amber' cũng ra cam ở giao diện tối (lỗi gốc)",
  isOrange(amberDark),
  (findPalette('amber') || { moon: ['?'] }).moon[0],
);

// ---- 4. The palette spreads around the wheel ----
// "Flat" made measurable: how many of the six 60 degree arcs hold a saturated colour.
const coveredArcs = new Set();
for (const palette of palettes) {
  const light = lightMain(palette);
  if (light.s > 0.35) coveredArcs.add(Math.floor(light.h / 60));
}
check(
  'màu no sắc phủ ít nhất 5 trong 6 cung của vòng màu',
  coveredArcs.size >= 5,
  `phủ ${coveredArcs.size}/6`,
);

// ---- 5. Eye colours ----
const eyeTail = petSource.slice(petSource.indexOf('const EYE_COLORS = {'));
const eyeBlock = eyeTail.slice(0, eyeTail.indexOf('};'));
const eyeColours = Array.from(
  eyeBlock.matchAll(/(\w+):\s*\{ key: '(pet\.eye\.\w+)',\s*mau: '(#\w{6})' \}/g),
  (found) => ({ name: found[1], hex: found[3], key: found[2] }),
);
const eyeNames = eyeColours.map((eye) => eye.name).join(',');

check(
  'mỗi màu mắt mang đúng khoá i18n của tên nó',
  eyeColours.every((eye) => eye.key === 'pet.eye.' + eye.name),
);
// Only two ready-made eye colours remain (black, white); anything else goes through the hex box.
check('màu mắt có sẵn là đúng đen và trắng', eyeNames === 'den,trang', eyeNames);
check(
  'có ô màu mắt tự chọn',
  /customSwatch\(\s*'eye'/.test(petSource) &&
    /hexField\('eye'/.test(petSource) &&
    /\$\{colorAttr\(kind\)\}-hex/.test(petSource),
);
// A pupil must stay visible on the palest body, so light eye colours fail (white is deliberate).
const paleEyes = eyeColours.filter(
  (eye) => toHsl(eye.hex).l > 0.62 && eye.hex.toLowerCase() !== '#ffffff',
);
check(
  'màu mắt đều đủ đậm để thấy trên thân sáng (trừ trắng, cố ý)',
  paleEyes.length === 0,
  paleEyes.map((eye) => [eye.name, eye.hex, eye.key].join(' ')).join(', '),
);

// ---- 6. Labels ----
// A label built as "pet.eye." + name hides the key from the i18n scanner (test_i18n.mjs), so the
// UI has to look it up through the colour's own key, as the body palette rows already do.
check(
  'nhãn màu mắt tra qua khoá của màu, không viết cứng và không ghép chuỗi',
  /tr\(\(EYE_COLORS\[look\.eye\] \|\| EYE_COLORS\.den\)\.key\)/.test(petSource) &&
    /tr\(EYE_COLORS\[name\]\.key\)/.test(petSource) &&
    !/t\("pet\.eye\." \+/.test(consoleSource) &&
    !/tr?\(['"]pet\.eye\.['"] \+/.test(petSource),
);
const neededKeys = [
  ...palettes.map((palette) => 'pet.color.' + palette.name),
  ...eyeColours.map((eye) => 'pet.eye.' + eye.name),
];
const missingLabels = [];
for (const key of neededKeys) {
  for (const [lang, dictionary] of dictionaries) {
    if (!dictionary[key]) missingLabels.push(`${lang}:${key}`);
  }
}
check(
  'mọi màu thân và màu mắt đều có nhãn ở CẢ hai ngôn ngữ',
  missingLabels.length === 0,
  missingLabels.join(', '),
);

console.log(failed.length ? '\nFAIL: ' + failed.join(', ') : '\nTat ca OK');
process.exit(failed.length ? 1 : 0);
