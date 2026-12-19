// Webhooks get their own page under Work (the Scheduled page itself became the Tasks page and its
// code left console.js); "Read all" in the notification panel reads both tabs and dims when done.
const fs = require('fs');
const path = require('path');
const R = path.join(__dirname, '../..');
const read = (f) => fs.readFileSync(path.join(R, f), 'utf8');
const cons = read('dashboard/console.js');
const uia = read('dashboard/ui-actions.js');
const tgt = read('server/ui_targets.py');
const viec = read('dashboard/chat-viec.js');
const noti = read('dashboard/notifications.js');
const css = read('dashboard/style.css');
const vi = JSON.parse(read('dashboard/i18n/vi.json'));
const en = JSON.parse(read('dashboard/i18n/en.json'));

let fails = 0;
function check(name, ok) {
  console.log((ok ? 'ok   ' : 'FAIL ') + name);
  if (!ok) fails++;
}

check(
  'webhooks in the Advanced group',
  /ids: \[['"]terminal['"],\s*['"]plugins['"],\s*['"]webhooks['"],\s*['"]logins['"],\s*['"]share['"]\]/.test(
    cons,
  ),
);
check(
  'webhooks page has an icon, meta and a renderer',
  /webhooks: ['"]webhook['"]/.test(cons) &&
    /if \(key === ['"]webhooks['"]\) return renderWebhooks\(node\);/.test(cons) &&
    /['"]tasks['"],\s*['"]webhooks['"],\s*['"]chatbots['"]/.test(cons),
);
check(
  'page lists agree (console, ui-actions, ui_targets)',
  /['"]tasks['"],\s*['"]webhooks['"],\s*['"]learn['"]/.test(cons) &&
    /['"]tasks['"],\s*['"]webhooks['"],\s*['"]learn['"]/.test(uia) &&
    /"tasks", "webhooks", "learn"/.test(tgt),
);
check(
  'webhook cards in chat open the Webhooks page',
  /if \(kind === 'webhook'\) return 'webhooks';/.test(viec),
);
check(
  'the Scheduled page no longer mounts webhooks',
  !/NaotaWebhooks\.mount\(\w+\.querySelector\(['"]#whSection['"]\),\s*\{ brains: \(\) => allBrains/.test(
    cons,
  ),
);
const keys = ['page.webhooks.label', 'page.webhooks.sub'];
check(
  'strings in both languages',
  keys.every((k) => vi[k] && en[k]),
);
check(
  'no long dashes in the new strings',
  keys.every((k) => !/[–—]/.test(vi[k] + en[k])),
);

// one list with a filter; "Read all" reads what the filter shows, and dims when that is empty.
const ma = noti.slice(
  noti.indexOf('function readAllShown()'),
  noti.indexOf('function markInboxRead('),
);
check(
  'Read all reads what the filter shows',
  /if \(filter === 'all'\)/.test(ma) &&
    /sendInboxRead\(\{ all: true \}\)/.test(ma) &&
    /sendInboxRead\(\{ ids: ids \}\)/.test(ma) &&
    /sendNewsRead\(\{ all: true \}\)/.test(ma) &&
    !/return;/.test(ma),
);
const panel = read('dashboard/bell-panel.js');
check(
  'Read all is disabled when the filter has nothing unread',
  /readAll\.disabled = unreadHere === 0;/.test(panel),
);
check(
  'Read all is a 14px button, dimmed when disabled',
  /#notificationReadAll \{[^}]*font-size: 14px/.test(css) &&
    /#notificationReadAll:disabled \{[^}]*opacity: \.55/.test(css),
);

if (fails) {
  console.log(`\n${fails} FAILED`);
  process.exit(1);
}
console.log('\nPASS');
