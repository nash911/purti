// Turns microphone audio into 16 kHz, 16-bit mono PCM in 20 ms packets.
const TARGET_RATE = 16000;
const PACKET_SAMPLES = 320;

class MicrophoneProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.ratio = sampleRate / TARGET_RATE;
    this.sum = 0;
    this.count = 0;
    this.position = 0;
    this.packet = new Int16Array(PACKET_SAMPLES);
    this.filled = 0;
  }

  process([input]) {
    const samples = input[0];
    if (!samples) return true;
    for (const sample of samples) {
      // Averaging the samples in each step also filters out most aliasing.
      this.sum += sample;
      this.count += 1;
      this.position += 1;
      if (this.position >= this.ratio) {
        this.position -= this.ratio;
        this.add(this.sum / this.count);
        this.sum = 0;
        this.count = 0;
      }
    }
    return true;
  }

  add(sample) {
    this.packet[this.filled++] = Math.max(-1, Math.min(1, sample)) * 0x7fff;
    if (this.filled === PACKET_SAMPLES) {
      this.port.postMessage(this.packet.buffer, [this.packet.buffer]);
      this.packet = new Int16Array(PACKET_SAMPLES);
      this.filled = 0;
    }
  }
}

registerProcessor("microphone", MicrophoneProcessor);
