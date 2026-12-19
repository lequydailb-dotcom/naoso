// The WebRTC branch of ChatGPT Live inside voice-live.js (voice-call-spec section 3.4).
// What is pinned down here: the client waits for "ready" before picking a path; with the webrtc
// transport it streams NO PCM and instead opens a peer connection with an oai-events channel,
// sends an offer and applies the answer. onReady fires only AFTER that handshake, because a line
// Naota sends earlier has no session to land in. An error while waiting for the answer is
// reported exactly once, muting turns the track off, tool_result frames reach onToolResult, and
// the older PCM path behaves as before.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const cases = [];
const test = (name, body) => cases.push([name, body]);
const wait = (ms = 0) => new Promise((done) => setTimeout(done, ms));

const CALLBACK_NAMES = ['onReady', 'onStarted', 'onError', 'onClosed', 'onToolResult', 'onStopped'];

// A socket the test drives by hand: it opens on the next tick and pushes server frames on demand.
function makeSocketClass(record) {
  class StubSocket {
    constructor(url) {
      this.url = url;
      this.readyState = 0;
      StubSocket.last = this;
      setTimeout(() => {
        this.readyState = 1;
        if (this.onopen) this.onopen();
      }, 0);
    }
    send(raw) {
      record.sent.push(JSON.parse(raw));
    }
    close() {
      this.readyState = 3;
    }
    serverSend(frame) {
      if (this.onmessage) this.onmessage({ data: JSON.stringify(frame) });
    }
  }
  StubSocket.OPEN = 1;
  return StubSocket;
}

function makePeerClass(record) {
  return class StubPeer {
    constructor() {
      this.connectionState = 'new';
      this.iceGatheringState = 'complete';
      this.closed = false;
      this.track = null;
      record.peers.push(this);
    }
    addTransceiver(kind, init) {
      this.kind = kind;
      this.direction = init.direction;
      const peer = this;
      const replaceTrack = async (next) => {
        peer.track = next;
      };
      return { sender: { replaceTrack } };
    }
    createDataChannel(label) {
      record.channels.push(label);
      return {};
    }
    async createOffer() {
      return { type: 'offer', sdp: 'v=0 offer' };
    }
    async setLocalDescription(desc) {
      this.localDescription = desc;
    }
    async setRemoteDescription(desc) {
      this.remoteDescription = desc;
    }
    close() {
      this.closed = true;
    }
  };
}

function makeAudioContextClass(record) {
  const node = () => ({ connect() {}, disconnect() {} });
  return class StubAudioContext {
    constructor() {
      this.sampleRate = 16000;
      this.currentTime = 0;
      this.destination = {};
    }
    resume() {
      return Promise.resolve();
    }
    close() {
      return Promise.resolve();
    }
    createMediaStreamSource() {
      return node();
    }
    createScriptProcessor() {
      record.scriptProcessors++;
      return node();
    }
    createAnalyser() {
      return { fftSize: 512, getFloatTimeDomainData() {}, connect() {} };
    }
    createBuffer() {
      return { getChannelData: () => ({ set() {} }), duration: 0 };
    }
  };
}

// Loads a fresh copy of voice-live.js in its own sandbox so every case starts clean.
function loadVoiceLive() {
  const record = { sent: [], peers: [], scriptProcessors: 0, channels: [] };
  const micTrack = { enabled: true, stop() {} };
  const micStream = { getTracks: () => [micTrack], getAudioTracks: () => [micTrack] };
  const Socket = makeSocketClass(record);
  const pageWindow = {
    AudioContext: makeAudioContextClass(record),
    location: { host: 'x', protocol: 'http:' },
  };
  const sandbox = {
    window: pageWindow,
    WebSocket: Socket,
    RTCPeerConnection: makePeerClass(record),
    MediaStream: function () {},
    Audio: function () {
      this.play = () => Promise.resolve();
      this.pause = () => {};
    },
    navigator: { mediaDevices: { getUserMedia: async () => micStream } },
    location: pageWindow.location,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    Float32Array,
    Int16Array,
    Promise,
    JSON,
    Math,
    Date,
    Array,
    String,
    console,
  };
  vm.runInNewContext(fs.readFileSync('dashboard/voice-live.js', 'utf8'), sandbox);
  return { voice: pageWindow.NaotaVoiceLive, socket: () => Socket.last, record, micTrack };
}

// Callbacks that just note down every call in order.
function recordCallbacks() {
  const calls = [];
  const callbacks = {};
  for (const name of CALLBACK_NAMES) callbacks[name] = (...args) => calls.push([name, ...args]);
  const fired = (name) => calls.some((entry) => entry[0] === name);
  return { callbacks, calls, fired };
}

// Starts a call, lets the socket open, then sends the server's "ready" frame. The pending start
// promise comes back wrapped, because returning it bare from an async function would make the
// caller wait for the whole handshake.
async function startAndReady(env, callbacks, readyFrame) {
  const callStarted = env.voice.start(callbacks);
  await wait(5);
  env.socket().serverSend(readyFrame);
  return { callStarted };
}

