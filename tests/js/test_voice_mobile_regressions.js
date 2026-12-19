// Mobile voice regressions in dashboard/voice.js: how speech results are merged into the
// on-screen transcript, which language "auto" resolves to, how many words of a spoken reply
// are revealed, and the silent-WAV trick that unlocks audio on iOS.
//   node tests/js/test_voice_mobile_regressions.js
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const voiceSource = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'voice.js'),
  'utf8',
);

// The fake Audio element refuses to play until the test flips this switch, the way iOS blocks
// playback before a user gesture.
let audioBlocked = true;
let playCalls = 0;
class FakeAudio {
  setAttribute() {}
  play() {
    playCalls++;
    return audioBlocked ? Promise.reject(new Error('blocked')) : Promise.resolve();
  }
}

const sandbox = {
  window: { SpeechRecognition: class {}, speechSynthesis: { getVoices: () => [] } },
  navigator: { userAgent: 'iPhone' },
  localStorage: { getItem: () => null },
  setTimeout,
  clearTimeout,
  Audio: FakeAudio,
};
vm.runInNewContext(voiceSource, sandbox);

const NaotaVoice = sandbox.window.NaotaVoice;
const voice = new NaotaVoice();
voice.isSpeaking = () => false;

// One SpeechRecognition result: an array holding a single alternative, flagged final or not.
const speechResult = (transcript, isFinal = true) => Object.assign([{ transcript }], { isFinal });
const FINAL_SENTENCE = 'Em kiểm tra lại bản tin giá vàng.';

function interimTranscriptIsTheLatestPhrase() {
  let interimText;
  voice.onInterim = (text) => {
    interimText = text;
  };
  // Android Chrome repeats earlier phrases as separate finals; only the newest should show.
  voice.recognition.onresult({
    results: [
      speechResult('em kiểm tra'),
      speechResult('em kiểm tra lại'),
      speechResult('em kiểm tra lại bản tin giá vàng', false),
    ],
  });
  assert.equal(interimText, 'em kiểm tra lại bản tin giá vàng');
  clearTimeout(voice._silenceTimer);

  voice.recognition.onresult({ results: [speechResult(FINAL_SENTENCE)] });
  assert.equal(interimText, FINAL_SENTENCE);
  clearTimeout(voice._silenceTimer);
}

function fragmentMergeRules() {
  // A repeat is not doubled, a continuation is appended, a rephrase replaces.
  assert.equal(NaotaVoice.ghepManh('không', 'không không'), 'không không');
  assert.equal(NaotaVoice.ghepManh('xem giá vàng', 'và giá bạc'), 'xem giá vàng và giá bạc');
  assert.equal(NaotaVoice.ghepManh('Em kiểm tra.', 'em kiểm tra lại'), 'em kiểm tra lại');
}

function sessionEndCommitsAndDelivers() {
  voice._iosCache = false;
  voice.recognition.start = () => {};
  voice.recognition.onend();
  assert.equal(voice._committed, FINAL_SENTENCE);
  // Which transcript wins is decided by capture coverage; test_voice_capture_lifecycle.js covers it.

  voice.setRecognitionLang('auto');
  assert.equal(voice.recognition.lang, 'vi-VN');

  let deliveredText = '';
  voice.onTranscript = (text) => {
    deliveredText = text;
  };
  // Chrome opens a fresh session that has not produced any result yet.
  voice.recognition.onstart();
  voice.userStopped = true;
  voice.recognition.onend();
  assert.equal(deliveredText, FINAL_SENTENCE);
}

function revealedWordCountFollowsPlayback() {
  Object.assign(voice, {
    _iosCache: true,
    isPlaying: true,
    _countThis: true,
    _wordsDone: 4,
    ttsChunks: ['một hai ba bốn'],
    _chunkIndex: 0,
    currentAudio: { currentTime: 0.1, duration: Infinity },
  });
  assert.equal(voice.visibleWords(), 8);
  voice.currentAudio.currentTime = 0;
  assert.equal(voice.visibleWords(), 4);
}

const nextTick = () => new Promise((resolve) => setImmediate(resolve));

async function iosAudioUnlock() {
  voice._moKhoaAudioIOS();
  const unlockAudio = voice._iosAudio;
  // The unlock clip is a tiny silent WAV inlined as a data URL; check its header is consistent.
  const wavBytes = Buffer.from(unlockAudio.src.split(',')[1], 'base64');
  assert.equal(wavBytes.length, 204);
  assert.equal(wavBytes.readUInt32LE(40), wavBytes.length - 44);
  await nextTick();
  assert.equal(voice._iosUnlocked, false);

  // Once playback is allowed, a second attempt reuses the same element and succeeds.
  audioBlocked = false;
  voice._moKhoaAudioIOS();
  await nextTick();
  assert.equal(voice._iosAudio, unlockAudio);
  assert.equal(voice._iosUnlocked, true);

  // After unlocking, further calls must not try to play again.
  voice._moKhoaAudioIOS();
  assert.equal(playCalls, 2);
}

interimTranscriptIsTheLatestPhrase();
fragmentMergeRules();
sessionEndCommitsAndDelivers();
revealedWordCountFollowsPlayback();
iosAudioUnlock()
  .then(() => {
    console.log('ok mobile transcript, streaming text, iOS audio unlock regressions');
  })
  .catch((err) => {
    console.error(err);
    process.exitCode = 1;
  });
