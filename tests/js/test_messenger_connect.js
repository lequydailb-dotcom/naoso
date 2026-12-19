// Meta (Facebook Messenger, Instagram, Threads) connection card: the HTML-building helpers in
// dashboard/messenger-connect.js, plus the few lines of console.js and conversations.js that
// hook the card into the Connections page.
//   node tests/js/test_messenger_connect.js
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const ROOT = path.join(__dirname, '..', '..');
const M = require(path.join(ROOT, 'dashboard', 'messenger-connect.js'));
const dashboardText = (name) => fs.readFileSync(path.join(ROOT, 'dashboard', name), 'utf8');
const CONSOLE_JS = dashboardText('console.js');
const CONVERSATIONS_JS = dashboardText('conversations.js');
const MESSENGER_JS = dashboardText('messenger-connect.js');

let failCount = 0;
function check(label, body) {
  try {
    body();
    console.log('ok   ' + label);
  } catch (err) {
    failCount += 1;
    console.log('FAIL ' + label + '  [' + err.message + ']');
  }
}

const countOf = (html, pattern) => (html.match(pattern) || []).length;
const hiddenFlags = (cards) => cards.map((card) => card.hidden);

// A health report with one green, one red and one unknown (yellow) row.
const sampleReport = {
  ok: false,
  items: [
    { id: 'token', ok: true, label: 'Token is valid', detail: '', fix: '' },
    {
      id: 'webhook_fields',
      ok: false,
      label: 'Webhook receives messages',
      detail: 'messages',
      fix: 'Click Repair.',
    },
    { id: 'expiry', ok: null, label: 'Does not expire', detail: '2027-01-01', fix: 'Reconnect.' },
  ],
};

/* A Page account as the server lists it; `extra` overrides or adds fields. */
const pageAccount = (extra) => ({
  id: 'acc_1',
  page_id: '123',
  page_name: 'Em Mi',
  bots: [],
  ...extra,
});

