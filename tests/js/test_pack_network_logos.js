/* A Store pack channel can name the networks it reaches, and the inbox then shows each
   network's logo and name (`network_logos`, #1633).

       node tests/js/test_pack_network_logos.js

   icons.js and inbox-v5.js run whole inside a small VM sandbox, the same approach as
   test_chat_network.js. The fake pack channel "market" declares Shopee with a logo,
   TikTok Shop with only a name, and also tries to overwrite a network that icons.js
   already draws on its own.
*/
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.join(__dirname, '..', '..');
const readRepoFile = (relPath) => fs.readFileSync(path.join(repoRoot, relPath), 'utf8');

const failedChecks = [];
function check(label, passed, detail) {
  const suffix = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failedChecks.push(label);
}

// Just enough of a browser for the icon registry to load.
const fakeWindow = { t: (key) => key };
const fakeDocument = {
  querySelectorAll: () => [],
  createElement: () => ({ style: {}, setAttribute() {}, appendChild() {} }),
};
const sandbox = { window: fakeWindow, self: fakeWindow, document: fakeDocument, console };
for (const builtin of [String, Object, Array, Number, JSON, RegExp, Math]) {
  sandbox[builtin.name] = builtin;
}
vm.createContext(sandbox);
vm.runInContext(readRepoFile('dashboard/icons.js'), sandbox);
// inbox-v5.js adds TikTok, LinkedIn, X and YouTube to the registry.
vm.runInContext(readRepoFile('dashboard/inbox-v5.js'), sandbox);
const icons = fakeWindow.Icons;
sandbox.Icons = icons;

// In Naota, inbox-v5.js does not draw TikTok (that arrived with the per-chat network
// field), so the "no repaint" guard is exercised on Zalo, which icons.js draws itself.
const zaloLogoBefore = icons.kenh('zalo');
const zaloNameBefore = icons.kenhNhan('zalo');

const shopeeEntry = {
  id: 'shopee',
  nhan: 'Shopee',
  mau: '#EE4D2D',
  logo_svg: '<path fill="#EE4D2D" d="M2 2h20v20H2z"/>',
};
const nameOnlyEntry = { id: 'tiktok_shop', nhan: 'TikTok Shop', mau: '', logo_svg: '' };
const repaintAttempt = {
  id: 'zalo',
  nhan: 'Fake Zalo',
  mau: '#f00',
  logo_svg: '<path d="M0 0h24v24H0z"/>',
};
const packChannel = {
  id: 'market',
  nhan: 'Market',
  logo: 'market',
  pack: 'p',
  logo_svg: '<circle cx="12" cy="12" r="9" fill="#123"/>',
  network_logos: [shopeeEntry, nameOnlyEntry, repaintAttempt],
};
const coreChannel = { id: 'telegram', nhan: 'Telegram', logo: 'telegram' };
icons.learnChannels([coreChannel, packChannel]);

check('pack channel teaches its own logo', icons.kenh('market').indexOf('<circle') >= 0);
check(
  'declared network logo is learnt with its name',
  icons.kenh('shopee').indexOf('fill="#EE4D2D"') >= 0 && icons.kenhNhan('shopee') === 'Shopee',
);
check('name-only network still gets its name', icons.kenhNhan('tiktok_shop') === 'TikTok Shop');
check('...and stays without a logo', icons.kenh('tiktok_shop') === '');
check(
  'pack cannot overwrite a network icons.js already draws',
  icons.kenh('zalo') === zaloLogoBefore &&
    icons.kenhNhan('zalo') === zaloNameBefore &&
    zaloNameBefore !== 'Fake Zalo',
);
check(
  'channel names themselves are not rewritten by this path',
  icons.kenhNhan('market') === 'Market' && icons.kenhNhan('telegram') === 'Telegram',
);

icons.learnChannels([{ id: 'plainchannel', nhan: 'Plain' }]);
check(
  'channel without a logo learns nothing (names only come from network_logos)',
  icons.kenhNhan('plainchannel') === '',
);

// The per-chat network badge and chip on inbox rows (f2baadb3) have not reached Naota,
// so only the icon registry is covered here.

console.log(failedChecks.length ? '\nFAILED: ' + failedChecks.join(', ') : '\nall ok');
process.exit(failedChecks.length ? 1 : 0);
