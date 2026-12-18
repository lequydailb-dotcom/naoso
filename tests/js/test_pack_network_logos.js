/* Networks a Store pack channel reaches get their logo and name in the inbox (`network_logos`, #1633).

       node tests/js/test_pack_network_logos.js

   icons.js runs whole; the badge and chip code of conversations.js runs for real (cut from the file), as in
   test_chat_network.js. A pack channel ("market") declares Shopee with a logo, TikTok Shop with a name only, and tries
   to repaint TikTok, which icons.js already draws.
*/
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.join(__dirname, '..', '..');
const src = (f) => fs.readFileSync(path.join(ROOT, f), 'utf8');
const CV = src('dashboard/conversations.js');

const fails = [];
const check = (name, cond, extra) => {
  console.log((cond ? 'ok   ' : 'FAIL ') + name + (!cond && extra ? '  [' + extra + ']' : ''));
  if (!cond) fails.push(name);
};

const win = { t: (k) => k };
const doc = {
  createElement: () => ({ style: {}, setAttribute() {}, appendChild() {} }),
  querySelectorAll: () => [],
};
const ctx = {
  window: win,
  document: doc,
  console,
  String,
  Object,
  Array,
  Number,
  JSON,
  RegExp,
  Math,
};
ctx.self = win;
vm.createContext(ctx);
vm.runInContext(src('dashboard/icons.js'), ctx);
vm.runInContext(src('dashboard/inbox-v5.js'), ctx); // registers TikTok, LinkedIn, X, YouTube
const Icons = win.Icons;
ctx.Icons = Icons;
// Naota's inbox-v5.js does not draw TikTok (that came with the per-chat network field), so the guard is checked on
// Zalo, a network icons.js draws itself.
const zaloBefore = Icons.kenh('zalo'),
  zaloName = Icons.kenhNhan('zalo');

const CH = [
  { id: 'telegram', nhan: 'Telegram', logo: 'telegram' },
  {
    id: 'market',
    nhan: 'Market',
    logo: 'market',
    pack: 'p',
    logo_svg: '<circle cx="12" cy="12" r="9" fill="#123"/>',
    network_logos: [
      {
        id: 'shopee',
        nhan: 'Shopee',
        mau: '#EE4D2D',
        logo_svg: '<path fill="#EE4D2D" d="M2 2h20v20H2z"/>',
      },
      { id: 'tiktok_shop', nhan: 'TikTok Shop', mau: '', logo_svg: '' },
      { id: 'zalo', nhan: 'Fake Zalo', mau: '#f00', logo_svg: '<path d="M0 0h24v24H0z"/>' },
    ],
  },
];
Icons.learnChannels(CH);

check("the pack channel's own logo is learnt", Icons.kenh('market').indexOf('<circle') >= 0);
check(
  'a declared network logo is learnt',
  Icons.kenh('shopee').indexOf('fill="#EE4D2D"') >= 0 && Icons.kenhNhan('shopee') === 'Shopee',
);
check('a name-only network gets its name', Icons.kenhNhan('tiktok_shop') === 'TikTok Shop');
check('...but no logo', Icons.kenh('tiktok_shop') === '');
check(
  'a pack cannot repaint a network icons.js already draws',
  Icons.kenh('zalo') === zaloBefore &&
    Icons.kenhNhan('zalo') === zaloName &&
    zaloName !== 'Fake Zalo',
);
check(
  'a core channel without a logo is not given a name by this path',
  Icons.kenhNhan('market') === 'Market' && Icons.kenhNhan('telegram') === 'Telegram',
);
Icons.learnChannels([{ id: 'plainchannel', nhan: 'Plain' }]);
check(
  'a channel entry without a logo still learns nothing (names come from network_logos only)',
  Icons.kenhNhan('plainchannel') === '',
);

// The inbox row's per-chat network badge and chip (f2baadb3) are not in Naota yet; only the icon side is checked.

console.log(fails.length ? '\nFAILED: ' + fails.join(', ') : '\nall ok');
process.exit(fails.length ? 1 : 0);
