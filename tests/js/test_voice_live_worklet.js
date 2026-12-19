// Live microphone capture through an AudioWorklet (dashboard/voice-live-worklet.js), with no real audio.
//
//     node tests/js/test_voice_live_worklet.js
//
// What this pins down: the pure helpers turn float samples into 16 kHz PCM16 with the usual block size,
// and voice-live.js records through the worklet when the browser offers one and the module loads. It
// falls back to ScriptProcessorNode when there is no worklet (older Safari) or when addModule rejects
// (for example a proxy that blocks the file).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const workletHelpers = require('../../dashboard/voice-live-worklet.js');

const voiceLiveJs = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'voice-live.js'),
  'utf8',
);
const wait = (ms = 0) => new Promise((resolve) => setTimeout(resolve, ms));

const cases = [];
const test = (label, body) => cases.push({ label, body });

// ---------- pure conversion ----------
test('downsample 48 kHz -> 16 kHz keeps every third sample', () => {
  const samples = new Float32Array([0, 1, 2, 3, 4, 5, 6, 7, 8]);
  assert.deepEqual(Array.from(workletHelpers.downsample(samples, 48000, 16000)), [0, 3, 6]);
  assert.equal(workletHelpers.downsample(samples, 16000, 16000), samples);
});

test('toPcm16 clamps and scales', () => {
  const pcm = workletHelpers.toPcm16(new Float32Array([0, 1, -1, 2, -2, 0.5]));
  assert.deepEqual(Array.from(pcm), [0, 32767, -32768, 32767, -32768, 16383]);
  assert.equal(workletHelpers.BLOCK, 4096);
  assert.equal(workletHelpers.RATE, 16000);
});

// ---------- fake browser around voice-live.js ----------
function makeSocketClass(record) {
  class FakeSocket {
    constructor(url) {
      this.url = url;
      this.readyState = 0;
      FakeSocket.last = this;
      setTimeout(() => {
        this.readyState = 1;
        if (this.onopen) this.onopen();
      }, 0);
    }
    send(payload) {
      record.sent.push(payload);
    }
    close() {
      this.readyState = 3;
    }
    // Test hook: deliver a JSON message as if the server had sent it.
    serverSend(message) {
      if (this.onmessage) this.onmessage({ data: JSON.stringify(message) });
    }
  }
  FakeSocket.OPEN = 1;
  return FakeSocket;
}

function makeAudioContextClass(record, hasWorklet, moduleRejects) {
  return class FakeAudioContext {
    constructor() {
      this.sampleRate = 16000;
      this.currentTime = 0;
      this.destination = {};
      if (!hasWorklet) return;
      this.audioWorklet = {
        addModule: async (url) => {
          record.modules.push(url);
          if (moduleRejects) throw new Error('blocked');
        },
      };
    }
    resume() {
      return Promise.resolve();
    }
    close() {
      return Promise.resolve();
    }
    createMediaStreamSource() {
      return {
        connect(target) {
          this.to = target;
        },
        disconnect() {},
      };
    }
    createScriptProcessor() {
      record.scriptProcessors++;
      return { connect() {}, disconnect() {} };
    }
    createBuffer() {
      return { duration: 0, getChannelData: () => ({ set() {} }) };
    }
  };
}

function makeWorkletNodeClass(record) {
  return class FakeWorkletNode {
    constructor(_context, name, options) {
      this.name = name;
      this.opts = options;
      this.posted = [];
      this.port = { onmessage: null, postMessage: (message) => this.posted.push(message) };
      record.workletNodes.push(this);
    }
    disconnect() {
      this.disconnected = true;
    }
  };
}

function loadVoiceLive({ worklet, addModuleFails = false }) {
  const record = { scriptProcessors: 0, workletNodes: [], modules: [], sent: [] };
  const Socket = makeSocketClass(record);
  const micTrack = { enabled: true, stop() {} };
  const micStream = { getTracks: () => [micTrack], getAudioTracks: () => [micTrack] };

  const fakeWindow = {
    AudioContext: makeAudioContextClass(record, worklet, addModuleFails),
    location: { protocol: 'http:', host: 'x' },
  };
  if (worklet) fakeWindow.AudioWorkletNode = makeWorkletNodeClass(record);

  // The page script runs in a fresh context, so the timers and built-ins it uses are handed in.
  const timers = { setTimeout, clearTimeout, setInterval, clearInterval };
  const builtins = {
    Float32Array,
    Int16Array,
    ArrayBuffer,
    Promise,
    JSON,
    Math,
    Date,
    Array,
    String,
  };
  vm.runInNewContext(voiceLiveJs, {
    ...timers,
    ...builtins,
    console,
    window: fakeWindow,
    location: fakeWindow.location,
    WebSocket: Socket,
    navigator: { mediaDevices: { getUserMedia: async () => micStream } },
  });
  return { live: fakeWindow.NaotaVoiceLive, Socket, record };
}

// Start a session and answer with a PCM "ready" message once the socket is open.
async function startPcmSession(harness) {
  const started = harness.live.start({});
  await wait(5);
  harness.Socket.last.serverSend({
    type: 'ready',
    provider: 'gemini',
    transport: 'pcm',
    session_id: 's1',
  });
  return started;
}

// ---------- capture path ----------
test('worklet available: capture runs on the worklet and its frames go to the socket', async () => {
  const harness = loadVoiceLive({ worklet: true });
  const { record } = harness;
  assert.equal(await startPcmSession(harness), true);
  assert.equal(record.scriptProcessors, 0);
  assert.equal(record.workletNodes.length, 1);

  const micNode = record.workletNodes[0];
  assert.equal(micNode.name, 'naota-mic');
  assert.ok(record.modules[0].startsWith('/static/voice-live-worklet.js'));

  const pcmFrame = new Int16Array([1, 2, 3]).buffer;
  micNode.port.onmessage({ data: pcmFrame });
  assert.ok(record.sent.includes(pcmFrame), 'the PCM frame is sent as is');

  harness.live.stop();
  assert.ok(
    micNode.posted.includes('stop') && micNode.disconnected,
    'stop tells the processor to end',
  );
});

test('no AudioWorklet: falls back to ScriptProcessorNode', async () => {
  const harness = loadVoiceLive({ worklet: false });
  assert.equal(await startPcmSession(harness), true);
  assert.equal(harness.record.scriptProcessors, 1);
  harness.live.stop();
});

test('worklet module fails to load: falls back to ScriptProcessorNode', async () => {
  const harness = loadVoiceLive({ worklet: true, addModuleFails: true });
  assert.equal(await startPcmSession(harness), true);
  assert.equal(harness.record.workletNodes.length, 0);
  assert.equal(harness.record.scriptProcessors, 1);
  harness.live.stop();
});

(async () => {
  let failures = 0;
  for (const { label, body } of cases) {
    try {
      await body();
      console.log('ok   ' + label);
    } catch (error) {
      failures++;
      console.log('FAIL ' + label + '\n  ' + ((error && error.stack) || error));
    }
  }
  if (failures) {
    console.log(`\nFAIL: ${failures}`);
    process.exit(1);
  }
  console.log('\nOK - voice-live worklet');
})();
