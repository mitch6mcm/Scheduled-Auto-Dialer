// Sits in the call sound while a lead's phone rings. It can take the ringing out, and it can hold a voice back for a
// moment (until the music is off and the ding has played) and then play it from its very beginning.
// North American ringing is two steady notes, 440 and 480 Hz. A voice is spread over many more.
const HOLD = 45, WINDOW = 15, SURE = 14, LOUD = 0.004;       // in blocks of 128 samples: 120, 40 and 37 ms at 48 kHz
const SEC = Math.round(sampleRate / 128), KEEP = HOLD * 128;
function filter(type, f, q) {
  const w = 2 * Math.PI * f / sampleRate, a = Math.sin(w) / (2 * q), c = Math.cos(w), n = 1 + a;
  const b = type === 'band' ? [a, 0, -a] : [(1 + c) / 2, -(1 + c), (1 + c) / 2];
  let x1 = 0, x2 = 0, y1 = 0, y2 = 0;
  return x => { const y = (b[0] * x + b[1] * x1 + b[2] * x2 + 2 * c * y1 - (1 - a) * y2) / n; x2 = x1; x1 = x; y2 = y1; y1 = y; return y; };
}
registerProcessor('ring-gate', class extends AudioWorkletProcessor {
  constructor(o) {
    super();
    const s = o?.processorOptions || {}; this.ring = !!s.ring; this.wait = !!s.wait;    // ring: leave the ringing in. wait: hold voices until told
    this.high = filter('high', 120, 0.7); this.band = filter('band', 460, 2.2);
    this.all = []; this.tone = []; this.other = 0; this.n = 0; this.last = 0;
    this.buf = new Float32Array(sampleRate * 8); this.a = 0; this.b = 0; this.since = 0; this.out = 0;      // sound not played yet: from a to b
    this.voice = false; this.heldFrom = 0; this.answered = 0; this.holding = 0; this.told = false;
    this.port.onmessage = ({ data }) => {
      if (data === 'hold' && !this.answered) this.holding = this.holding || this.n;
      if (data === 'answered' && !this.answered) { this.answered = this.n; if (this.holding && this.n - this.holding > SEC * 0.3) this.answered -= Math.ceil(SEC * 0.3); this.holding = 0; }
    };
  }
  add(x) {
    if (this.b + 128 > this.buf.length) { this.buf.copyWithin(0, this.a, this.b); this.b -= this.a; this.a = 0; }
    if (this.b + 128 > this.buf.length) { this.buf.copyWithin(0, 128, this.b); this.b -= 128; }
    this.buf.set(x, this.b); this.b += 128;
  }
  energy(i, n) { let e = 0; for (let k = 0; k < n; k++) e += this.buf[i + k] ** 2; return e / n; }
  catchUp() {      // live again bit by bit: leave out silence, and now and then one repeat of the voice's own wave
    if ((this.out += 128) < sampleRate / 4) return;             // the first word plays exactly as it was said
    while (this.b - this.a > 1536 && this.energy(this.a, 1536) < LOUD * LOUD) this.a += 128;
    if (this.b - this.a <= 1536 && this.energy(this.a, this.b - this.a) < LOUD * LOUD) this.a = Math.max(this.a, this.b - 128);
    if (this.b - this.a < 1700 || (this.since += 128) < 1536) return;
    this.since = 0;
    const p = this.buf, a = this.a, N = 480; let best = -1, lag = 0;
    for (let l = 140; l <= 620; l += 4) {
      let s = 0, e = 1e-9, f = 1e-9; for (let k = 0; k < N; k += 4) { const u = p[a + k], v = p[a + k + l]; s += u * v; e += u * u; f += v * v; }
      const c = s / Math.sqrt(e * f); if (c > best) { best = c; lag = l; }
    }
    for (let k = 0; k < lag; k++) { const w = k / lag; p[a + lag + k] = p[a + k] * (1 - w) + p[a + lag + k] * w; }
    this.a += lag;
  }
  process([input], [output]) {
    const x = input[0] || new Float32Array(128), out = output[0]; this.n++;
    let all = 0, tone = 0;
    for (const v of x) { const h = this.high(v), b = this.band(h); all += h * h; tone += b * b; }
    this.all.push(all); this.tone.push(tone); if (this.all.length > WINDOW) { this.all.shift(); this.tone.shift(); }
    const sum = a => a.reduce((s, v) => s + v, 0), total = sum(this.all), level = Math.sqrt(total / (this.all.length * 128));
    this.other = level > LOUD && sum(this.tone) < total * 0.72 ? this.other + 1 : 0;
    this.add(x);
    if (this.other >= SURE) { if (!this.voice) this.heldFrom = this.n; this.voice = true; this.last = this.n; }
    else if (this.voice && !this.answered && !this.holding && this.n - this.last > SEC * 1.5) this.voice = false;     // a click on the line
    if (this.answered && !this.voice && this.n - this.answered > SEC * 0.3) { this.voice = true; this.a = this.b - 128; }
    const held = this.holding || (this.voice && this.wait && !this.answered && this.n - this.heldFrom < SEC * 1.3);    // 1.3 s without a pickup: a recorded message, so play it
    if (this.voice && !held) {
      if (this.answered) this.catchUp();
      if (this.b > this.a) { const m = Math.min(128, this.b - this.a); out.set(this.buf.subarray(this.a, this.a + m)); this.a += m; }
      if (this.answered && this.b === this.a && !this.told) { this.told = true; this.port.postMessage('done'); }
    } else if (!this.voice) {
      if (this.ring && !this.holding && !this.answered && this.b - this.a >= KEEP) { out.set(this.buf.subarray(this.a, this.a + 128)); this.a += 128; }
      if (this.b - this.a > KEEP) this.a = this.b - KEEP;
    }
    return true;
  }
});
