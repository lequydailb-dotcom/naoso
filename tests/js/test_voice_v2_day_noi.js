/* Voice V2 - dây nối giữa dashboard và server (làn nhanh, nghe bằng Groq, bậc Live).

       node tests/js/test_voice_v2_day_noi.js

   Chỗ hỏng LẶNG LẼ nhất của đợt này: quên cờ `voice` trong khung WS là làn nhanh không bao giờ
   chạy mà không có lỗi nào; quên bọc onTranscript là Groq không bao giờ được hỏi. Test khoá:
     1. app.js gửi `voice: _tuGiong`, cờ bật khi đạo diễn commit; nạp cài đặt giọng từ /settings.
     2. voice.js ghi âm song song khi sttUpload, gửi /stt, bỏ đoạn dở khi mic tắt vì TTS.
     3. voice-live.js: PCM16 16 kHz lên, phát 24 kHz, interrupted xả hàng đợi, có sendText.
     4. app.js: chế độ live thì nút mic mở phiên Live, keep-alive không mở Web Speech.
     5. console.js có thẻ Giọng nói đọc /voice/options và tự lưu section voice; i18n đủ; index.html nạp voice-live.js. */
const fs = require('fs');
const path = require('path');
const root = path.join(__dirname, '..', '..');
const read = (p) => fs.readFileSync(path.join(root, p), 'utf8');
const app = read('dashboard/app.js'),
  voice = read('dashboard/voice.js'),
  live = read('dashboard/voice-live.js');
const consoleJs = read('dashboard/console.js'),
  html = read('dashboard/index.html');
const vi = JSON.parse(read('dashboard/i18n/vi.json')),
  en = JSON.parse(read('dashboard/i18n/en.json'));
const main = read('server/main.py');

let fails = [];
function check(name, cond) {
  console.log((cond ? 'ok   ' : 'FAIL ') + name);
  if (!cond) fails.push(name);
}

