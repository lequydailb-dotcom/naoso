// Store cards: the icon in each card header.
//
//     node tests/js/test_kho_icon.js
//
// Users found the old coloured letter tiles ("Su", "LP") ugly and meaningless. A card now shows
// the real logo when there is one, an agent shows the same portrait as the Team page
// (NaotaAvatar), and everything else shows the icon of its kind (skill = "puzzle",
// workflow = "workflow", tool = "toolbox") on a pale tile.
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');

const failedNames = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedNames.push(label);
}

// Just enough DOM for packs.js to load; nothing here is rendered.
const fakeElement = () => ({
  style: {},
  classList: { add() {}, remove() {} },
  querySelectorAll: () => [],
  appendChild() {},
});
const fakeDocument = {
  body: { appendChild() {} },
  createElement: fakeElement,
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
};

// Every NaotaAvatar.html call is logged as [slug, size].
const avatarCalls = [];
const fakeAlpine = { store: () => ({ go() {} }) };
const fakeWindow = {
  Alpine: fakeAlpine,
  NaotaPet: {},
  Icons: { has: (name) => name === 'megaphone' },
  ic: (name) => '<svg data-ic="' + name + '"></svg>',
  NaotaAvatar: {
    html: (agent, size) => {
      avatarCalls.push([agent.slug, size]);
      return '<span class="agent-avatar" data-slug="' + agent.slug + '"></span>';
    },
  },
};

const previousAlpine = globalThis.Alpine;
globalThis.Alpine = fakeAlpine;
const packsSource = fs.readFileSync(path.join(repoRoot, 'dashboard', 'packs.js'), 'utf8');
const runPacks = new Function('window', 'document', 'fetch', packsSource);
runPacks(fakeWindow, fakeDocument, () => Promise.resolve({}));
const packs = fakeWindow.NaotaPacks || {};

const basePack = {
  id: 'naota.x',
  kind: 'skill',
  name: { vi: 'Superpowers' },
  description: { vi: 'a' },
  tier: 'data',
  verified: true,
  nguon: 'kho',
  author: { name: 'A' },
  version: '1.0.0',
};

// Render a card for basePack with `overrides`, and keep only its header part.
function cardHeader(overrides = {}) {
  const html = packs.theKho(Object.assign({}, basePack, overrides));
  return html.slice(html.indexOf('<div class="kho-dau">'), html.indexOf('<span class="kho-nhom">'));
}

const skillHeader = cardHeader();
check(
  'skill: dùng icon mảnh ghép như trang Kỹ năng',
  skillHeader.includes('data-ic="puzzle"') && skillHeader.includes('kho-ava-ic'),
);
check('skill: không còn ô chữ cái', !/>Su</.test(skillHeader));
check('skill: ô có màu riêng suy ra từ id', /--kho-mau:#[0-9a-f]{6}/.test(skillHeader));

// Kinds without a logo fall back to their own icon; an unknown kind gets the package icon.
const iconByKind = [
  ['quy trình: icon quy trình', 'workflow', 'workflow'],
  ['công cụ: icon hộp đồ nghề', 'tool', 'toolbox'],
  ['loại lạ: icon gói', 'la-lam', 'package'],
];
for (const [label, kind, iconName] of iconByKind) {
  check(label, cardHeader({ kind }).includes('data-ic="' + iconName + '"'));
}

const agentHeader = cardHeader({ id: 'naota.tro-ly', kind: 'agent' });
check(
  'agent: chân dung trợ lý giống trang Cộng sự',
  agentHeader.includes('class="agent-avatar"') && agentHeader.includes('kho-ava-agent'),
);
check(
  'agent: chân dung lấy theo id gói, cỡ 40px',
  avatarCalls.some(([slug, size]) => slug === 'naota.tro-ly' && size === 40),
);

check(
  'logo thật vẫn hiện bằng ảnh',
  cardHeader({ kind: 'connector', icon: 'https://kho/a.png' }).includes(
    '<img src="https://kho/a.png"',
  ),
);
check(
  'tên icon Lucide có sẵn thì được dùng',
  cardHeader({ icon: 'megaphone' }).includes('data-ic="megaphone"'),
);
check(
  'tên icon không có thì bỏ qua, về icon của loại',
  cardHeader({ icon: 'khong-co' }).includes('data-ic="puzzle"'),
);

// Without the portrait library the agent card must still show something sensible.
delete fakeWindow.NaotaAvatar;
check(
  'agent khi chưa có thư viện chân dung: về icon trợ lý',
  cardHeader({ kind: 'agent' }).includes('data-ic="bot"'),
);

globalThis.Alpine = previousAlpine;
if (failedNames.length) {
  console.log(`FAIL - test_kho_icon: ${failedNames.length} lỗi: ${failedNames.join('; ')}`);
  process.exit(1);
}
console.log('OK - test_kho_icon: mọi mục đều qua');
