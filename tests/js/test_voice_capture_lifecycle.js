/* NaotaVoice (dashboard/voice.js): one capture turn from mic open to the text handed to chat.

       node tests/js/test_voice_capture_lifecycle.js      (run from the repo root)

   voice.js is loaded into a fresh vm sandbox per case, with a scripted MediaRecorder, an inert
   SpeechRecognition and a timer table the case can fire by hand. The cases pin the races that
   bit real users: a late Android final rewriting what was on screen, a Groq answer arriving out
   of order, a recognizer that never reports it closed, speaker audio leaking back in as words. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const cases = [];
const scenario = (title, body) => cases.push([title, body]);

// A promise the case settles itself, to hold a network reply or a mic permission open.
function controllable() {
  let settle;
  const promise = new Promise((done) => {
    settle = done;
  });
  return { promise, resolve: settle };
}
const nextTurn = () => new Promise((done) => setImmediate(done));

// Big enough that voice.js treats the recording as worth uploading.
const recordingBlob = () => new Blob(['x'.repeat(3000)]);

function speechEvent(transcript, isFinal) {
  const alternatives = [{ transcript }];
  alternatives.isFinal = isFinal;
  return { results: [alternatives] };
}

let voiceSource = null;
function harness(onTranscript = () => {}, options = {}) {
  if (voiceSource === null) voiceSource = fs.readFileSync('dashboard/voice.js', 'utf8');
  const timers = new Map();
  let lastTimer = 0;

  // Hands out chunks only when told to; stop() flushes `finalChunk` the way a real one does.
  class ScriptedRecorder {
    static isTypeSupported() {
      return true;
    }
    constructor() {
      this.state = 'inactive';
      this.mimeType = 'audio/webm';
      this.finalChunk = 'tail';
    }
    start() {
      this.state = 'recording';
    }
    chunk(text) {
      this.ondataavailable({ data: new Blob([text]) });
    }
    stop() {
      this.state = 'inactive';
      queueMicrotask(() => {
        this.chunk(this.finalChunk);
        this.onstop();
      });
    }
  }
  class SilentRecognition {
    start() {}
    stop() {}
    abort() {}
  }

  const sandbox = {
    window: {
      SpeechRecognition: SilentRecognition,
      speechSynthesis: { cancel() {}, getVoices: () => [] },
    },
    navigator: { userAgent: 'Chrome desktop' },
    localStorage: { getItem: () => null },
    MediaRecorder: ScriptedRecorder,
    Blob,
    FormData,
    AbortController,
    console,
    setTimeout: (callback) => {
      lastTimer += 1;
      timers.set(lastTimer, callback);
      return lastTimer;
    },
    clearTimeout: (handle) => timers.delete(handle),
    setInterval: () => 0,
    clearInterval() {},
  };
  vm.runInNewContext(voiceSource, sandbox);
  const voice = new sandbox.window.NaotaVoice({ onTranscript, ...options });
  voice.isSpeaking = () => false;
  return { voice, context: sandbox, timers };
}

// The upload path: a finished recording is on hand and Groq transcription is switched on.
function armUpload(voice, complete = true) {
  voice.sttUpload = true;
  voice._recComplete = complete;
  voice._stopRecorder = async () => recordingBlob();
}
const replyJson =
  (body, ok = true) =>
  async () => ({ ok, json: async () => body });

// Runs _quaStt on a browser draft; `run.text` is whatever it finally handed back.
function startTranscribe(voice, draft) {
  const run = { text: undefined };
  run.done = voice._quaStt(draft, (text) => {
    run.text = text;
  });
  return run;
}
async function transcribe(voice, draft) {
  const run = startTranscribe(voice, draft);
  await run.done;
  return run.text;
}

// Cuts out everything a test about recognition does not want touching real audio or the mic.
function quietStartPath(voice) {
  voice._startMicMeter = async () => {};
  voice.stopSpeaking = () => {};
  voice._moKhoaAudioIOS = () => {};
}

// ---------------------------------------------------------------- defaults and stopping

scenario('a fresh install picks Emma Multilingual as the reading voice', () => {
  assert.equal(harness().voice.ttsVoice, 'en-US-EmmaMultilingualNeural');
});

scenario(
  'after stop, a late Android final cannot rewrite the words already on screen',
  async () => {
    const sent = [];
    const shown = [];
    const { voice } = harness((text) => sent.push(text), { onInterim: (text) => shown.push(text) });
    voice.isListening = true;
    voice.recognition.onresult(speechEvent('Em phải trả lời vâng', false));
    voice.stopListening();
    voice.recognition.onresult(speechEvent('Em phải trở thành Vân', true));
    voice.recognition.onend();
    await voice._sttDelivery;
    assert.deepEqual(sent, ['Em phải trả lời vâng']);
    assert.equal(shown.at(-1), sent[0]);
  },
);

scenario('stopping before any result still keeps the final the recognizer sends', async () => {
  const sent = [];
  const { voice } = harness((text) => sent.push(text));
  voice.isListening = true;
  voice.stopListening();
  voice.recognition.onresult(speechEvent('Alo anh muốn em chuyển lại giọng của Vân', true));
  voice.recognition.onend();
  await voice._sttDelivery;
  assert.deepEqual(sent, ['Alo anh muốn em chuyển lại giọng của Vân']);
});

scenario('the ended callback of stopped audio cannot move on to the next answer', () => {
  const { voice, context } = harness();
  context.Audio = class {
    play() {
      return new Promise(() => {});
    }
    pause() {}
  };
  for (const hook of ['_apAmLuong', '_canhTreo', '_preloadNextQueued']) voice[hook] = () => {};
  voice.ttsChunks = ['câu cũ'];
  voice._playChunk(0);
  const staleOnEnded = voice.currentAudio.onended;
  voice.stopSpeaking();
  voice.ttsChunks = ['câu mới'];
  let movedOn = false;
  voice._playChunk = () => {
    movedOn = true;
  };
  staleOnEnded();
  assert.equal(movedOn, false);
});

// ---------------------------------------------------------------- browser draft against Groq

scenario(
  'a locked transcript stays as typed; the optional STT text is only a suggestion',
  async () => {
    const suggested = [];
    const { voice, context } = harness(() => {}, {
      preserveTranscript: true,
      onTranscriptSuggestion: (text) => suggested.push(text),
    });
    armUpload(voice);
    context.fetch = replyJson({ ok: true, text: 'Vân' });
    assert.equal(await transcribe(voice, 'vâng'), 'vâng');
    assert.deepEqual(suggested, ['Vân']);
  },
);

// Once the user has chosen Groq Whisper, Groq's words are what get sent. The dashboard used to
// pin Chrome's draft, so a spoken "Cloudflare" still went out as "clash".
scenario('the chosen Groq transcript wins over the browser draft', async () => {
  const { voice, context } = harness(() => {});
  armUpload(voice);
  context.fetch = replyJson({ ok: true, text: 'Cloudflare là dịch vụ lưu trữ đám mây' });
  const text = await transcribe(voice, 'clash là dịch vụ như chưa đám mây');
  assert.equal(text, 'Cloudflare là dịch vụ lưu trữ đám mây');
});

// The draft rides along so the server can compare; when Groq invents a video outro it says so.
scenario('the browser draft goes up with the audio so the server can cross-check', async () => {
  const { voice, context } = harness(() => {});
  armUpload(voice);
  let draftField;
  context.fetch = async (url, init) => {
    draftField = init.body.get('draft');
    return { ok: true, json: async () => ({ ok: false, ly_do: 'lech_ban_nhap' }) };
  };
  const text = await transcribe(voice, 'today How are you chào em nhé');
  assert.equal(draftField, 'today How are you chào em nhé');
  assert.equal(text, 'today How are you chào em nhé');
});

scenario('when Groq fails the browser draft is what gets sent', async () => {
  const { voice, context } = harness(() => {});
  armUpload(voice);
  context.fetch = replyJson({ ok: false, ly_do: 'loi' }, false);
  assert.equal(await transcribe(voice, 'clash là dịch vụ'), 'clash là dịch vụ');
});

scenario('app.js never locks the transcript against the chosen Groq STT', () => {
  const appPath = require('path').join(__dirname, '..', '..', 'dashboard', 'app.js');
  const appSrc = require('fs').readFileSync(appPath, 'latin1');
  assert.equal(/preserveTranscript:\s*true/.test(appSrc), false);
});

scenario('a chosen voice that fails is reported, never quietly swapped for the browser', () => {
  const { voice } = harness();
  let fellBack = false;
  let reported = '';
  voice.vietnameseVoice = { name: 'Google tiếng Việt' };
  voice.ttsChunks = ['Vâng anh.'];
  voice._speakBrowser = () => {
    fellBack = true;
  };
  voice.stopSpeaking = () => {};
  voice.onPlaybackError = (message) => {
    reported = message;
  };
  voice._chunkFailed(0, true);
  assert.equal(fellBack, false);
  assert.ok(reported);
});

scenario('focus mode drops background talk before uploading or delivering it', async () => {
  const sent = [];
  const { voice, context } = harness((text) => sent.push(text), {
    acceptTranscript: (text) => text.startsWith('Naota'),
  });
  armUpload(voice);
  let uploadCount = 0;
  context.fetch = async () => {
    uploadCount += 1;
    return { ok: true, json: async () => ({ text: 'Naota mở chat' }) };
  };
  voice.onTranscript('mua ngay trên TV');
  await nextTurn();
  assert.equal(uploadCount, 0);
  assert.deepEqual(sent, []);
  voice.onTranscript('Naota mở chat');
  await voice._sttDelivery;
  assert.equal(uploadCount, 1);
  assert.deepEqual(sent, ['Naota mở chat']);
});

// ---------------------------------------------------------------- recognizer that hangs

scenario('handing over to Live waits for browser capture to truly end', async () => {
  const sent = [];
  const { voice } = harness((text) => sent.push(text));
  voice.isListening = true;
  voice.accumulatedTranscript = 'tiếng TV đang chép';
  voice.cancelListening();
  let freed = false;
  const waiting = voice.waitForCaptureEnd().then((ok) => {
    freed = ok;
  });
  await nextTurn();
  assert.equal(freed, false);
  voice.recognition.onend();
  await waiting;
  assert.equal(freed, true);
  assert.deepEqual(sent, []);
});

// Chrome now and then never answers start() or stop(). The busy flags used to stick until a
// page reload; now the wedged recognizer is thrown away and a new one built.
scenario(
  'a recognizer that never confirms it closed is replaced and capture is freed',
  async () => {
    const { voice, timers } = harness();
    const wedged = voice.recognition;
    voice.isListening = true;
    voice._stopping = true;
    let freed = null;
    const waiting = voice.waitForCaptureEnd().then((ok) => {
      freed = ok;
    });
    await nextTurn();
    assert.equal(freed, null);
    for (const fire of [...timers.values()]) fire(); // the 2 s grace runs out with no onend
    await waiting;
    assert.equal(freed, true, 'the waiter is released instead of failing the call');
    assert.notEqual(voice.recognition, wedged, 'a fresh recognizer replaces the wedged one');
    assert.equal(wedged.onend, null, 'the wedged one can no longer fire into the voice state');
    assert.equal(voice.isListening || voice._starting || voice._stopping, false);
  },
);

scenario('a start that never answered gets a new recognizer on the next startListening', () => {
  const { voice } = harness();
  let startCalls = 0;
  voice._startMicMeter = () => {};
  voice._starting = true;
  voice._chuyenLuc = Date.now() - 6000; // past KET_MS
  const wedged = voice.recognition;
  wedged.constructor.prototype.start = function () {
    startCalls += 1;
  };
  voice.startListening();
  assert.notEqual(voice.recognition, wedged);
  assert.equal(startCalls, 1, 'the fresh recognizer is started');
  assert.equal(voice._starting, true);
});

scenario('a start pending for only a moment is not touched', () => {
  const { voice } = harness();
  voice._starting = true;
  voice._chuyenLuc = Date.now();
  const current = voice.recognition;
  voice.startListening();
  assert.equal(voice.recognition, current);
});

// ---------------------------------------------------------------- the recording itself

function recordingVoice() {
  const { voice } = harness();
  voice.sttUpload = true;
  voice.micStream = {};
  voice.isListening = true;
  voice._startRecorder();
  return voice;
}
const blobText = async (pendingBlob) => (await pendingBlob).text();

scenario('the last chunk that stop() flushes is part of the recording', async () => {
  const voice = recordingVoice();
  voice._rec.chunk('head');
  assert.equal(await blobText(voice._stopRecorder()), 'headtail');
});

scenario('chunks arriving late from one recording never leak into the next', async () => {
  const voice = recordingVoice();
  voice._rec.chunk('first');
  voice._rec.finalChunk = 'tailA';
  const firstStop = voice._stopRecorder();
  voice._startRecorder();
  voice._rec.chunk('second');
  voice._rec.finalChunk = 'tailB';
  await firstStop;
  assert.equal(await blobText(voice._stopRecorder()), 'secondtailB');
});

scenario('a full recording may shorten a long browser guess to a short answer', async () => {
  const { voice, context } = harness();
  armUpload(voice);
  context.fetch = replyJson({ ok: true, text: 'Không.' });
  const text = await transcribe(voice, 'không không không không không không');
  assert.equal(text, 'Không.');
});

scenario('a capture that started late trusts the browser, not the partial recording', async () => {
  const { voice, context } = harness();
  armUpload(voice, false);
  let uploadCount = 0;
  context.fetch = async () => {
    uploadCount += 1;
    return { ok: true, json: async () => ({ ok: true, text: 'Naota' }) };
  };
  const text = await transcribe(voice, 'Đưa anh về màn hình trò chuyện nhé.');
  assert.equal(text, 'Đưa anh về màn hình trò chuyện nhé.');
  assert.equal(uploadCount, 0);
});

scenario('STT answers come out in the order spoken even if the second returns first', async () => {
  const { voice, context } = harness();
  armUpload(voice);
  const firstReply = controllable();
  const secondReply = controllable();
  let requestCount = 0;
  context.fetch = () => {
    requestCount += 1;
    return requestCount === 1 ? firstReply.promise : secondReply.promise;
  };
  const sent = [];
  const turnOne = voice._quaStt('lượt một', (text) => sent.push(text));
  const turnTwo = voice._quaStt('lượt hai', (text) => sent.push(text));
  await nextTurn();
  secondReply.resolve({ ok: true, json: async () => ({ ok: true, text: 'hai' }) });
  await nextTurn();
  assert.deepEqual(sent, []);
  firstReply.resolve({ ok: true, json: async () => ({ ok: true, text: 'một' }) });
  await Promise.all([turnOne, turnTwo]);
  assert.deepEqual(sent, ['một', 'hai']);
});

scenario('STT sends the language chosen when the turn began, explicit auto included', async () => {
  for (const chosen of ['vi-VN', 'en-US', 'auto']) {
    const { voice, context } = harness();
    voice.setRecognitionLang(chosen);
    voice.sttUpload = true;
    voice._recComplete = true;
    const audio = controllable();
    voice._stopRecorder = () => audio.promise;
    let langField;
    context.fetch = async (url, init) => {
      langField = init.body.get('lang');
      return { ok: true, json: async () => ({ ok: true, text: 'kết quả' }) };
    };
    const run = voice._quaStt('câu gốc', () => {});
    voice.setRecognitionLang('fr-FR'); // changing it mid-turn must not leak into this upload
    audio.resolve(recordingBlob());
    await run;
    assert.equal(langField, chosen);
  }
});

scenario('a network error or a timeout keeps what the browser heard', async () => {
  for (const viaTimeout of [false, true]) {
    const { voice, context, timers } = harness();
    armUpload(voice);
    context.fetch = (url, init) => {
      if (!viaTimeout) return Promise.reject(new Error('offline'));
      return new Promise((resolve, reject) =>
        init.signal.addEventListener('abort', () => reject(new Error('timeout'))),
      );
    };
    const run = startTranscribe(voice, 'Đưa anh về trò chuyện nhé.');
    await nextTurn();
    if (viaTimeout) for (const fire of timers.values()) fire();
    await run.done;
    assert.equal(run.text, 'Đưa anh về trò chuyện nhé.');
    assert.equal(voice.isTranscribing, false);
  }
});

// ---------------------------------------------------------------- speaker echo and restarts

function lastDelivered(voice) {
  const box = { text: '' };
  voice.onTranscript = (text) => {
    box.text = text;
  };
  return box;
}

scenario('muting for TTS throws away words kept from earlier recognition segments', () => {
  const { voice } = harness();
  const delivered = lastDelivered(voice);
  voice.isListening = true;
  voice._committed = 'tiếng loa cũ';
  voice._muteRecognition();
  voice.recognition.onend();
  assert.equal(delivered.text, '');
});

scenario('pressing start twice while recognition is opening opens only one session', () => {
  const { voice } = harness();
  let startCalls = 0;
  quietStartPath(voice);
  voice.recognition.start = () => {
    startCalls += 1;
  };
  voice.startListening(true);
  voice.startListening(true);
  assert.equal(startCalls, 1);
});

scenario('a new start clears an old pending stop; muting while opening aborts at onstart', () => {
  const { voice } = harness();
  let abortCalls = 0;
  let startEvents = 0;
  quietStartPath(voice);
  voice._stopPending = true;
  voice.recognition.abort = () => {
    abortCalls += 1;
  };
  voice.onStart = () => {
    startEvents += 1;
  };
  voice.startListening();
  assert.equal(voice._stopPending, false);
  voice._muteRecognition();
  assert.equal(voice._resumeAfterTTS, true);
  voice.recognition.onstart();
  // one abort straight away, one more when the delayed onstart arrives
  assert.equal(abortCalls, 2);
  assert.equal(startEvents, 0);
});

scenario('a result arriving after the TTS mute is dropped even when playback is over', () => {
  const { voice } = harness();
  const delivered = lastDelivered(voice);
  voice.isListening = true;
  voice._muteRecognition();
  voice.recognition.onresult(speechEvent('tiếng loa', true));
  voice.recognition.onend();
  assert.equal(delivered.text, '');
});

scenario('cancelling the voice session throws away an STT answer still in flight', async () => {
  const { voice, context } = harness();
  armUpload(voice);
  const reply = controllable();
  context.fetch = () => reply.promise;
  const run = startTranscribe(voice, 'lượt cũ');
  run.text = '';
  await nextTurn();
  assert.equal(typeof voice.cancelListening, 'function');
  voice.cancelListening();
  reply.resolve({ ok: true, json: async () => ({ ok: true, text: 'Naota' }) });
  await run.done;
  assert.equal(run.text, '');
  assert.equal(voice.isTranscribing, false);
});

scenario('a mic permission granted after cancel does not reopen capture', async () => {
  const { voice, context } = harness();
  const permission = controllable();
  let trackStops = 0;
  voice._ensureCtx = () => ({
    createAnalyser: () => ({}),
    createMediaStreamSource: () => ({ connect() {}, disconnect() {} }),
  });
  context.navigator.mediaDevices = { getUserMedia: () => permission.promise };
  const opening = voice._startMicMeter();
  voice._nhaMicStream();
  const track = {
    stop() {
      trackStops += 1;
    },
  };
  permission.resolve({ getTracks: () => [track] });
  await opening;
  assert.equal(voice.micStream, null);
  assert.equal(trackStops, 1);
});

scenario('when recognition ends, the silence timer of that turn is cleared', () => {
  const { voice, context, timers } = harness();
  voice._silenceTimer = context.setTimeout(() => voice.stopListening(), 100);
  voice.userStopped = true;
  voice.recognition.onend();
  assert.equal(timers.size, 0);
});

scenario('adaptive capture stays open until audio plays; new words cancel the queued reply', () => {
  let voice;
  let heard = '';
  let speakStarts = 0;
  let pauses = 0;
  const built = harness(() => {}, {
    onInterim: (text) => {
      if (!text) return;
      heard = text;
      voice.stopSpeaking();
    },
    onSpeakStart: () => speakStarts++,
  });
  voice = built.voice;
  built.context.Audio = class {
    play() {
      return new Promise(() => {});
    }
    pause() {
      pauses += 1;
    }
    load() {}
  };
  voice.isSpeaking = () => voice.isPlaying;
  for (const hook of ['_giuTaiKhiDoc', '_startBargeMonitor', '_apAmLuong', '_canhTreo']) {
    voice[hook] = () => {};
  }
  voice._ensureCtx = () => null;
  Object.assign(voice, {
    managedEndpoint: true,
    handsFree: true,
    isListening: true,
    ttsEnabled: true,
  });
  voice.enqueueSpeak('Phản hồi cũ');
  const staleOnPlaying = voice.currentAudio.onplaying;
  assert.equal(voice._discardRecognition, undefined, 'do not mute while downloading audio');
  assert.equal(speakStarts, 0, 'speak-start means actual playback');
  voice.recognition.onresult(speechEvent('anh còn muốn nói thêm', false));
  assert.equal(heard, 'anh còn muốn nói thêm');
  assert.ok(pauses > 0);
  staleOnPlaying();
  assert.equal(speakStarts, 0, 'late playing callback is inert after cancel');
});

scenario(
  'managed endpoint keeps the iOS draft across capture end and does not send it',
  async () => {
    const sent = [];
    const { voice, timers } = harness((text) => sent.push(text));
    voice.managedEndpoint = true;
    voice._laIOS = () => true;
    voice.isListening = true;
    voice.recognition.onresult(speechEvent('Ý là', false));
    assert.equal(timers.size, 0, 'controller owns the only deadline');
    voice.recognition.onend();
    await voice._sttDelivery;
    assert.deepEqual(sent, []);
    assert.equal(voice._committed, 'Ý là');
    voice.recognition.onstart();
    assert.equal(voice._committed, 'Ý là');
    voice.isListening = true;
    voice.stopListening();
    voice.recognition.onend();
    await voice._sttDelivery;
    assert.deepEqual(sent, ['Ý là']);
  },
);

scenario('a failed managed restart keeps the draft and reports the capture error', async () => {
  const sent = [];
  const errors = [];
  const { voice } = harness((text) => sent.push(text), { onError: (err) => errors.push(err) });
  voice.managedEndpoint = true;
  voice.accumulatedTranscript = 'anh muốn em';
  voice.recognition.start = () => {
    throw Error('restart failed');
  };
  voice.recognition.onend();
  await voice._sttDelivery;
  assert.deepEqual(sent, []);
  assert.equal(voice._committed, 'anh muốn em');
  assert.ok(errors.length);
});

async function runAll() {
  let failedCount = 0;
  for (const [title, body] of cases) {
    try {
      await body();
      console.log('ok', title);
    } catch (error) {
      failedCount += 1;
      console.error('FAIL', title, error.message);
    }
  }
  if (failedCount) process.exitCode = 1;
}
runAll();