// Health checklist and its one-line summary.
check('one row per item, with state classes', () => {
  const html = M.checklistHtml(sampleReport);
  assert.strictEqual(countOf(html, /class="msc-row /g), 3);
  const states = ['msc-row ok', 'msc-row bad', 'msc-row warn'];
  assert.ok(states.every((state) => html.includes(state)));
});
check('fix shown only for rows that are not green', () => {
  const html = M.checklistHtml({
    items: [
      { ok: true, label: 'a', fix: 'SHOULD-NOT-SHOW' },
      { ok: false, label: 'b', fix: 'do this' },
    ],
  });
  assert.ok(!html.includes('SHOULD-NOT-SHOW') && html.includes('do this'));
});
check('summary counts red rows only', () => {
  assert.ok(M.summaryHtml(sampleReport).includes('msc-sum bad'));
  const greenAndUnknown = { items: [{ ok: true }, { ok: null }] };
  assert.ok(M.summaryHtml(greenAndUnknown).includes('msc-sum ok'));
});
check('labels are escaped', () => {
  const html = M.checklistHtml({
    items: [{ ok: false, label: '<img src=x>', detail: '"x"', fix: '<b>' }],
  });
  assert.ok(!html.includes('<img') && !html.includes('<b>'));
});

// One Page account card and the connect form.
check('account card lists bots and has the three actions', () => {
  const html = M.accountHtml(
    pageAccount({ app_id: '9', bots: [{ id: 'b', name: 'Bot Mi', enabled: false }] }),
  );
  assert.ok(
    html.includes('data-id="acc_1"') && html.includes('Bot Mi') && html.includes('Page ID 123'),
  );
  for (const action of ['check', 'repair', 'renew']) {
    assert.ok(html.includes('data-act="' + action + '"'), action);
  }
});
check('form disables connect without HTTPS and masks its secret fields', () => {
  const plainHttp = M.formHtml({ https: false });
  assert.ok(/data-f="go" disabled/.test(plainHttp) && plainHttp.includes('msc-warn'));
  const secure = M.formHtml({ https: true });
  assert.ok(!/data-f="go" disabled/.test(secure) && !secure.includes('msc-warn'));
  const masked = (field) =>
    new RegExp('data-f="' + field + '" type="text" data-secret ').test(secure);
  assert.ok(masked('app_secret') && masked('token'));
});

// The card lives inside the Connections page's existing layout.
check('a card in the Available grid, filed under messaging, opening the form', () => {
  const html = M.catCard('Nhắn tin');
  assert.ok(
    /class="cat-card msc-cat" data-cat="Nhắn tin"/.test(html) && /data-msc-open="1"/.test(html),
  );
  assert.ok(
    CONSOLE_JS.includes(
      "(catalog.find((connector) => connector.id === 'zalo') || {}).category || ''",
    ),
  );
});
check('connected Pages are one card in the Connected list, nothing when none', () => {
  assert.strictEqual(M.groupHtml([]), '');
  const html = M.groupHtml([
    { id: 'a1', page_id: '1', page_name: 'Shop', bots: [] },
    { id: 'a2', page_id: '2', page_name: 'Kho', bots: [] },
  ]);
  assert.ok(html.includes('prov-card conn-card msc-group') && /data-msc-open="1"/.test(html));
  // The group card only shows a count; the Pages themselves open in a popup, like bot cards do.
  assert.ok(
    html.includes('data-msc-pages') &&
      html.includes('msc.pages_n') &&
      !html.includes('data-id="a1"'),
    'pages are not inlined',
  );
  assert.ok(
    M.accountHtml({ id: 'a1', page_id: '1', bots: [] }).includes('data-id="a1"') &&
      typeof M.openPages === 'function',
  );
  const listAt = CONSOLE_JS.indexOf('id="connList"');
  const slotAt = CONSOLE_JS.indexOf('id="mcpMessenger"');
  const emptyAt = CONSOLE_JS.indexOf('id="connNone"');
  assert.ok(
    listAt > 0 && slotAt > listAt && emptyAt > slotAt,
    'slot sits right under the connected list, inside its section',
  );
});
check('no section of its own, form in the shared dialog', () => {
  assert.ok(!CONSOLE_JS.includes('Facebook Messenger setup card'));
  assert.ok(
    CONSOLE_JS.includes(
      'window.NaotaConnModal = { open: connModal, head: mHead, close: closeConnModal }',
    ),
  );
  assert.ok(
    MESSENGER_JS.includes("modal.open(\n\t\t\tmodal.head(escapeHtml(say('msc.dialog_head')))") &&
      !MESSENGER_JS.includes('class="cview-section msc"'),
  );
  assert.ok(!/class="lv-card lv-card-new msc-form"/.test(M.formHtml({ https: true })));
});

// Facebook login flow and how Page comments are handled.
check('form leads with the login: App ID, App secret, addresses to copy, comment mode', () => {
  const callback = 'https://j.example/messenger/oauth/callback';
  const privacy = 'https://j.example/messenger/privacy';
  const html = M.formHtml({ https: true, oauth_redirect: callback, privacy_url: privacy });
  assert.ok(/data-f="login"/.test(html) && !/data-f="login" disabled/.test(html));
  assert.ok(
    html.includes('data-copy="' + callback + '"') && html.includes('data-copy="' + privacy + '"'),
  );
  assert.ok(/data-f="app_id"/.test(html) && /data-f-cmt="1"/.test(html));
  assert.ok(
    html.indexOf('data-f="login"') < html.indexOf('data-f="page_id"'),
    'the paste flow comes after the login',
  );
  assert.ok(/class="msc-manual" hidden/.test(html), 'the paste flow is folded');
  assert.ok(/data-f="login" disabled/.test(M.formHtml({ https: false })), 'no login without HTTPS');
});
check('comment mode select defaults to inbox and marks the current mode', () => {
  assert.ok(/value="inbox" selected/.test(M.commentSelect('inbox', 'data-x')));
  assert.ok(/value="reply" selected/.test(M.commentSelect('reply', 'data-x')));
  const minimal = { id: 'a', page_id: '1', bots: [] };
  assert.ok(/value="reply" selected/.test(M.accountHtml({ ...minimal, comments: 'reply' })));
  assert.ok(/data-act-mode="1"/.test(M.accountHtml(minimal)));
});
check('Page picker: one ticked row per Page, names escaped, a connect button', () => {
  const html = M.pickHtml([
    { id: '1', name: 'Shop <b>', picture: 'https://x/p.jpg' },
    { id: '2', name: 'Kho' },
  ]);
  assert.strictEqual(countOf(html, /data-page="/g), 2);
  assert.strictEqual(countOf(html, / checked>/g), 2);
  assert.ok(
    html.includes('Shop &lt;b&gt;') &&
      !html.includes('Shop <b>') &&
      html.includes('data-f="finish"') &&
      html.includes('src="https://x/p.jpg"'),
  );
  assert.strictEqual(M.pickHtml([]), '');
});
check('Page picker: a Page already connected comes back unticked and tagged', () => {
  const alreadyThere = { id: '1', name: 'Cũ', connected: true };
  const html = M.pickHtml([alreadyThere, { id: '2', name: 'Mới' }]);
  assert.ok(/data-page="1">/.test(html) && /data-page="2" checked>/.test(html), html);
  assert.ok(html.includes('msc.pick_connected') && !html.includes('msc.pick_all_old'));
  assert.ok(
    M.pickHtml([alreadyThere]).includes('msc.pick_all_old'),
    'every Page already connected: say how to pick more',
  );
});
check('form: one chip per saved app, App secret never in the page', () => {
  const savedApps = [
    { app_id: '111', pages: ['Shop A', 'Shop <B>'] },
    { app_id: '222', pages: [] },
  ];
  const html = M.formHtml({ https: true, apps: savedApps });
  assert.strictEqual(countOf(html, /data-f-app="/g), 2);
  assert.ok(
    html.includes('data-f-app="111"') &&
      html.includes('Shop &lt;B&gt;') &&
      !html.includes('Shop <B>'),
  );
  assert.ok(!M.formHtml({ https: true }).includes('data-f-app'), 'no saved app, no chips');
});
check('results: checklist for a connected Page, the error for a failed one', () => {
  const html = M.resultsHtml([
    { ok: true, page_name: 'Shop', check: sampleReport },
    { ok: false, page_id: '2', error: 'lỗi <210>' },
  ]);
  assert.ok(
    html.includes('msc-checks') && html.includes('lỗi &lt;210&gt;') && !html.includes('<210>'),
  );
});

// Guides linked from the form; the Zalo group note appears for Zalo only.
const GUIDE_FILES = [
  'docs/31-messenger.md',
  'docs/31-messenger-tung-buoc.md',
  'docs/en/31-messenger.md',
  'docs/en/31-messenger-step-by-step.md',
];
check('form links the full guide and, in the paste section, the step-by-step guide', () => {
  const html = M.formHtml({ https: true });
  assert.ok(
    html.includes('docs/en/31-messenger.md') &&
      html.includes('docs/en/31-messenger-step-by-step.md'),
  );
  assert.ok(
    html.indexOf('31-messenger-step-by-step.md') > html.indexOf('class="msc-manual"'),
    'step guide sits in the paste section',
  );
  for (const guide of GUIDE_FILES) {
    assert.ok(fs.existsSync(path.join(ROOT, guide)), guide);
  }
});
check('the add-channel form shows the Zalo group note only for Zalo Bot', () => {
  assert.ok(CONVERSATIONS_JS.includes("resp.vao_duoc_nhom === false && picked === 'zalo'"));
  assert.ok(
    CONVERSATIONS_JS.includes('guideLink(channel)') &&
      CONVERSATIONS_JS.includes("window.t('ht.huong_dan')"),
  );
});

// A single place to connect: the card carries the webhook and verify token, and the Chatbot
// form sends people to that card.
check('card shows the webhook address and verify token to copy', () => {
  const webhook = 'https://j.example/messenger/webhook';
  const html = M.formHtml({ https: true, webhook_url: webhook, verify_token: 'vt-123' });
  assert.ok(html.includes('data-copy="' + webhook + '"') && html.includes('data-copy="vt-123"'));
});
check('the add-channel form points a channel with a Connections card to it', () => {
  assert.ok(
    CONVERSATIONS_JS.includes('hintEl.hidden = !channel.the_ket_noi') &&
      CONVERSATIONS_JS.includes("window.t('ht.the_ket_noi'"),
  );
  assert.ok(
    /channel\.id === 'threads'\) window\.NaotaMessenger\.openThreadsForm\(\);\s*else window\.NaotaMessenger\.openForm\(null\)/.test(
      CONVERSATIONS_JS,
    ),
  );
});

// For such a channel the form keeps only the pointer to its card: no token, webhook or Save.
check('a channel with a Connections card hides the token part and Save', () => {
  const formHas = (snippet) => CONVERSATIONS_JS.includes(snippet);
  assert.ok(formHas('\'<div id="htTokenPart">\' +'));
  assert.ok(formHas("dialog.querySelector('#htTokenPart').hidden = !!channel.the_ket_noi;"));
  assert.ok(formHas("dialog.querySelector('.ht-save').hidden = !!channel.the_ket_noi;"));
  assert.ok(formHas("window.t('ht.mo_the', { kenh: channel.nhan })"));
  assert.ok(
    dashboardText('console.css').includes(
      '#htTokenPart[hidden], .ht-form-acts .ht-save[hidden] { display: none; }',
    ),
  );
});

// The card is titled "Meta", lists the apps it covers, and lets each Page be disconnected.
// WhatsApp stays a separate channel because it has its own number, token and webhook.
check('each Page has Disconnect, in the danger style', () => {
  assert.ok(
    M.accountHtml(pageAccount()).includes(
      'class="s-btn-ghost msc-ib msc-del" type="button" data-act="remove"',
    ),
  );
});
const PAGE_ACTIONS = [
  ['check', 'msc.check'],
  ['repair', 'msc.repair'],
  ['renew', 'msc.renew'],
  ['remove', 'msc.remove'],
];
const THREADS_ACTIONS = ['th_check', 'th_renew', 'remove'];
check('card actions are icon buttons that keep their name for hover and screen readers', () => {
  const html = M.accountHtml(pageAccount());
  for (const [action] of PAGE_ACTIONS) {
    const button = html.match(
      new RegExp(
        '<button class="s-btn-ghost msc-ib[^"]*" type="button" data-act="' +
          action +
          '" title="([^"]+)" aria-label="([^"]+)">',
      ),
    );
    assert.ok(button, action);
    const [, title, ariaLabel] = button;
    assert.ok(title === ariaLabel && title.length > 0, action);
  }
  const threadsHtml = M.thAccHtml({ id: 't1', username: 'shop', bots: [] });
  for (const action of THREADS_ACTIONS) {
    const iconButton = new RegExp('msc-ib[^"]*" type="button" data-act="' + action + '" title=');
    assert.ok(iconButton.test(threadsHtml), action);
  }
});
check('apps: Facebook, Messenger, Instagram, Threads live; no WhatsApp', () => {
  assert.ok(
    /var META_APPS = \[\s*\{ app: 'facebook', live: true \},\s*\{ app: 'messenger', live: true \},\s*\{ app: 'instagram', live: true \},\s*\{ app: 'threads', live: true \},\s*\];/.test(
      MESSENGER_JS,
    ),
  );
  assert.ok(!/data-msc-wa|["']whatsapp["']/.test(MESSENGER_JS));
});
check('Disconnect goes through the shared account delete, taking the Page off its bot', () => {
  assert.ok(
    MESSENGER_JS.includes("'/channels/accounts/' + encodeURIComponent(id) + '/delete'") &&
      MESSENGER_JS.includes("form.append('go_khoi_bot', '1')"),
  );
});

// Instagram and Post insights ride on the same Page login as opt-in ticks.
check('Instagram: opt-in tick on the form, sent to the login', () => {
  const html = M.formHtml({ https: true }, null);
  assert.ok(html.includes('data-f-ig="1"') && !/data-f-ig="1" checked/.test(html));
  assert.ok(MESSENGER_JS.includes('instagram: !!(igTick && igTick.checked)'));
});
check('Post insights: opt-in tick on the form with its (i), sent to the login', () => {
  const html = M.formHtml({ https: true }, null);
  assert.ok(html.includes('data-f-insights="1"') && !/data-f-insights="1" checked/.test(html));
  assert.ok(html.includes('msc.insights_tick') && html.includes('msc.insights_tick_how'));
  assert.ok(MESSENGER_JS.includes('insights: !!(insightsTick && insightsTick.checked)'));
});
check('Instagram: the Page list names the linked account', () => {
  const html = M.pickHtml([
    { id: '1', name: 'Shop', ig_username: 'shop.vn' },
    { id: '2', name: 'Kho' },
  ]);
  assert.ok(html.includes('Instagram @shop.vn') && countOf(html, /Instagram @/g) === 1);
});
check('Instagram: a connected account shows on/off, none shows how to connect', () => {
  const linked = (on) => M.igRowHtml({ id: '17', username: 'shop.vn', on });
  const enabled = linked(true);
  assert.ok(
    enabled.includes('@shop.vn') &&
      enabled.includes('data-act-ig="1"') &&
      /value="1" selected/.test(enabled),
  );
  assert.ok(/value="0" selected/.test(linked(false)));
  const unlinked = M.igRowHtml({});
  assert.ok(unlinked.includes('msc.ig_none') && !unlinked.includes('data-act-ig'));
  const withInstagram = {
    id: 'a',
    page_id: '1',
    bots: [],
    instagram: { id: '17', username: 'x', on: true },
  };
  assert.ok(M.accountHtml(withInstagram).includes('@x'));
});

// Threads sits on the Meta card too, with its own login and webhook replies.
check('catalog card offers a Page and Threads', () => {
  const html = M.catCard('chat');
  assert.ok(html.includes('data-msc-open="1"') && html.includes('data-th-open="1"'));
});
const THREADS_PATHS = [
  '/threads/oauth/callback',
  '/threads/uninstall',
  '/threads/delete',
  '/threads/webhook',
];
check(
  'Threads form: every address Meta asks for, with Copy, the app id and secret, the reply mode, the login',
  () => {
    const html = M.thFormHtml({
      https: true,
      redirect_url: 'https://x/threads/oauth/callback',
      uninstall_url: 'https://x/threads/uninstall',
      delete_url: 'https://x/threads/delete',
      webhook_url: 'https://x/threads/webhook',
      verify_token: 'VT',
    });
    // The token is copied as is; every address is shown under the test host https://x.
    for (const entry of [...THREADS_PATHS, 'VT']) {
      const copied = entry === 'VT' ? entry : 'https://x' + entry;
      assert.ok(html.includes('data-copy="' + copied + '"'), entry);
    }
    const fields = ['data-th="app_id"', 'data-th="app_secret"', 'data-th-cmt', 'data-th="login"'];
    assert.ok(fields.every((field) => html.includes(field)));
    assert.ok(/data-th="login" disabled/.test(M.thFormHtml({ https: false })));
  },
);
check(
  'connected card: Pages and Threads counted, + Threads offered; Threads alone still shows it',
  () => {
    assert.strictEqual(M.groupHtml([], []), '');
    const html = M.groupHtml([], [{ id: 't1', username: 'shop' }]);
    assert.ok(
      html.includes('th.n') && !html.includes('msc.pages_n') && html.includes('data-th-open="1"'),
    );
  },
);
check('a Threads account row: @username, reply mode, Check, Log in again, Disconnect', () => {
  const html = M.thAccHtml({ id: 't1', username: 'shop', comments: 'reply', bots: [] });
  assert.ok(
    html.includes('@shop') && html.includes('data-th-mode') && /value="reply" selected/.test(html),
  );
  for (const action of THREADS_ACTIONS) {
    assert.ok(html.includes('data-act="' + action + '"'), action);
  }
});

// Search inside the connected Pages dialog, for shops with dozens of Pages.
check('fold drops Vietnamese marks and case, d-stroke included', () => {
  assert.strictEqual(M.fold('Đồ Chơi Teambuilding'), 'do choi teambuilding');
});
check('a Page is found by name, Page ID, Instagram and bot, not by the comment picker', () => {
  const haystack = M.searchText({
    id: 'a',
    page_name: 'Khung Rạp T&T',
    page_id: '1214665835053475',
    app_id: '17129',
    instagram: { username: 'khungrap_tt' },
    bots: [{ name: 'Chat Bot' }],
    comments: 'inbox',
  });
  for (const needle of ['khung rap', '1214665835053475', 'khungrap_tt', 'chat bot']) {
    assert.ok(haystack.includes(needle), needle);
  }
  assert.ok(!haystack.includes('hop thu'));
});
check('a Threads account is found by its username', () => {
  assert.ok(M.searchText({ id: 't1', username: 'shop_tt' }).includes('shop_tt'));
});
check('typing filters the cards, every word must match, and says when none does', () => {
  const cards = ['a', 'b', 'c'].map((id) => ({ dataset: { id }, hidden: false }));
  const noMatchLine = { hidden: true };
  const searchBox = { value: '', focus() {} };
  const byClass = { '.msc-q': searchBox, '.msc-none': noMatchLine };
  const dialog = {
    querySelector: (selector) => byClass[selector] || null,
    querySelectorAll: () => cards,
  };
  M.wireSearch(dialog, [
    { id: 'a', page_name: 'Khung Rạp Tây Nguyên' },
    { id: 'b', page_name: 'Khung Sự Kiện' },
    { id: 'c', page_name: 'Lều Bạt' },
  ]);
  const type = (text) => {
    searchBox.value = text;
    searchBox.oninput();
  };
  type('khung');
  assert.deepStrictEqual(hiddenFlags(cards), [false, false, true]);
  type('khung tay');
  assert.deepStrictEqual(hiddenFlags(cards), [false, true, true]);
  assert.strictEqual(noMatchLine.hidden, true);
  type('khong co');
  assert.ok(cards.every((card) => card.hidden) && noMatchLine.hidden === false);
  type('');
  assert.ok(cards.every((card) => !card.hidden) && noMatchLine.hidden === true);
});

if (failCount) {
  console.log('\n' + failCount + ' FAILED');
  process.exit(1);
}
console.log('\nall ok');
