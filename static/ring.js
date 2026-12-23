// Takes the ringing tone out of the call sound, and lets everything else through.
// North American ringing is two steady notes, 440 and 480 Hz. A voice is spread over many more.
// Sound is held for a moment, so when a voice is noticed it plays from its very beginning.
const HOLD = 45, WINDOW = 15, SURE = 14, LOUD = 0.004;       // in blocks of 128 samples: 120, 40 and 37 ms at 48 kHz
function filter(type, f, q) {
  const w = 2 * Math.PI * f / sampleRate, a = Math.sin(w) / (2 * q), c = Math.cos(w), n = 1 + a;
  const b = type === 'band' ? [a, 0, -a] : [(1 + c) / 2, -(1 + c), (1 + c) / 2];
  let x1 = 0, x2 = 0, y1 = 0, y2 = 0;
  return x => { const y = (b[0] * x + b[1] * x1 + b[2] * x2 + 2 * c * y1 - (1 - a) * y2) / n; x2 = x1; x1 = x; y2 = y1; y1 = y; return y; };
}
registerProcessor('ring-gate', class extends AudioWorkletProcessor {
  constructor() {
    super();
    this.high = filter('high', 120, 0.7); this.band = filter('band', 460, 2.2);
    this.held = []; this.all = []; this.tone = []; this.other = 0; this.open = false; this.last = 0; this.answered = 0; this.n = 0; this.told = false;
    this.port.onmessage = () => { this.answered = this.answered || this.n; };
  }
  process([input], [output]) {
    const x = input[0] || new Float32Array(128), out = output[0]; this.n++;
    let all = 0, tone = 0;
    for (const v of x) { const h = this.high(v), b = this.band(h); all += h * h; tone += b * b; }
    this.all.push(all); this.tone.push(tone); if (this.all.length > WINDOW) { this.all.shift(); this.tone.shift(); }
    const sum = a => a.reduce((s, v) => s + v, 0), total = sum(this.all), level = Math.sqrt(total / (this.all.length * 128));
    const voice = level > LOUD && sum(this.tone) < total * 0.72;
    this.other = voice ? this.other + 1 : 0;
    this.held.push([Float32Array.from(x), all]);
    if (this.other >= SURE) { this.open = true; this.last = this.n; }
    else if (this.open && !this.answered && this.n - this.last > 560) this.open = false;      // 1.5 s without a voice, and nobody picked up: a click on the line
    if (this.answered && !this.open && this.n - this.answered > 110) { this.open = true; this.held.length = 1; }
    if (this.open) {
      if (this.answered) while (this.held.length > 1 && this.held[0][1] / 128 < LOUD * LOUD) this.held.shift();     // catch up during pauses
      out.set(this.held.shift()[0]);
      if (this.answered && !this.held.length && !this.told) { this.told = true; this.port.postMessage('done'); }
    } else while (this.held.length > HOLD) this.held.shift();
    return true;
  }
});
