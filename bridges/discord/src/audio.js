// PCM helpers. Discord voice is 48 kHz stereo; the agent bridge speaks 48 kHz mono,
// so the only conversion here is channel count, plus mixing several speakers into one.

export const RATE = 48000;
export const FRAME_MS = 20;
export const FRAME_SAMPLES = (RATE * FRAME_MS) / 1000; // 960
export const MONO_FRAME_BYTES = FRAME_SAMPLES * 2; // 16-bit samples

export function stereoToMono(stereo) {
  const samples = Math.floor(stereo.length / 4);
  const mono = Buffer.allocUnsafe(samples * 2);
  for (let i = 0; i < samples; i++) {
    mono.writeInt16LE((stereo.readInt16LE(i * 4) + stereo.readInt16LE(i * 4 + 2)) >> 1, i * 2);
  }
  return mono;
}

export function monoToStereo(mono) {
  const samples = Math.floor(mono.length / 2);
  const stereo = Buffer.allocUnsafe(samples * 4);
  for (let i = 0; i < samples; i++) {
    const s = mono.readInt16LE(i * 2);
    stereo.writeInt16LE(s, i * 4);
    stereo.writeInt16LE(s, i * 4 + 2);
  }
  return stereo;
}

// One 20 ms mono frame per tick, summed across everyone currently speaking.
// Each speaker's queue is capped so a stalled timer can't build up delay.
export class Mixer {
  constructor(maxBufferedMs = 200) {
    this.queues = new Map();
    this.maxBytes = (MONO_FRAME_BYTES * maxBufferedMs) / FRAME_MS;
  }

  push(speakerId, monoPcm) {
    const queued = this.queues.get(speakerId);
    let next = queued ? Buffer.concat([queued, monoPcm]) : monoPcm;
    if (next.length > this.maxBytes) next = next.subarray(next.length - this.maxBytes);
    this.queues.set(speakerId, next);
  }

  remove(speakerId) {
    this.queues.delete(speakerId);
  }

  nextFrame() {
    const sum = new Int32Array(FRAME_SAMPLES);
    for (const [id, queued] of this.queues) {
      const take = Math.min(queued.length, MONO_FRAME_BYTES) & ~1;
      for (let i = 0; i < take / 2; i++) sum[i] += queued.readInt16LE(i * 2);
      if (take >= queued.length) this.queues.delete(id);
      else this.queues.set(id, queued.subarray(take));
    }
    const frame = Buffer.allocUnsafe(MONO_FRAME_BYTES);
    for (let i = 0; i < FRAME_SAMPLES; i++) {
      frame.writeInt16LE(Math.max(-32768, Math.min(32767, sum[i])), i * 2);
    }
    return frame;
  }
}
