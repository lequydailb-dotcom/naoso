// Customer conversations page (bot inbox, Chatbot V2): structural canaries for
// dashboard/conversations.js.
//
//     node tests/js/test_hoi_thoai_khach.js
//
// Why it exists: the page is a delegated module like chatbots.js, and console.js only calls
// window.NaotaConversations.render(el). Losing that global, or forgetting to stop the refresh
// timer when the page goes away, leaves a blank page or a network loop running forever. Both fail
// silently and no other test notices. There is no fake DOM for the whole page yet, so these
// checks read the source.
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..', '..');
const readRepo = (...parts) => fs.readFileSync(path.join(ROOT, ...parts), 'utf8');
const SRC = readRepo('dashboard', 'conversations.js');
const CHANNELS_UI = readRepo('dashboard', 'inbox-channels.js');
const CONSOLE_CSS = readRepo('dashboard', 'console.css');
const STYLE_CSS = readRepo('dashboard', 'style.css');
const CHATBOTS = readRepo('dashboard', 'chatbots.js');
// Server side: the bot's brain name and removing an account from its bot must really exist
// there, not just as a string in the interface.
const CHANNEL_ROUTES = readRepo('server', 'routes', 'channels.py');
const ACCOUNTS_PY = readRepo('server', 'channel_accounts.py');
const VI = JSON.parse(readRepo('dashboard', 'i18n', 'vi.json'));

