// Sao chép tin nhắn đi qua MỘT hàm chung NaotaActs.copy (chat-acts.js), dùng cho chat chính, chat
// Team và nút sao chép khối code. Hàm này chạy được cả trên HTTP thường nhờ đường lùi textarea, và
// trả về chép được hay không, để chat Team hết im lặng khi hỏng và chép đúng chữ như chat chính.
//
// Run: node tests/js/test_copy_shared.js
'use strict';
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const inDashboard = (name) => path.join(dashboardDir, name);
const readDashboard = (name) => fs.readFileSync(inDashboard(name), 'utf8');

const Acts = require(inDashboard('chat-acts.js'));
const Teams = require(inDashboard('teams.js'));
const appSource = readDashboard('app.js');
const teamsSource = readDashboard('teams.js');
const renderSource = readDashboard('chat-render.js');
const indexSource = readDashboard('index.html');

let failCount = 0;
function check(label, passed, detail) {
  const suffix = passed || !detail ? '' : '  ' + detail;
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failCount++;
}

// document giả ghi lại từng bước của đường lùi textarea. execOutcome: true/false là kết quả
// execCommand trả về, 'throw' là để nó ném lỗi.
function recordingDocument(execOutcome) {
  const steps = [];
  const newTextarea = () => ({
    style: {},
    select: () => steps.push('select'),
    remove: () => steps.push('remove'),
  });
  return {
    log: steps,
    body: { appendChild: (node) => steps.push('append:' + node.value) },
    createElement: newTextarea,
    execCommand(command) {
      steps.push('exec:' + command);
      if (execOutcome === 'throw') throw new Error('no');
      return execOutcome;
    },
  };
}

const secureWindow = { isSecureContext: true };
const plainWindow = { isSecureContext: false };
const refusingClipboard = (reason) => ({ clipboard: { writeText: () => Promise.reject(reason) } });

async function checkCopyPaths() {
  // Trang bảo mật: dùng clipboard API.
  const written = [];
  const recordingClipboard = {
    clipboard: {
      writeText(text) {
        written.push(text);
        return Promise.resolve();
      },
    },
  };
  let copied = await Acts.copy('hello', {
    doc: recordingDocument(true),
    win: secureWindow,
    nav: recordingClipboard,
  });
  check(
    'secure page: uses the clipboard API and resolves true',
    copied === true && written[0] === 'hello',
  );

  // HTTP thường: không phải ngữ cảnh bảo mật nên lùi về textarea.
  let doc = recordingDocument(true);
  copied = await Acts.copy('plain', { doc, win: plainWindow, nav: refusingClipboard() });
  const steps = doc.log.join(',');
  check(
    'plain HTTP: textarea plus execCommand, resolves true',
    copied === true && steps === 'append:plain,select,exec:copy,remove',
    steps,
  );

  // Clipboard bị từ chối quyền: cũng lùi về textarea.
  doc = recordingDocument(true);
  copied = await Acts.copy('x', {
    doc,
    win: secureWindow,
    nav: refusingClipboard(new Error('denied')),
  });
  check(
    'clipboard permission denied: falls back to the textarea',
    copied === true && doc.log.indexOf('exec:copy') >= 0,
  );

  // Hỏng mọi đường: trả về false, không bao giờ reject.
  const noClipboard = (outcome) => ({ doc: recordingDocument(outcome), win: plainWindow, nav: {} });
  copied = await Acts.copy('x', noClipboard(false));
  check('execCommand refuses: resolves false', copied === false);
  copied = await Acts.copy('x', noClipboard('throw'));
  check('execCommand throws: resolves false without rejecting', copied === false);
}

// Chat Team chép chữ gì.
function checkTeamCopyText() {
  global.window = { NaotaVisibleMarkdown: (s) => String(s).replace(/<!--[\s\S]*?-->/g, '') };
  const agentMessage = {
    author_kind: 'agent',
    content: '## Plan\n\n**Bold** [link](https://x.y)\n<!-- NAOTA_ASK: {} -->',
  };
  const agentText = Teams.copyTextOf(agentMessage);
  check(
    'agent message: visible markdown only, hidden blocks removed',
    agentText === '## Plan\n\n**Bold** [link](https://x.y)\n',
    JSON.stringify(agentText),
  );
  delete global.window;

  const ownerMessage = { author_kind: 'owner', content: '> Lan: earlier answer\n\nmy reply' };
  const ownerText = Teams.copyTextOf(ownerMessage);
  check(
    'owner message: their own words, the quoted earlier message removed',
    ownerText === 'my reply',
    JSON.stringify(ownerText),
  );
}

// Dò mã nguồn: mọi chỗ sao chép đều gọi hàm chung.
function checkCallersUseSharedHelper() {
  check(
    'Team copyMsg calls the shared helper and reports the outcome',
    /var runFn = acts && acts\.copy \? acts\.copy\(textVal\) : Promise\.resolve\(false\);/.test(teamsSource) &&
      /showNote\(tr\(isOk \? 'teams\.copied' : 'common\.copy_fail'\)\)/.test(teamsSource) &&
      !/navigator\.clipboard/.test(teamsSource),
  );
  check(
    'main chat copyText routes through the shared helper',
    /function copyText\(str\) \{\s*return window\.NaotaActs\.copy\(str\);\s*\}/.test(appSource) &&
      !/function copyFallback/.test(appSource),
  );
  check(
    'chat-render.js code and artifact copy prefer the shared helper when it exists',
    /window\.NaotaActs && window\.NaotaActs\.copy\)\s*return window\.NaotaActs\.copy\(text\)/.test(
      renderSource,
    ),
  );

  // Số ?v= sau tên file trong index.html, 0 nếu không thấy.
  const cacheVersion = (fileName) => {
    const pattern = new RegExp(fileName.replace('.', '\\.') + '\\?v=(\\d+)');
    const found = indexSource.match(pattern) || [];
    return Number(found[1] || 0);
  };
  check(
    'cache version raised for chat-acts.js and teams.js',
    cacheVersion('chat-acts.js') >= 5 && cacheVersion('teams.js') >= 20,
  );
}

(async () => {
  await checkCopyPaths();
  checkTeamCopyText();
  checkCallersUseSharedHelper();

  if (failCount) {
    console.log('\nFAIL - test_copy_shared: ' + failCount);
    process.exit(1);
  }
  console.log('\nOK - test_copy_shared');
})();
