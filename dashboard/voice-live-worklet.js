/* Microphone capture for API-key Live calls, running inside an AudioWorklet.

   The audio thread keeps capturing even while the page is busy rendering a long chat or a
   large table; the old ScriptProcessorNode on the main thread dropped samples in those moments.
   Every 4096 captured frames the processor posts one buffer of 16 kHz mono PCM16.

   The file has two hosts: AudioWorklet.addModule registers the processor, and node tests read
   the pure helpers from module.exports. Each host lacks the other's globals, hence the guards. */
const CAPTURE_FRAMES = 4096;
const TARGET_RATE = 16000;

// Pick every n-th sample (nearest neighbour), the same reduction the main thread used to do.
function resampleNearest(samples, inputRate, outputRate) {
	if (inputRate === outputRate) return samples;
	const step = inputRate / outputRate;
	const length = Math.floor(samples.length / step);
	return Float32Array.from({ length }, (_, index) => samples[Math.floor(index * step)]);
}

// Clamp to [-1, 1] and scale; storing into the typed array truncates toward zero.
const clampUnit = (sample) => Math.min(1, Math.max(-1, sample));
const floatToInt16 = (samples) =>
	Int16Array.from(samples, (sample) => {
		const level = clampUnit(sample);
		return level * (level < 0 ? 0x8000 : 0x7fff);
	});

const CaptureProcessor =
	typeof AudioWorkletProcessor === 'function'
		? class extends AudioWorkletProcessor {
				constructor() {
					super();
					this.pending = new Float32Array(CAPTURE_FRAMES);
					this.filled = 0;
					this.running = true;
					this.port.onmessage = (event) => {
						if (event.data === 'stop') this.running = false;
					};
				}

				process(inputs) {
					const channel = inputs[0] ? inputs[0][0] : undefined;
					(channel || []).forEach((sample) => {
						this.pending[this.filled++] = sample;
						if (this.filled < CAPTURE_FRAMES) return;
						// `sampleRate` belongs to the AudioWorkletGlobalScope (the context's rate).
						const chunk = floatToInt16(resampleNearest(this.pending, sampleRate, TARGET_RATE));
						this.port.postMessage(chunk.buffer, [chunk.buffer]);
						this.pending = new Float32Array(CAPTURE_FRAMES);
						this.filled = 0;
					});
					return this.running;
				}
			}
		: null;

if (typeof registerProcessor === 'function') registerProcessor('naota-mic', CaptureProcessor);

const helpers = {
	downsample: resampleNearest,
	toPcm16: floatToInt16,
	BLOCK: CAPTURE_FRAMES,
	RATE: TARGET_RATE,
};
if (typeof module !== 'undefined' && module.exports) module.exports = helpers;