const failedNames = [];
function check(name, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}`);
  if (!passed) failedNames.push(name);
}

const allIn = (text, needles) => needles.every((needle) => text.includes(needle));

function checkModuleEntry() {
  // Check the MEANING (every door outside callers need) rather than the exact object shape;
  // pinning the shape would turn red each time a new door is added.
  check(
    'exports global NaotaConversations with render, mo, chonTab and themTaiKhoan',
    /window\.NaotaConversations\s*=\s*\{/.test(SRC) &&
      /\brender:\s*render\b/.test(SRC) &&
      /\bmo:\s*openFrom\b/.test(SRC) &&
      /\bchonTab:\s*selectTab\b/.test(SRC) &&
      /\bthemTaiKhoan:\s*openAddAccount\b/.test(SRC),
  );
}

// There is ONE token form. The bot-creation form used to have its own, so each channel's way of
// getting a token was written twice and a new channel meant editing both: the kind of quiet
// breakage nobody sees for three months.
function checkSingleTokenForm() {
  check(
    'only conversations.js knows how to take a token; chatbots.js has no token form left',
    SRC.includes('id="htToken"') &&
      !CHATBOTS.includes('id="cbToken"') &&
      !CHATBOTS.includes('/chatbots/verify-token'),
  );
  // Masked plain text (data-secret) rather than type=password, so the browser never autofills
  // the Naota password into it.
  check(
    'the token box is masked (data-secret) and never refilled with the old token',
    /id="htToken" ' \+\s*SECRET \+/.test(SRC) &&
      /var SECRET = 'type="text" data-secret /.test(SRC) &&
      !/id="htToken"[^>]*value="/.test(SRC),
  );
  check(
    'a check-token button before saving asks the platform of the chosen channel',
    SRC.includes('/channels/verify-token') &&
      /body: fd\(\{ channel: picked, token: token \}\)/.test(SRC),
  );
  check(
    'switching channel DROPS the checked token (it is an identity on the OTHER platform)',
    /function applyChannel\(channelId\) \{\s*\n\s*picked = channelId;\s*username = '';\s*extra = \{\};/.test(
      SRC,
    ),
  );
  check(
    'switching channel updates the whole form (token label, where to get a token)',
    allIn(SRC, ['htTokenLabel', 'htTokenNote', 'channel.lay_token']),
  );
  check(
    'each channel states its pros and cons on its button, the sentence comes from the server',
    /esc\(channel\.tom_tat \|\| ''\)/.test(SRC) && !/KENH_TOM\s*=/.test(SRC),
  );
  check(
    'channels are picked with logo cards, not a bare <select>',
    /class="cb-kenh"/.test(SRC) && /class="cb-kenh-o/.test(SRC) && SRC.includes('cb-kenh-logo'),
  );
  // Two columns squeeze each channel summary into five or six narrow lines on a phone, and it
  // does not scale: a fourth and fifth channel make the screen that much longer again.
  check(
    'channels are listed in ONE column, one per row, not a two column grid',
    /\.cb-kenh \{[^}]*flex-direction: column/.test(STYLE_CSS) &&
      !/\.cb-kenh \{[^}]*grid-template-columns: 1fr 1fr/.test(STYLE_CSS),
  );
  check(
    'the bot form opens this very form and gets back the account just linked',
    CHATBOTS.includes('NaotaConversations.themTaiKhoan') &&
      CHATBOTS.includes('onXong') &&
      /options\.onXong\(created\)/.test(SRC),
  );
}

function checkInboxBehaviour() {
  check(
    'the refresh timer stops itself once the node leaves the DOM',
    allIn(SRC, ['document.body.contains(_host)', 'clearInterval(_timer)']),
  );
  check(
    'the timer stays quiet while the tab is hidden or the Channel dialog is open',
    allIn(SRC, ['document.hidden', "querySelector('.ht-modal')"]),
  );
  check(
    'a background reload does NOT clear the shown list (the old screen survives a network blip)',
    /if \(!quiet\)\s*listEl\.innerHTML/.test(SRC) && SRC.includes('before === _listSig'),
  );
  check('reading a conversation marks it read', SRC.includes("'/read', { method: 'POST' }"));
  check(
    'take over / hand back to AI calls the mode route',
    /'\/mode', \{\s*method: 'POST',\s*body: fd\(\{ mode: nextMode \}\)/.test(SRC),
  );
  // The recording switch goes through the SHARED channel account API (no Zalo-only route left).
  check(
    'recording is toggled per channel account through the shared /channels/accounts API',
    allIn(SRC, ['/channels/accounts/', "'/watch'"]) && !SRC.includes('/conversations/zalo/'),
  );
  check(
    'nothing is guessed from the channel id: logo and label come from the server list (no zalo_personal branch)',
    !SRC.includes('"zalo_personal"') &&
      !SRC.includes("'zalo_personal'") &&
      SRC.includes('channel.logo'),
  );
  check(
    'replying to a customer from the inbox goes through /reply, only when the channel can',
    /'\/reply', \{\s*method: 'POST',\s*body: fd\(replyTarget \? \{ text: text, reply_to: replyTarget\.mid \} : \{ text: text \}\)/.test(
      SRC,
    ) && SRC.includes("canDo(conv.channel, 'tra_loi_tu_naota')"),
  );
  check(
    'four tabs Conversations | Bot | Channel | Stats (Chatbot v5), the Bot tab delegates to chatbots.js',
    /TABS = \['inbox', 'bot', 'kenh', 'thongke'\]/.test(SRC) &&
      SRC.includes('window.NaotaChatbots.render'),
  );
  check(
    'phone: opening a conversation adds thread-on and shows a back button',
    allIn(SRC, ["classList.add('thread-on')", '.ht-back']) &&
      /\.ht-wrap\.thread-on \.ht-list \{ display: none; \}/.test(CONSOLE_CSS) &&
      /\.ht-back \{ display: inline-flex; \}/.test(CONSOLE_CSS),
  );
  check(
    'body text goes up to 16px on small screens (reading standard)',
    /@media \(max-width: 900px\) \{[\s\S]*\.ht-bubble[^}]*font-size: 16px/.test(CONSOLE_CSS),
  );
  check(
    'bot lines go through mdToHtml (sanitised), customer lines are only escaped',
    allIn(SRC, ['window.mdToHtml(msg.text', 'bodyHtml = esc(msg.text']),
  );
  check(
    'a bot card on the Chatbot page opens the inbox filtered to that bot',
    CHATBOTS.includes('conversations().mo({ bot_id: bot.id })') &&
      CHATBOTS.includes('const conversations = () => window.NaotaConversations'),
  );
}

// Channel account cards. Looking at the Channel tab showed "text overflowing, and no way to delete
// a channel any more". Both were silent breakage.
function checkAccountCards() {
  // 1. An MCP error is one JSON blob without a single space. Left as loose text inside a flex
  //    container it becomes an ANONYMOUS flex item that CSS cannot reach to allow wrapping, so it
  //    spills over the next card.
  check(
    'the error text is wrapped in a <span> instead of loose text',
    /class="ht-acc-loi" title="' \+\s*esc\(account\.loi\)/.test(SRC) &&
      /'<span>' \+\s*esc\(String\(account\.loi\)\.slice\(0, 200\)\) \+\s*'<\/span>/.test(SRC),
  );
  check(
    'CSS lets the error text break between characters',
    /\.ht-acc-loi span \{[^}]*min-width: 0/.test(CONSOLE_CSS) &&
      /\.ht-acc-loi span \{[^}]*overflow-wrap: anywhere/.test(CONSOLE_CSS),
  );
  check(
    'the account card also stops overflow (long bot names or platform ids)',
    /\.ht-acc \{[^}]*overflow-wrap: anywhere/.test(CONSOLE_CSS),
  );

  // 2. The server refuses to delete an account that has a bot attached; the old interface turned
  //    that refusal into "hide the button", so the user never found a delete and was never told why.
  check(
    'CANARY: the Delete button is NO longer hidden by xoa_duoc',
    !/(a|account)\.xoa_duoc\s*\? '<button[^']*ht-acc-xoa/.test(SRC) && SRC.includes('ht-acc-xoa'),
  );
  check(
    'every bot channel card has a Delete button',
    /account\.kind === 'bot'\s*\n?\s*\? '<button type="button" class="s-btn-ghost ht-acc-xoa">/.test(
      SRC,
    ),
  );
}

// A bot account BELONGS TO ONE BRAIN (the `brain` field of the account store) and this tab filters
// by the open brain. Accounts used to be global, so the tab mixed every brain and nobody could tell
// which were theirs. The following must hold:
function checkAccountBrains() {
  check(
    'the account store has its own brain field, not inferred from the bot',
    CHANNEL_ROUTES.includes("'brain': account.get('brain') or ''") &&
      ACCOUNTS_PY.includes("def list_accounts(channel: str = '', brain: str = '')"),
  );
  // An empty brain (`mine`) still skips the filter; any spelling of the open brain matches.
  check(
    'an account with NO brain shows in EVERY brain (no token goes invisible)',
    /mine = _clean_brain\(entry\.get\('brain'\)\)\s*\n\s*return not \(wanted_brain and _foreign_brain\(mine, wanted_brain\)\)/.test(
      ACCOUNTS_PY,
    ) && /return bool\(owner\) and owner != wanted and /.test(ACCOUNTS_PY),
  );
  check(
    'the tab calls the API with the open brain',
    /api\(\s*'\/channels\/accounts\?brain=' \+ encodeURIComponent\(brain\(\)\)/.test(SRC),
  );
  check(
    'a switch shows EVERY brain, to find an account linked in the wrong place',
    /_allBrains \? '&tat_ca=1' : ''/.test(SRC) &&
      CHANNELS_UI.includes("tr('ht.tk_xem_moi_brain')") &&
      /class="kn-allbr-cb"/.test(CHANNELS_UI),
  );
  check(
    'the filter row says which brain is shown (a shorter list needs a reason)',
    CHANNELS_UI.includes("tr('ht.tk_loc_brain', { brain: ctx.brainName() })") &&
      /brainName: function \(\) \{\s*return brainLabel\(brain\(\)\);\s*\}/.test(SRC) &&
      VI['ht.tk_loc_brain'].includes('{brain}'),
  );
  // A real brain key is "brain" or an absolute path. Printed as is, it reads "brain brain" or a
  // long winding path, which was seen in a screenshot.
  check(
    'the brain label shows a READABLE name, not the raw key',
    /function brainLabel\(key\)/.test(SRC) &&
      /option\.dataset && \(option\.dataset\.brainLabel \|\| option\.dataset\.brainName\)/.test(
        SRC,
      ) &&
      /replace\(\/\\s\*·\\s\*\\d\+\\\+\?\$\//.test(SRC),
  );
  // The brain label appears on a card only when there is something to say. With a brain filter
  // already on, repeating the open brain's name on every card is just noise.
  check(
    'a card names a brain when: viewing every brain / no owner yet / bot lives in another brain',
    SRC.includes("window.t('ht.tk_chua_brain')") &&
      SRC.includes("window.t('ht.tk_bot_brain_khac', { brain: brainLabel(botBrain) })") &&
      /_allBrains \|\| accBrain !== openBrain/.test(SRC) &&
      CHANNEL_ROUTES.includes("'bot_brain': owner.get('brain') or ''"),
  );
  check(
    'CANARY: no unconditional brain name after the bot name any more',
    !SRC.includes('window.t("ht.o_brain", { brain: a.bot_brain })') &&
      !SRC.includes("window.t('ht.o_brain', { brain: account.bot_brain })"),
  );
  check(
    "an account's brain can be changed (the way out after linking it in the wrong place)",
    SRC.includes("window.t('ht.lb_brain_tk')") &&
      /payload\.brain = brainSel\.value/.test(SRC) &&
      ACCOUNTS_PY.includes("'brain'") &&
      /'meta', 'brain'\)/.test(ACCOUNTS_PY),
  );
}

function checkDeleteFlow() {
  check(
    'Delete removes the account from its bot and deletes it AT ONCE, with a single question',
    /window\.t\(account\.bot_mot_tk \? 'ht\.xoa_go_bot_cuoi' : 'ht\.xoa_go_bot'/.test(SRC) &&
      /go_khoi_bot: account\.bot_id \? '1' : ''/.test(SRC),
  );
  check(
    'the question names the bot, its brain and the account',
    ['ht.xoa_go_bot', 'ht.xoa_go_bot_cuoi'].every((key) =>
      allIn(VI[key], ['{bot}', '{brain}', '{ten}']),
    ),
  );
  // Removing the LAST account leaves the bot with no token, unable to start again. That needs a
  // different question, and the interface must say so when the server switched the bot off.
  check(
    "a bot's last account gets its OWN question",
    VI['ht.xoa_go_bot_cuoi'] !== VI['ht.xoa_go_bot'] &&
      /DUY NH[ẤA]T/.test(VI['ht.xoa_go_bot_cuoi']),
  );
  check(
    'when the server switches the bot off the interface says so',
    /if \(resp && resp\.bot_tat\) alert\(window\.t\('ht\.da_tat_bot'/.test(SRC) &&
      CHANNEL_ROUTES.includes("switched_off = bot.get('name') or ''") &&
      CHANNEL_ROUTES.includes("return {'ok': True, 'bot_tat': switched_off}"),
  );
  // CANARY for the old shortcut. The Chatbot tab only loads the open brain's bots, so jumping
  // there to edit a bot in another brain always ended in "switch brain and retry" without naming
  // the brain. The DISPATCH and LISTEN calls are checked rather than the bare event name: the
  // comment explaining the removal mentions that name, which would trip a bare-name canary.
  check(
    'CANARY: no more jumping to the Chatbot tab to remove an account',
    !/dispatchEvent\(\s*new CustomEvent\(["']naota:chatbot-edit["']/.test(SRC) &&
      !/addEventListener\("naota:chatbot-edit"/.test(CHATBOTS),
  );
  check(
    "CANARY: that path's error sentence is gone from the dictionary too",
    !('cb.khong_thay_bot' in VI),
  );
  // Personal Zalo is a CONNECTION on the Connections page and cannot be deleted here. The card
  // must still point the way rather than stay mute.
  check(
    'a channel card that cannot be deleted here points to the Connections page',
    allIn(SRC, ['ht-acc-ket-noi', "window.t('ht.mo_ket_noi')"]) &&
      /connectBtn\.onclick = function \(\) \{\s*try \{\s*window\.NaotaNav\.go\('mcp'\)/.test(SRC),
  );
  // 3. The button at the end of a channel row was squeezed into the leftover room and broke onto
  //    two lines ("Open / Connect").
  check(
    'the channel row button keeps its own width',
    /\.ht-src > button \{[^}]*flex: none/.test(CONSOLE_CSS) &&
      /\.ht-src > button \{[^}]*white-space: nowrap/.test(CONSOLE_CSS),
  );
}

checkModuleEntry();
checkSingleTokenForm();
checkInboxBehaviour();
checkAccountCards();
checkAccountBrains();
checkDeleteFlow();
check('no em dash character used', !SRC.includes('\u2014') && !CHATBOTS.includes('\u2014'));

if (failedNames.length) {
  console.log(`\nDO ${failedNames.length} muc: ${failedNames.join(', ')}`);
  process.exit(1);
}
console.log('\nOK - test_hoi_thoai_khach: tat ca pass');