// 1
check(
  'app.js: khung WS mang voice: _tuGiong (V3: hoặc đang rảnh tay)',
  /const packet = \{\s*message: outgoing,[\s\S]{0,300}voice: fromVoice \|\| talkMode/.test(app),
);
check('app.js: commit từ đạo diễn bật cờ _tuGiong', /if \(each\) fromVoice = true;/.test(app));
check('app.js: gửi xong hạ cờ', /fromVoice = false;\s*\n\}/.test(app));
check(
  'app.js: chế độ theo đường gọi /voice/call, tai từ /voice/ear',
  /fetch\('\/voice\/call'\)/.test(app) &&
    /callMode = modeName;/.test(app) &&
    /fetch\('\/voice\/ear'\)/.test(app) &&
    /voice\.sttUpload = isUpload;/.test(app),
);
check(
  'app.js: xuất NaotaVoiceMode.refresh cho trang Cài đặt',
  /window\.NaotaVoiceMode = \{ refresh: loadVoiceSettings/.test(app),
);
check(
  'server: nhánh voice chỉ khi payload.voice + mode fast',
  /payload\.get\("voice"\)/.test(main) && /voice_conf\.get\("mode"\) == "fast"/.test(main),
);

// 2
// Callback behavior is covered by test_voice_focus_app and test_voice_capture_lifecycle.
check(
  'voice.js: MediaRecorder start(250) khi sttUpload',
  /if \(!this\.sttUpload \|\| !this\.micStream/.test(voice) && /recorder\.start\(250\)/.test(voice),
);
// POST language, partial capture and fallback execute in test_voice_capture_lifecycle.js.
check(
  'voice.js: mic tắt vì TTS thì bỏ đoạn ghi',
  /_muteRecognition\(\) \{[\s\S]{0,700}this\._stopRecorder\(\)\.catch/.test(voice),
);
check('voice.js: file quá nhỏ (dưới 2 KB) không gửi', /blob\.size < 2000/.test(voice));

// 3
check('live: 16 kHz lên, 24 kHz xuống', /IN_RATE = 16000,\s*OUT_RATE = 24000/.test(live));
check(
  'live: interrupted -> dropPlayback',
  /d\.type === 'interrupted'\) \{[\s\S]{0,120}dropPlayback\(\)/.test(live),
);
check('live: gửi Int16 buffer nhị phân', /sendCapture\(toPcm16\(f32\)\.buffer, canSend, socket\)/.test(live));
check(
  'voice.js: tải trước đoạn KẾ trong hàng đợi khi ở khúc cuối',
  /_preloadNextQueued\(\) \{/.test(voice) &&
    /this\._chunkIndex !== chunks\.length - 1\) return;/.test(voice) &&
    /else this\._preloadNextQueued\(\);/.test(voice),
);
check(
  'voice.js: enqueue lúc đang đọc thì tải trước ngay',
  /if \(this\.isPlaying\) this\._preloadNextQueued\(\);/.test(voice),
);
check(
  'voice.js: preload khớp theo URL, không theo index',
  /warm && warm\.url === url/.test(voice) && !/_preloaded\.i === i/.test(voice),
);
check(
  'server: làn nhanh chỉ đẩy câu đã khép qua split_speakable',
  /voice_brain\.split_speakable\(reply, spoken_upto, final\)/.test(main),
);
check(
  'live: có sendText và stop',
  /sendText: sendTypedText,\s*sendContext: sendPageContext/.test(live) && /type: 'stop'/.test(live),
);
check('live: phát nối tiếp theo nextAt', /queueEnd = startAt \+ chunkBuffer\.duration/.test(live));
check(
  'live: bị ngắt thì đo ms đã phát TRƯỚC khi xả rồi gửi khung played',
  /var heardMs = heardSoFarMs\(\);[\s\S]{0,80}dropPlayback\(\);[\s\S]{0,80}sendJson\(\{ type: 'played', ms: heardMs \}\)/.test(
    live,
  ),
);
check(
  'live: sendContext chỉ gửi khi đổi',
  /if \(latest === lastCtx/.test(live) &&
    /type: 'context'/.test(live) &&
    /sendContext: sendPageContext/.test(live),
);
check('live: nhận reconnected', /reconnected: \(\) => notify\('onReconnected'\)/.test(live));
check(
  'app.js: phiên Live gửi ngữ cảnh giao diện định kỳ',
  /setInterval\(pushLiveContext, 1500\)/.test(app) && /NaotaVoiceLive\.sendContext\(audioCtx\)/.test(app),
);
check(
  'server: ask_naota chạy nền bằng create_task, không await trong vòng đọc',
  /call\.track\(on_tool_call\(event\)\)/.test(main) && /task = asyncio\.create_task\(coro\)/.test(main),
);
check(
  'server: nhận khung context và played',
  /kind == "context"/.test(main) && /kind == "played"/.test(main),
);
check(
  'server: goaway -> reconnect',
  /if event\.get\("type"\) == "goaway":/.test(main) && /await prov\.reconnect\(\)/.test(main),
);

// 4
check(
  'app.js: chế độ live -> batLive/tatRanhTay ở nút mic',
  /if \(callMode === 'live'\) \{/.test(app) &&
    /startLive\((?:takeIncomingOpener\(\))?\)/.test(app) &&
    /else stopHandsFree\(\);/.test(app),
);
check(
  'app.js: keep-alive không mở Web Speech khi live',
  /talkMode &&\s*callMode !== 'live' &&\s*!voice\.isListening/.test(app),
);
check(
  'app.js: bản ghi Naota khi live ghi vào hội thoại',
  /logTurn\('naota', liveReplyText\.trim\(\)/.test(app),
);
check(
  'app.js: Esc hủy toàn bộ phiên giọng',
  /ev\.code === 'Escape'[\s\S]{0,500}stopHandsFree\(\)/.test(app),
);

// 5
// thẻ V2 (chế độ, bộ não, tai, nhà cung cấp Live, nút Lưu) thay bằng thẻ Giọng nói gọn tự lưu,
// canh chi tiết ở test_voice_settings_simple.js. Ở đây chỉ giữ dây nối tới máy chủ.
check(
  'console.js: thẻ Giọng nói đọc /voice/options và tự lưu section voice',
  /fetch\(['"]\/voice\/options\?brains=0['"]/.test(consoleJs) &&
    /renderVoiceCard\(\)/.test(consoleJs) &&
    /saveSetting\(['"]voice['"], \w+\)/.test(consoleJs),
);
check('index.html: nạp voice-live.js', /voice-live\.js\?v=/.test(html));
['settings.vc_title', 'settings.vc_engine', 'settings.vc_voice', 'app.live_error'].forEach((k) =>
  check('i18n vi+en có ' + k, typeof vi[k] === 'string' && typeof en[k] === 'string'),
);

if (fails.length) {
  console.log('\nFAIL:', fails.length, fails);
  process.exit(1);
}
console.log('\nOK - voice v2 dây nối');