test('webrtc: offer goes out after ready with an oai-events channel, and ready is only reported once the answer lands', async () => {
  const env = loadVoiceLive();
  const { voice, record, micTrack } = env;
  const { callbacks, calls, fired } = recordCallbacks();
  const { callStarted } = await startAndReady(env, callbacks, {
    type: 'ready',
    provider: 'chatgpt',
    transport: 'webrtc',
    session_id: 's1',
  });
  await wait(5);

  const offer = record.sent.find((frame) => frame.type === 'webrtc_offer');
  assert.ok(offer, 'an offer was sent');
  assert.equal(offer.sdp, 'v=0 offer');
  assert.deepEqual(record.channels, ['oai-events']);
  assert.equal(record.peers.length, 1);
  const peer = record.peers[0];
  assert.equal(peer.track, micTrack, 'mic track goes to the peer connection');
  assert.equal(record.scriptProcessors, 0, 'no PCM capture on the WebRTC path');
  assert.ok(!fired('onReady'), 'ready withheld until the handshake finishes');

  env.socket().serverSend({ type: 'webrtc_answer', sdp: 'v=0 answer' });
  assert.equal(await callStarted, true);
  assert.equal(peer.remoteDescription.sdp, 'v=0 answer');
  const callOrder = calls.map((entry) => entry[0]);
  assert.ok(callOrder.indexOf('onStarted') < callOrder.indexOf('onReady'));
  assert.equal(voice.transport(), 'webrtc');
  assert.equal(JSON.stringify(voice.progress()), JSON.stringify({ played: 1, total: 1 }));

  voice.setMuted(true);
  assert.equal(micTrack.enabled, false, 'mute disables the mic track');
  voice.setMuted(false);
  assert.equal(micTrack.enabled, true);

  const report = '## Doanh thu\n12 triệu';
  env.socket().serverSend({ type: 'tool_result', name: 'ask_naota', text: report });
  assert.deepEqual(
    calls.find((entry) => entry[0] === 'onToolResult'),
    ['onToolResult', 'ask_naota', report],
  );

  voice.stop();
  assert.equal(peer.closed, true, 'stop closes the peer connection');
  assert.equal(voice.transport(), 'pcm');
});

test('webrtc: a server error before the answer is reported a single time and the call closes', async () => {
  const env = loadVoiceLive();
  const { callbacks, calls, fired } = recordCallbacks();
  const { callStarted } = await startAndReady(env, callbacks, {
    type: 'ready',
    transport: 'webrtc',
  });
  await wait(5);
  env.socket().serverSend({
    type: 'error',
    message: 'ChatGPT Live không mở được: thread does not support realtime',
  });
  assert.equal(await callStarted, false);
  const errorCalls = calls.filter((entry) => entry[0] === 'onError');
  assert.equal(errorCalls.length, 1, 'exactly one error');
  assert.match(errorCalls[0][1], /ChatGPT Live/);
  assert.ok(fired('onClosed'));
});

test('pcm providers stay on the old path: a ScriptProcessor, no peer, ready passed straight on', async () => {
  const env = loadVoiceLive();
  const { callbacks, fired } = recordCallbacks();
  const { callStarted } = await startAndReady(env, callbacks, {
    type: 'ready',
    provider: 'gemini',
    transport: 'pcm',
  });
  assert.equal(await callStarted, true);
  assert.equal(env.record.scriptProcessors, 1);
  assert.equal(env.record.peers.length, 0);
  assert.ok(fired('onReady'));
  assert.equal(env.voice.transport(), 'pcm');
  env.voice.stop();
});

// Early connect while the owner is still saying the wake phrase: the handshake completes WITHOUT
// the mic, because the browser's listener still owns it and a phone gives the mic to one side
// only. The mic is plugged in afterwards through attachMic.
test('webrtc deferMic: the handshake runs micless and attachMic plugs the mic into that same peer', async () => {
  const env = loadVoiceLive();
  const { voice, record, micTrack } = env;
  const { callbacks, fired } = recordCallbacks();
  const { callStarted } = await startAndReady(env, Object.assign(callbacks, { deferMic: true }), {
    type: 'ready',
    provider: 'chatgpt',
    transport: 'webrtc',
  });
  await wait(5);
  assert.equal(record.peers.length, 1);
  assert.equal(record.peers[0].track, null, 'no mic track during the early handshake');
  assert.equal(voice.hasMic(), false);

  env.socket().serverSend({ type: 'webrtc_answer', sdp: 'v=0 answer' });
  assert.equal(await callStarted, true);
  assert.ok(fired('onReady'), 'the call is ready before the mic joins');

  assert.equal(await voice.attachMic(), true);
  assert.equal(record.peers[0].track, micTrack, 'mic joins the existing peer, no second handshake');
  assert.equal(record.peers.length, 1);
  assert.equal(voice.hasMic(), true);
  assert.equal(await voice.attachMic(), true, 'attaching again changes nothing');
  voice.setMuted(true);
  assert.equal(micTrack.enabled, false, 'mute still works after a late attach');
  voice.stop();
});

test('pcm deferMic: ready arrives with no capture, and attachMic is what starts the ScriptProcessor', async () => {
  const env = loadVoiceLive();
  const { callbacks } = recordCallbacks();
  const { callStarted } = await startAndReady(env, Object.assign(callbacks, { deferMic: true }), {
    type: 'ready',
    provider: 'gemini',
    transport: 'pcm',
  });
  assert.equal(await callStarted, true);
  assert.equal(env.record.scriptProcessors, 0, 'no capture before attachMic');
  assert.equal(await env.voice.attachMic(), true);
  assert.equal(env.record.scriptProcessors, 1);
  env.voice.stop();
});

async function runAll() {
  let failedCount = 0;
  for (const [name, body] of cases) {
    try {
      await body();
      console.log('ok', name);
    } catch (error) {
      failedCount++;
      console.error('FAIL', name, error.message);
    }
  }
  if (failedCount) {
    process.exitCode = 1;
    return;
  }
  console.log('OK - voice-live WebRTC');
}
runAll();
