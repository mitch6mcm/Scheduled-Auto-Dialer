// Everything is on one page, so moving between sections never drops the call.
const $ = i => document.getElementById(i), onPage = (type, f) => [$('dash'), $('newcamp')].forEach(x => x.addEventListener(type, f)), hasHeadset = !!$('audio');
let device, ready = false, wanted = false, connecting = false, call = null, lock = null, lastState = '', needClick = false;

// Each tab shows one part of the page. Nothing reloads, so the call and half-filled forms survive switching.
function screen() {
  const views = [...document.querySelectorAll('[data-view]')], want = { contacts: 'leads', schedule: 'campaigns', calls: 'inbox', callbacks: 'inbox', accountability: 'settings', mobile: 'settings', headset: 'settings', audio: 'settings', payments: 'settings' }[location.hash.slice(1)] || location.hash.slice(1);   // old links still work
  const tab = views.some(v => v.dataset.view === want) ? want : 'campaigns';
  for (const v of views) v.hidden = v.dataset.view !== tab;
  for (const a of document.querySelectorAll('nav a')) {
    if (a.dataset.tab === ({ numbers: 'settings', changes: 'opportunities' }[tab] || tab)) { a.setAttribute('aria-current', 'page'); a.scrollIntoView({ block: 'nearest', inline: 'nearest' }); } else a.removeAttribute('aria-current');
  }
  if (tab === 'leads') loadContacts(); else if (tab === 'reports') { loadReport(); fill('gsbox', '/google/status'); } else if (tab === 'settings') { fill('musicbox', '/music/status'); fill('paybox', '/payments/status'); if ($('custbox')) fill('custbox', '/customers'); loadGoals(); } else if (tab === 'numbers') loadNumbers(); else if (tab === 'inbox') refreshLive(); else if (tab === 'opportunities') loadOpps(); else if (tab === 'changes') loadChanges(); else if (tab === 'calendar') loadCal(); else if (tab === 'campaigns') { refreshLive(); if (hasHeadset) refreshState(); }
}
// The logo refreshes the page and opens Campaigns. On a session it only opens Campaigns, because a refresh would hang up the call.
$('home').addEventListener('click', e => { if (call || guests.length) { e.preventDefault(); location.hash = 'campaigns'; } });
addEventListener('hashchange', () => {
  document.querySelectorAll('.note').forEach(n => n.remove()); $('oops').hidden = true;   // old messages do not follow you
  screen(); scrollTo(0, 0);
  if (['#mobile', '#accountability'].includes(location.hash)) $('mobile')?.scrollIntoView();
  if (location.hash === '#payments') $('payments').scrollIntoView();
});

// ----- headset -----
function banner() {   // read out by screen readers beside Settings
  if (!hasHeadset) return;
  const t = ready ? 'connected' : needClick ? 'needs one click' : connecting ? 'connecting' : 'not connected';
  $('dott').textContent = 'audio ' + t;
}
const saved = (k, v) => { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) { return null; } };
// Browsers can block sound on a page nobody has clicked yet. Never report ready until calls can really be heard.
async function canPlaySound() {
  const v = new DataView(new ArrayBuffer(844)), s = (o, t) => [...t].forEach((c, i) => v.setUint8(o + i, c.charCodeAt(0)));
  s(0, 'RIFF'); v.setUint32(4, 836, true); s(8, 'WAVEfmt '); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, 8000, true); v.setUint32(28, 16000, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true); s(36, 'data'); v.setUint32(40, 800, true);
  try { await new Audio(URL.createObjectURL(new Blob([v], { type: 'audio/wav' }))).play(); return true; } catch (e) { return e.name !== 'NotAllowedError'; }
}
async function waitForClick() {
  while (!(await canPlaySound())) {
    needClick = true; $('go').disabled = false;
    show(false, 'One click needed', 'Click anywhere on this page so your browser lets you hear calls.');
    await new Promise(r => document.addEventListener('click', r, { once: true, capture: true }));
  }
  needClick = false;
}
async function autoConnect() {   // on opening the page, if the microphone was already allowed and nobody chose Disconnect
  if (saved('auto') === 'off' || ready || connecting) return;
  try { if ((await navigator.permissions.query({ name: 'microphone' })).state !== 'granted') return; } catch (e) { return; }
  await connect();
  if (!wanted) setTimeout(autoConnect, 15000);
}
async function disconnect() {
  saved('auto', 'off'); wanted = false; ready = false;
  try { await device.unregister(); } catch (e) {}
  $('go').hidden = false; $('go').disabled = false; $('off').hidden = true;
  show(false, 'Disconnected', 'Sessions will not use this computer until you connect again.'); refreshState();
}
function show(ok, title, text) {
  $('conn').className = 'status ' + (ok ? 'on' : 'warn');
  $('ct').textContent = title; $('cp').textContent = text || '';
  banner();
}
const idle = () => ready ? show(true, 'Ready', 'Leave this page open. Dialing starts by itself at the scheduled time.')
                         : show(false, 'Connection lost', 'Reconnecting by itself.');
async function token() {
  const r = await fetch('/headset/token', { cache: 'no-store' }), j = await r.json().catch(() => ({}));
  if (!r.ok) throw Error(j.error || 'The server did not respond.');
  return j.token;
}
async function awake() {
  try { if (wanted && !document.hidden && (!lock || lock.released)) lock = await navigator.wakeLock.request('screen'); } catch (e) {}
}

// ----- microphone and speaker choice, remembered in this browser -----
const pick = k => { try { return localStorage.getItem(k) || 'default'; } catch (e) { return 'default'; } };
const canPickSpeaker = 'setSinkId' in HTMLMediaElement.prototype;
async function fillDevices() {
  const all = (await navigator.mediaDevices.enumerateDevices()).filter(d => d.deviceId && d.label);
  if (!all.length) {        // the browser hides device names until the microphone is allowed: show the saved choice meanwhile
    for (const id of ['mic', 'spk']) if (pick(id) !== 'default') {
      $(id).replaceChildren(new Option('System default', 'default'), new Option(pick(id + '-name'), pick(id)));
      $(id).value = pick(id);
    }
    return false;
  }
  const missing = [];
  for (const [id, kind] of [['mic', 'audioinput'], ['spk', 'audiooutput']]) {
    const list = all.filter(d => d.kind === kind && d.deviceId !== 'default');
    $(id).replaceChildren(new Option('System default', 'default'), ...list.map(d => new Option(d.label, d.deviceId)));
    // browsers can hand out new ids, so match by name as well; unplugged devices fall back to the default
    const d = pick(id) !== 'default' && (list.find(d => d.deviceId === pick(id)) || list.find(d => d.label === pick(id + '-name')));
    $(id).value = d ? d.deviceId : 'default';
    if (!d && pick(id) !== 'default') missing.push(pick(id + '-name'));
  }
  if (missing.length) $('amsg').textContent = `Not plugged in: ${[...new Set(missing)].join(' and ')}. Using the system default until you reconnect it.`;
  else $('amsg').textContent = canPickSpeaker ? '' : 'This browser uses your Mac sound settings for the speaker. Use Chrome to choose one here.';
  return true;
}
async function unlockDevices() {   // ask for the microphone if the browser is still hiding device names
  if (await fillDevices()) return;
  (await navigator.mediaDevices.getUserMedia({ audio: true })).getTracks().forEach(t => t.stop());
  await fillDevices();
}
// The microphone is only open during a call, so the browser does not show its red recording circle on the tab all day.
let micNow = '';              // the choice the current call was started with
const withMic = () => (micNow = $('mic').value, { rtcConstraints: { audio: $('mic').value === 'default' ? true : { deviceId: { ideal: $('mic').value } } } });
async function closeMic() {
  if (!call && !guests.length && device?.audio.inputDevice) await device.audio.unsetInputDevice();
}
const callOver = () => setTimeout(() => closeMic().catch(console.error), 500);      // a moment later: the voice library first has to let go of the call
async function useDevices() {
  if (!device) return;
  const problems = [];
  try {
    const m = $('mic').value;
    if (!call && !guests.some(g => g.talking)) await closeMic();
    else if (m !== micNow) { await device.audio.setInputDevice(m); micNow = m; }      // switch the call you are on
  } catch (e) { console.error(e); problems.push('microphone'); }
  try { if (canPickSpeaker) await device.audio.speakerDevices.set($('spk').value); } catch (e) { console.error(e); problems.push('speaker'); }
  if (problems.length) $('amsg').textContent = 'Could not switch the ' + problems.join(' and ') + '. Pick a different one.';
}
async function beep() {   // a short two-note chime, made here so nothing has to download
  const n = 9600, v = new DataView(new ArrayBuffer(44 + n * 2)), s = (o, t) => [...t].forEach((c, i) => v.setUint8(o + i, c.charCodeAt(0)));
  s(0, 'RIFF'); v.setUint32(4, 36 + n * 2, true); s(8, 'WAVEfmt '); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, 16000, true); v.setUint32(28, 32000, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true); s(36, 'data'); v.setUint32(40, n * 2, true);
  for (let i = 0; i < n; i++) v.setInt16(44 + i * 2, 9000 * Math.min(1, i / 200, (n - i) / 2000) * Math.sin(2 * Math.PI * (i < n / 2 ? 523 : 659) * i / 16000), true);
  const a = new Audio(URL.createObjectURL(new Blob([v], { type: 'audio/wav' })));
  try {
    if (canPickSpeaker && $('spk').value !== 'default') { await unlockDevices(); if ($('spk').value !== 'default') await a.setSinkId($('spk').value); }
    await a.play(); $('amsg').textContent = 'Playing. If you hear nothing, pick another speaker or turn up the volume.';
  } catch (e) { $('amsg').textContent = 'Could not play sound there. Pick another speaker.'; }
}
async function testMic() {   // stays in this browser: nothing is uploaded or saved
  const say = t => $('mmsg').textContent = t;
  if (call || guests.length) return say('You are on a call. Test the microphone when it ends.');
  $('mtest').disabled = true;
  let stream, ctx, timer;
  try {
    await unlockDevices();
    stream = await navigator.mediaDevices.getUserMedia({ audio: $('mic').value === 'default' ? true : { deviceId: { exact: $('mic').value } } });
    ctx = new AudioContext(); await ctx.resume();
    const an = ctx.createAnalyser(), buf = new Float32Array(an.fftSize); ctx.createMediaStreamSource(stream).connect(an);
    let peak = 0;
    timer = setInterval(() => { an.getFloatTimeDomainData(buf); const v = Math.max(...buf.map(Math.abs)); peak = Math.max(peak, v); $('level').value = Math.min(1, v * 1.5); }, 60);
    const rec = new MediaRecorder(stream), parts = [], done = new Promise(r => rec.onstop = r);
    rec.ondataavailable = e => parts.push(e.data); rec.start();
    for (let s = 4; s && !call; s--) { say(`Say something. Recording: ${s}`); await new Promise(r => setTimeout(r, 1000)); }
    rec.stop(); await done;
    if (call) return say('Test stopped because a session started.');
    if (peak < 0.01) return say('No sound came through. Pick another microphone, or check that it is not muted.');
    const a = new Audio(URL.createObjectURL(new Blob(parts, { type: rec.mimeType })));
    if (canPickSpeaker && $('spk').value !== 'default') await a.setSinkId($('spk').value);
    say('Playing it back. This is roughly what they will hear.');
    await a.play(); await new Promise(r => { a.onended = a.onerror = r; setTimeout(r, 6000); }); a.pause();
    say(peak < 0.05 ? 'It works, but you sound quiet. Move closer or raise the input volume.' : 'Microphone works.');
  } catch (e) {
    say(e.name === 'NotAllowedError' ? 'Allow the microphone for this site in your browser, then try again.' : 'Could not use that microphone. Pick another one.');
  } finally {
    clearInterval(timer); stream?.getTracks().forEach(t => t.stop()); ctx?.close(); $('level').value = 0; $('mtest').disabled = false;
  }
}
// The sound while a lead's phone rings goes through ring.js. It can take out the ringing, and hold their first word until
// the music is off and the ding has played. Whenever in doubt, the normal sound is on, so you never miss a lead talking.
let quietFor = 0, heardUpTo = 0, quietCheck, gate, gateContext;
async function gateReady() {
  if (!gateContext) { const c = new AudioContext({ sampleRate: 48000 }); await c.audioWorklet.addModule('/static/ring.js?v=2'); gateContext = c; }
  if (gateContext.state !== 'running') await gateContext.resume();
}
function normalSound() {
  clearInterval(quietCheck); quietFor = 0;
  for (const t of call?.getRemoteStream?.()?.getAudioTracks() || []) t.enabled = !call.heldTrack;
  if (gate) { gate.player.pause(); gate.player.srcObject = null; gate.source.disconnect(); gate.node.disconnect(); gate.copies.forEach(t => t.stop()); gate.timers.forEach(clearTimeout); gate = null; }
}
async function toSpeaker() {     // a place to play sound, on the speaker you chose
  const to = gateContext.createMediaStreamDestination(), player = new Audio(); let lost = false; player.srcObject = to.stream;
  if (canPickSpeaker && $('spk') && $('spk').value !== 'default') await player.setSinkId($('spk').value)
    .catch(e => { console.error(e); lost = true; });      // that speaker is gone: use the normal one
  await player.play(); return { to, player, lost };
}
function ding(to) {              // two quick notes, a quarter of a second
  const now = gateContext.currentTime;
  for (const [f, at, len] of [[1047, 0, .12], [1568, .09, .2]]) {
    const o = gateContext.createOscillator(), v = gateContext.createGain(); o.frequency.value = f;
    v.gain.setValueAtTime(0, now + at); v.gain.linearRampToValueAtTime(.25, now + at + .008); v.gain.exponentialRampToValueAtTime(.001, now + at + len);
    o.connect(v).connect(to); o.start(now + at); o.stop(now + at + len + .02);
  }
}
async function hush(m) {
  const id = m.quiet; normalSound(); quietFor = id;
  try {
    await gateReady();
    const mine = call?.getRemoteStream?.()?.getAudioTracks() || [];
    if (quietFor !== id || !mine.length) return;
    const copies = mine.map(t => t.clone()), source = gateContext.createMediaStreamSource(new MediaStream(copies));
    const node = new AudioWorkletNode(gateContext, 'ring-gate', { channelCount: 1, channelCountMode: 'explicit', processorOptions: { ring: m.ring, wait: m.wait } }), { to, player } = await toSpeaker();
    if (quietFor !== id) { player.pause(); return copies.forEach(t => t.stop()); }
    source.connect(node).connect(to);
    gate = { id, to, source, node, player, copies, timers: [] }; node.port.onmessage = () => { if (gate?.node === node) normalSound(); }; node.onprocessorerror = normalSound;
    mine.forEach(t => { t.enabled = false; });
  } catch (e) { console.error(e); if (quietFor === id) normalSound(); return; }
  const since = Date.now();
  quietCheck = setInterval(async () => {       // in case the signal that they picked up gets lost
    let s = {};
    try { const r = await fetch('/headset/ringing?c=' + id, { signal: AbortSignal.timeout(2000) }); if (r.ok) s = await r.json(); } catch (e) {}
    if (quietFor === id && (!s.ringing || Date.now() - since > 90000)) pickedUp(s);
  }, 700);
}
function pickedUp(m) {           // music off, then the ding, then their first word
  clearInterval(quietCheck);
  const g = gate; if (!g || g.up) return g || normalSound();
  g.up = true; g.node.port.postMessage('hold');
  const later = (f, ms) => g.timers.push(setTimeout(() => { if (gate === g) f(); }, ms));
  const speak = () => { g.node.port.postMessage('answered'); later(normalSound, 20000); };
  g.calm = () => { g.calm = null; if (m.ding) { ding(g.to); later(speak, 260); } else speak(); };
  if (m.music) later(() => g.calm?.(), 1500); else g.calm();         // Spotify gets a second and a half at most
}
function ringSignal(m) {
  if (typeof m === 'string') try { m = JSON.parse(m); } catch (e) { return; }
  if (m?.loud) { heardUpTo = Math.max(heardUpTo, m.loud); if (quietFor && quietFor <= m.loud) m.answered ? pickedUp(m) : normalSound(); }
  if (m?.calm && gate?.id === m.calm && gate.up) gate.timers.push(setTimeout(() => gate?.id === m.calm && gate.calm?.(), 250));      // the sound itself stops a moment after Spotify says so
  if (m?.quiet > heardUpTo && !call?.heldTrack) hush(m);           // a late 'quiet' can not touch a call that was already answered
}
document.addEventListener('click', async e => {
  if (e.target.id !== 'dingtest') return;
  const say = t => { if ($('dingmsg')) $('dingmsg').textContent = t; };
  try {
    await gateReady(); const { to, player, lost } = await toSpeaker(), name = $('spk')?.selectedOptions[0]?.text;
    ding(to); setTimeout(() => player.pause(), 1500);
    say(lost ? `${name} is not connected, so it played on your computer's normal speaker. Pick another speaker under Audio.` : `Played on: ${name || 'your computer'}. If you heard nothing, check the speaker under Audio and your volume.`);
  } catch (x) { console.error(x); say('Could not play it: ' + x.message); }
});
async function connect() {
  if (ready || connecting) return;
  connecting = true; $('go').disabled = true; show(false, 'Connecting');
  try {
    const m = await navigator.mediaDevices.getUserMedia({ audio: pick('mic') === 'default' ? true : { deviceId: pick('mic') } });
    m.getTracks().forEach(t => t.stop());
    await waitForClick();
    if (!device) {
      device = new Twilio.Device(await token(), { closeProtection: true, allowIncomingWhileBusy: true, tokenRefreshMs: 60000 });
      device.audio.incoming(false);
      device.on('registered', () => { ready = true; connecting = false; $('go').hidden = true; $('off').hidden = false; if (call) show(true, 'On a session'); else idle(); });
      device.on('unregistered', () => { ready = false; if (!wanted) return; if (!call) idle(); else banner(); });
      device.on('tokenWillExpire', async () => { try { device.updateToken(await token()); } catch (e) {} });
      device.on('error', e => { console.error(e); if (!ready) show(false, 'Connection problem', e.message); });
      device.on('incoming', c => {
        const back = c.customParameters?.get('callback');
        if (back) return someoneCalling(c, back);      // a person calling you: never answered by itself
        if (call || guests.length) return c.ignore();       // the server starts sessions only when you are free
        call = c; normalSound(); c.on('messageReceived', m => ringSignal(m.content));
        c.on('accept', () => { show(true, 'On a session'); $('newcamp').close(); location.hash = 'campaigns'; });      // the popup would cover the call buttons
        for (const e of ['disconnect', 'cancel', 'error']) c.on(e, () => { if (call === c) { normalSound(); call = null; idle(); callOver(); } });
        c.accept(withMic());
      });
    }
    await fillDevices(); await useDevices();
    await device.register(); wanted = true; gateReady().catch(() => {}); saved('auto', 'on'); awake();
  } catch (e) {
    connecting = needClick = false; $('go').hidden = false; $('go').disabled = false;
    show(false, 'Not connected', e.name === 'NotAllowedError' ? 'Allow the microphone for this site in your browser, then try again.'
      : e.name === 'NotFoundError' ? 'No microphone found. Plug one in and try again.' : e.message);
  }
}
// ----- someone calls one of your numbers back -----
const pageTitle = document.title;
let stopRing = () => {};
async function ringTone(soft) {      // on the speaker you chose, until you answer. soft: one quiet beep, because you are talking to someone
  let on = true, timer, out; stopRing = () => { on = false; clearTimeout(timer); out?.player.pause(); stopRing = () => {}; };
  try {
    await gateReady(); if (!on) return; out = await toSpeaker(); if (!on) return out.player.pause();
    const again = () => {
      const t = gateContext.currentTime;
      for (const at of soft ? [0] : [0, .5]) for (const f of [440, 554]) {
        const o = gateContext.createOscillator(), v = gateContext.createGain(); o.frequency.value = f;
        v.gain.setValueAtTime(0, t + at); v.gain.linearRampToValueAtTime(soft ? .03 : .12, t + at + .02); v.gain.setValueAtTime(soft ? .03 : .12, t + at + .32); v.gain.linearRampToValueAtTime(0, t + at + .4);
        o.connect(v).connect(out.to); o.start(t + at); o.stop(t + at + .42);
      }
      timer = setTimeout(again, soft ? 4000 : 2500);
    };
    again();
  } catch (e) { console.error(e); }
}
// Two calls at most: the one you are on, and one more. Answering the second puts the first on hold, and it comes back when the second ends.
let guests = [];               // people who called you: { c, id, talking, held, box }
const ringingNow = () => guests.some(g => !g.talking);
const roomForMore = () => ready && !ringingNow() && guests.length + (call ? 1 : 0) < 2;
let quietTrack;
async function hold(c, on) {   // they hear silence and you do not hear them. Not by muting: the calls can share one microphone
  const line = c._mediaHandler?.version?.pc?.getSenders?.().find(s => s.track || c.heldTrack); if (!line) throw Error('no line');
  if (on && !c.heldTrack) {
    if (!quietTrack) { await gateReady(); quietTrack = gateContext.createMediaStreamDestination().stream.getAudioTracks()[0]; }
    const mic = line.track; await line.replaceTrack(quietTrack); c.heldTrack = mic; mic.enabled = true;      // you may have muted this call, but not the next one
    if (c === call) normalSound();
  } else if (!on && c.heldTrack) {
    const mic = c.heldTrack; mic.enabled = !(c.wasMuted || false); await line.replaceTrack(mic); c.heldTrack = null;
  }
  for (const t of c.getRemoteStream()?.getAudioTracks() || []) t.enabled = !on;
}
function someoneCalling(c, id) {
  if (ringingNow() || !roomForMore() || (!call && !guests.length && lastState.trim())) return c.ignore();       // the last one: another window is on the session
  const box = $('callertpl').content.firstElementChild.cloneNode(true), $$ = q => box.querySelector(q), g = { c, id, box, talking: false }; let since = 0, clock, first = null, resume = false;
  const busy = call || guests.length; guests.push(g);
  const say = t => { $$('.rstate').textContent = t; }, hint = t => { $$('.rhint').textContent = t; $$('.rhint').hidden = !t; };
  const time = () => { const s = Math.floor((Date.now() - since) / 1000); say(g.held ? 'On hold. They hear silence' : `On the call ${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`); box.classList.toggle('held', !!g.held); };
  const title = () => { const r = guests.find(x => !x.talking); document.title = r ? r.box.querySelector('h2').textContent + ' is calling' : guests.length ? 'On a call: RingAt' : pageTitle; };
  const over = async () => {
    if (!guests.includes(g)) return;
    guests = guests.filter(x => x !== g); if (!g.talking) stopRing(); clearInterval(clock); [...waiting.keys()].filter(n => box.contains(n)).forEach(sendNote);
    box.close(); box.remove(); title(); refreshLive();
    if (!guests.length) fetch('/headset/state?ready=1&busy=done').catch(() => {});
    callOver();
    if (first) await back();
    if (!call) guests.length ? show(true, 'On a call') : idle();
  };
  const back = async () => {   // take the first call off hold, if they are still there
    const f = first; first = null; const other = guests.find(x => x.c === f); if (other) other.held = false;
    if (f === call || other) try { await hold(f, false); } catch (e) { console.error(e); toast('Could not take the first call off hold.'); }
    if (resume) { resume = false; try { await fetch('/session/resume', { method: 'POST' }); } catch (e) { toast('Dialing is still paused. Press Resume when you are ready.'); } lastState = ''; refreshState(); }
  };
  const corner = () => { const at = document.activeElement; box.classList.add('corner'); $('callers').append(box); box.show(); if (at && at !== document.body && at.isConnected) at.focus({ preventScroll: true }); };      // what you are typing keeps the cursor
  if (busy) { $$('.ranswer').textContent = 'Hold and answer'; hint(call ? 'If you answer, the lead you are on goes on hold and dialing pauses. They hear silence, so tell them first. Dialing goes on when this call ends.' : 'If you answer, the call you are on goes on hold. They hear silence, so tell them first.'); }
  say('Calling you back'); box.addEventListener('cancel', e => e.preventDefault());         // Escape does not hide a ringing call
  if (busy) corner(); else { document.body.append(box); box.showModal(); $$('.ranswer').focus(); }
  title(); ringTone(busy); refreshState();
  fetch('/callbacks/' + id).then(r => r.ok ? r.text() : '').then(h => { if (h && guests.includes(g)) { $$('.rwho').innerHTML = h; title(); } }).catch(() => {});
  $$('.ranswer').onclick = async () => {
    $$('.ranswer').disabled = $$('.rdecline').disabled = true; stopRing(); say('Connecting');
    const now = call || guests.find(x => x.talking)?.c;
    if (now) {
      try {
        if (now === call) { const r = await fetch(`/callbacks/${id}/answer`, { method: 'POST', signal: AbortSignal.timeout(6000) }); if (!r.ok) throw Error(); resume = (await r.json()).resume; }
        if (now === call || guests.some(x => x.c === now)) {      // still there after asking
          if (now !== call) now.wasMuted = now.isMuted();
          await hold(now, true); first = now; const other = guests.find(x => x.c === now); if (other) other.held = true;
        }
      } catch (e) {
        console.error(e); if (!guests.includes(g)) return; if (now === call && resume) fetch('/session/resume', { method: 'POST' }).catch(() => {});
        resume = false; say('Calling you back'); hint('Could not put your current call on hold, so nothing changed. Try again, or let it ring your phone.'); $$('.ranswer').disabled = $$('.rdecline').disabled = false; return;
      }
      if (!guests.includes(g)) return back();       // they gave up meanwhile
    }
    c.accept(withMic());
  };
  $$('.rdecline').onclick = async () => { $$('.ranswer').disabled = $$('.rdecline').disabled = true; stopRing(); try { await fetch(`/callbacks/${id}/decline`, { method: 'POST' }); } catch (e) {} c.reject(); over(); };
  $$('.rhang').onclick = () => { c.disconnect(); over(); };
  $$('.rmute').onclick = () => { c.mute(!c.isMuted()); const m = c.isMuted(); $$('.rmute').setAttribute('aria-pressed', m); $$('.rmute').textContent = m ? 'Muted. Click to unmute' : 'Mute'; };
  c.on('accept', () => {        // in the corner, so you can use the rest of RingAt while you talk
    g.talking = true; since = Date.now(); stopRing(); if (!call) show(true, 'On a call'); hint(first === call && call ? 'Your session is on hold. It goes on when you hang up here.' : ''); box.close(); box.classList.add('talk'); corner(); title(); time(); clock = setInterval(time, 1000);
  });
  for (const e of ['disconnect', 'cancel', 'reject', 'error']) c.on(e, over);
}

// ----- notes: saved by themselves a moment after typing stops -----
const plain = h => h.replace(/<textarea[\s\S]*?<\/textarea>/g, '');
const waiting = new Map();
async function sendNote(el) {
  const w = waiting.get(el); if (!w) return;
  clearTimeout(w); waiting.delete(el);
  const msg = el.nextElementSibling, text = el.value;
  try {
    const r = await fetch(el.dataset.note, { method: 'POST', body: new URLSearchParams({ note: text }), keepalive: true });
    if (!r.ok) throw Error();
    if (msg && !waiting.has(el)) msg.textContent = 'Saved.';
  } catch (e) { if (msg) msg.textContent = 'Not saved. Trying again.'; if (!waiting.has(el)) waiting.set(el, setTimeout(() => sendNote(el), 3000)); }
}
document.addEventListener('input', e => {
  const el = e.target; if (!el.dataset?.note) return;
  clearTimeout(waiting.get(el)); waiting.set(el, setTimeout(() => sendNote(el), 700));
  if (el.nextElementSibling) el.nextElementSibling.textContent = 'Saving.';
});
document.addEventListener('focusout', e => { if (e.target.dataset?.note) sendNote(e.target); });
addEventListener('pagehide', () => [...waiting.keys()].forEach(sendNote));

// ----- drag the contact information into your own order, in the pop-up and on the call screen -----
let gripped = null;            // the row being moved. The call screen waits for it
async function saveOrder(list, was) {
  const now = [...list.children]; if (now.every((x, n) => x === was[n])) return;
  try { const r = await fetch('/contacts/order', { method: 'POST', body: new URLSearchParams(now.map(x => ['k', x.dataset.k])) }); if (!r.ok) throw Error(); }
  catch (e) { list.append(...was); toast('The new order was not saved. Check your connection and try again.'); }
}
document.addEventListener('pointerdown', e => {
  const g = e.target.closest?.('.grip'); if (!g || e.button || gripped) return;
  e.preventDefault(); g.querySelector('button').focus({ preventScroll: true });
  const row = gripped = g.parentElement, list = row.parentElement, was = [...list.children], view = row.closest('.fbody'); let x = e.clientX, y = e.clientY;
  row.classList.add('moving'); g.setPointerCapture(e.pointerId);
  const place = () => {
    const over = [...list.children].find(o => { const r = o.getBoundingClientRect(); return o !== row && x >= r.left && x <= r.right && y >= r.top && y <= r.bottom; }); if (!over) return;
    const r = over.getBoundingClientRect(), side = Math.abs(r.top - row.getBoundingClientRect().top) < 4, past = side ? x > r.left + r.width / 2 : y > r.top + r.height / 2, below = row.compareDocumentPosition(over) & Node.DOCUMENT_POSITION_FOLLOWING;
    if (below && past) over.after(row); else if (!below && !past) over.before(row);
  };
  const move = n => { x = n.clientX; y = n.clientY; place(); };
  const roll = setInterval(() => { if (!view) return; const r = view.getBoundingClientRect(), by = y < r.top + 40 ? -10 : y > r.bottom - 40 ? 10 : 0; if (by) { view.scrollTop += by; place(); } }, 30);
  const end = async n => {
    clearInterval(roll); for (const k of ['pointermove', 'pointerup', 'pointercancel']) document.removeEventListener(k, k === 'pointermove' ? move : end);
    row.classList.remove('moving'); if (n.type === 'pointercancel') list.append(...was); else await saveOrder(list, was);
    gripped = null; if (hasHeadset) refreshState();
  };
  document.addEventListener('pointermove', move); document.addEventListener('pointerup', end); document.addEventListener('pointercancel', end);
});
document.addEventListener('keydown', async e => {
  const g = e.target.closest?.('.grip'), by = { ArrowUp: -1, ArrowLeft: -1, ArrowDown: 1, ArrowRight: 1 }[e.key]; if (!g || !by) return;
  e.preventDefault(); const row = g.parentElement, list = row.parentElement, was = [...list.children], next = by < 0 ? row.previousElementSibling : row.nextElementSibling; if (!next || gripped) return;
  gripped = row; if (by < 0) next.before(row); else next.after(row); e.target.focus(); await saveOrder(list, was); gripped = null;
});

async function refreshState() {
  try {
    const r = current(await fetch(`/headset/state?ready=${ready ? 1 : 0}` + (call || guests.length || !lastState.trim() ? `&rings=${roomForMore() ? 1 : 0}` : '') + (guests.length ? '&busy=1' : '')));
    if (r.ok) { const h = await r.text(); if (!gripped && plain(h) !== lastState) {
      // keep what is being typed when the screen changes around it, and save it at once when the next call takes over
      const old = $('state').querySelector('[data-note]'), at = old && [old.selectionStart, old.selectionEnd], typing = old && old === document.activeElement;
      if (old) sendNote(old);
      const row = document.activeElement.closest?.('#state [data-k]')?.dataset.k;
      $('state').innerHTML = h; lastState = plain(h); $('state').hidden = !h.trim();
      if (row) [...$('state').querySelectorAll('[data-k]')].find(x => x.dataset.k === row)?.querySelector('.grip button').focus({ preventScroll: true });
      const now = $('state').querySelector('[data-note]');
      if (old && now && now.dataset.note === old.dataset.note) { now.value = old.value; if (typing) { now.focus({ preventScroll: true }); now.setSelectionRange(...at); } }
    } }
  } catch (e) {}
}
if (hasHeadset) {
  $('go').onclick = connect; $('off').onclick = disconnect; $('beep').onclick = beep; $('mtest').onclick = testMic;
  for (const id of ['mic', 'spk']) $(id).onchange = async () => {
    try { localStorage.setItem(id, $(id).value); localStorage.setItem(id + '-name', $(id).selectedOptions[0].text); } catch (e) {}
    $('amsg').textContent = ''; await useDevices();
  };
  $('spk').disabled = !canPickSpeaker;
  if (navigator.mediaDevices) { fillDevices().catch(() => {}); navigator.mediaDevices.addEventListener('devicechange', async () => { await fillDevices(); await useDevices(); }); }
  document.addEventListener('visibilitychange', awake);
  setInterval(async () => {
    if (wanted && !ready && device.state === 'unregistered') try { device.updateToken(await token()); await device.register(); } catch (e) {}
  }, 10000);
  setInterval(() => { if (ready || !document.querySelector('[data-view=campaigns]').hidden) refreshState(); }, 1000);
  $('state').addEventListener('click', async e => {
    const b = e.target.closest('[data-post]'); if (!b) return;
    if (b.dataset.post === '/session/resume' && call?.heldTrack) return toast('Finish the other call first. Dialing goes on by itself after it.');
    b.disabled = true;
    try { await fetch(b.dataset.post, { method: 'POST', body: new URLSearchParams(b.dataset.result ? { result: b.dataset.result } : {}) }); } catch (x) {}
    b.disabled = false; lastState = ''; refreshState();
  });
}

// ----- uploading leads: choose the columns first -----
let cpForm = null, cpList = [];
const cpOff = () => { try { return JSON.parse(saved('cols-off') || '[]'); } catch (e) { return []; } };        // what you left out last time starts unticked
function cpShow() { const n = $('cpl').querySelectorAll('input:checked').length; $('cpgo').textContent = `Upload ${n} column${n === 1 ? '' : 's'}`; }
$('dash').addEventListener('submit', async e => {
  const f = e.target; if (!f.action.endsWith('/lists') || !f.elements.file) return;
  e.preventDefault(); e.stopImmediatePropagation(); const b = f.querySelector('.go'); b.disabled = true;
  try {
    const d = new FormData(); d.append('file', f.elements.file.files[0]);
    const r = await fetch('/lists/columns', { method: 'POST', body: d }); if (!r.ok) throw Error(); const x = await r.json(); if (x.error) return toast(x.error);
    cpForm = f; cpList = x.columns; const off = cpOff();
    $('cpn').textContent = `${x.file}: ${x.people.toLocaleString()} contact${x.people === 1 ? '' : 's'}, ${cpList.length} columns.`; $('cpbad').hidden = true;
    $('cpl').replaceChildren(...cpList.map(c => {
      const li = document.createElement('li'), l = document.createElement('label'), i = document.createElement('input'), s = document.createElement('span'), t = document.createElement('b'), u = document.createElement('small');
      l.className = 'in'; i.type = 'checkbox'; i.dataset.n = c.n; i.checked = c.phone || !off.includes(c.name.toLowerCase()); i.disabled = c.phone; t.textContent = c.name;
      u.textContent = [c.example ? 'Example: ' + c.example : 'Empty', c.phone ? c.use + ', always included' : c.use].filter(Boolean).join('. '); s.append(t, document.createElement('br'), u); l.append(i, s); li.append(l); return li;
    }));
    cpShow(); $('colpick').showModal(); $('cpl').scrollTop = 0;
  } catch (x) { toast('Could not read that file. Check your connection and try again.'); }
  finally { b.disabled = false; }
}, true);
$('cpl').addEventListener('change', cpShow);
$('colpick').addEventListener('click', async e => {
  if (e.target.id === 'cpx') return $('colpick').close();
  if ('cpall' in e.target.dataset) { for (const i of $('cpl').querySelectorAll('input:not(:disabled)')) i.checked = !!e.target.dataset.cpall; return cpShow(); }
  if (e.target.id !== 'cpgo') return;
  const on = [...$('cpl').querySelectorAll('input:checked')].map(i => +i.dataset.n), here = cpList.map(c => c.name.toLowerCase());
  saved('cols-off', JSON.stringify([...cpOff().filter(n => !here.includes(n)), ...cpList.filter(c => !on.includes(c.n)).map(c => c.name.toLowerCase())].slice(-300)));
  if (!cpForm?.isConnected) return $('colpick').close();
  let x = cpForm.querySelector('[name=cols]'); if (!x) { x = document.createElement('input'); x.type = 'hidden'; x.name = 'cols'; cpForm.append(x); } x.value = on.join(',');
  e.target.disabled = true; const f = cpForm; await saveForm({ target: f, preventDefault() {} }); e.target.disabled = false; $('colpick').close();
});

// ----- contacts -----
const picks = new Set();        // ticked contacts, kept while you search and change pages
function showPicks() {
  document.querySelectorAll('[data-pick]').forEach(x => x.checked = picks.has(x.dataset.pick));
  $('pickform').hidden = !picks.size; $('pids').value = [...picks].join(',');
  $('pcount').textContent = picks.size + ' selected';
  const inside = find.list.startsWith('c'); $('premove').hidden = !inside;
  $('pnew').hidden = $('pc').value !== 'new'; $('pn').required = $('pc').value === 'new';
}
$('dash').addEventListener('change', e => {
  const id = e.target.dataset.pick;
  if (id) picks[e.target.checked ? 'add' : 'delete'](id);
  if (id || e.target.id === 'pc') showPicks();
});
function deletePeople(ids) {
  if (!ids.length || !confirm(`Delete ${ids.length === 1 ? 'this contact' : `these ${ids.length} contacts`}? This cannot be undone. They also leave your campaigns and pipelines. Past calls still count in Reporting.`)) return;
  if ($('file').open) $('file').close();
  const f = $('delform'); f.elements.ids.value = ids.join(','); f.requestSubmit();
}
const find = { list: '', q: '', sort: 'added', page: 1 };
let asked = 0, typing;
async function loadContacts() {
  $('cq').value = find.q; $('cs').value = find.sort; $('cl').value = find.list;
  if ($('cl').value !== find.list) { find.list = $('cl').value = ''; }     // that list was deleted
  const mine = ++asked;
  try {
    const r = await fetch('/contacts?' + new URLSearchParams(find)); if (!r.ok) throw Error();
    const h = await r.text(); if (mine === asked) { $('contacts').innerHTML = h; showPicks(); }   // ignore answers to older searches
  } catch (e) { if (mine === asked) $('contacts').textContent = 'Could not load contacts. Check your connection and try again.'; }
}
$('dash').addEventListener('input', e => {
  const k = { cq: 'q', cl: 'list', cs: 'sort' }[e.target.id]; if (!k) return;
  find[k] = e.target.value; find.page = 1;
  clearTimeout(typing); typing = setTimeout(loadContacts, k === 'q' ? 250 : 0);
});
$('dash').addEventListener('click', async e => {
  const link = e.target.closest('[data-list]'), pg = e.target.closest('[data-page]'), b = e.target.closest('[data-history]');
  const all = e.target.closest('[data-all]')?.dataset.all;
  if (e.target.id === 'pclear') { picks.clear(); showPicks(); }
  if (e.target.id === 'pdelete') deletePeople([...picks]);
  if (e.target.id === 'premove') { $('pc').value = find.list.slice(1); $('pn').required = false; }
  if (all === 'page') document.querySelectorAll('[data-pick]').forEach(x => picks.add(x.dataset.pick));
  if (all === 'all') try { (await (await fetch('/contacts/ids?' + new URLSearchParams(find))).json()).forEach(i => picks.add(String(i))); } catch (x) {}
  if (all) showPicks();
  if (link) { e.preventDefault(); if (location.hash !== '#leads') { location.hash = 'leads'; await new Promise(r => setTimeout(r, 50)); } Object.assign(find, { list: link.dataset.list, q: '', page: 1 }); await loadContacts(); $('people').scrollIntoView({ behavior: 'smooth' }); }
  if (pg) { find.page = pg.dataset.page; await loadContacts(); $('people').scrollIntoView(); }
  if (!b) return;
  const row = b.closest('tr'), open = b.getAttribute('aria-expanded') === 'true';
  b.setAttribute('aria-expanded', !open); b.textContent = open ? 'History' : 'Hide';
  if (open) return row.nextElementSibling.remove();
  const h = document.createElement('tr'), td = h.insertCell(); h.className = 'hist'; td.colSpan = 8; td.textContent = 'Loading'; row.after(h);
  try { const r = await fetch(`/contacts/${b.dataset.history}/history`); if (!r.ok) throw Error(); td.innerHTML = await r.text(); }
  catch (x) { td.textContent = 'Could not load the history. Close it and try again.'; }
});

// ----- opportunities: your pipelines, as a board you can drag cards on -----
let oppAsked = 0, oppAll = '';
async function loadOpps(p) {       // keeps your place
  const box = $('oppbox'), at = box.querySelector('.board')?.scrollLeft || 0, tall = Object.fromEntries([...box.querySelectorAll('.stage')].map(s => [s.dataset.stage, s.querySelector('.cards').scrollTop])), mine = ++oppAsked;
  if (p) oppAll = '';
  try {
    const r = current(await fetch('/opportunities?' + new URLSearchParams({ ...(p ? { p } : {}), all: oppAll }))); if (!r.ok) throw Error();
    const h = await r.text(); if (mine !== oppAsked) return;
    if (box.last === h && box.querySelector('.board') && !p) return; box.innerHTML = box.last = h; oppMenus();
    if (!p && box.querySelector('.board')) { box.querySelector('.board').scrollLeft = at; for (const s of box.querySelectorAll('.stage')) s.querySelector('.cards').scrollTop = tall[s.dataset.stage] || 0; }
  } catch (e) { if (mine === oppAsked && !box.querySelector('.board')) box.textContent = 'Could not load this. Check your connection and open the page again.'; }
}
function oppMenus() {       // the pipeline choices under Leads keep up with your changes here
  for (const [id, label, mark] of [['upst', '', ''], ['pc', 'Pipeline: ', 's']]) {
    const x = $(id); if (!x) continue; const was = x.value;
    x.querySelectorAll('optgroup').forEach(g => g.remove()); x.append($('oppopts').content.cloneNode(true));
    for (const g of x.querySelectorAll('optgroup')) { g.label = label + g.label; for (const o of g.children) o.value = mark + o.value; }
    x.value = was; if (x.selectedIndex < 0) x.selectedIndex = 0;
  }
}
function oppPanel(id, open) {
  for (const x of $('oppbox').querySelectorAll('.opp')) x.hidden = x.id !== id || !open;
  for (const b of $('oppbox').querySelectorAll('[data-opp]')) b.setAttribute('aria-expanded', b.dataset.opp === id && open);
}
async function oppSend(what, data) {       // true if it was saved
  let text = 'That was not saved. Check your connection and try again.';
  try { const r = await fetch('/opportunities/' + what, { method: 'POST', body: new URLSearchParams(data) }); if (r.ok) return true; if (r.status === 400) text = await r.text(); } catch (e) {}
  toast(text); return false;
}
const oppDo = async (what, data) => { const ok = await oppSend(what, data); await loadOpps(); return ok; };
// Leads that are already in RingAt, to put in a stage. What you tick stays ticked while you search.
let pkAsked = 0, pkTimer; const pkSet = new Set();
function pkShow() {
  const all = $('pkall')?.checked, n = all ? +$('pkall').dataset.n : pkSet.size;
  for (const x of document.querySelectorAll('[data-pk]')) { x.checked = all || pkSet.has(x.dataset.pk); x.disabled = !!all; }
  $('pkgo').disabled = !n; $('pkgo').textContent = n ? `Add ${n.toLocaleString()} lead${n === 1 ? '' : 's'}` : 'Add leads';
}
async function pkLoad(keep) {
  if (!keep) pkSet.clear(); const mine = ++pkAsked;
  try {
    const r = await fetch('/opportunities/leads?' + new URLSearchParams({ p: $('srchave').dataset.pipe, list: $('pkl').value, q: $('pkq').value })); if (!r.ok) throw Error();
    const h = await r.text(); if (mine === pkAsked && $('pkbox')) { $('pkbox').innerHTML = h; pkShow(); }
  } catch (e) { if (mine === pkAsked && $('pkbox')) $('pkbox').textContent = 'Could not load your leads. Check your connection and try again.'; }
}
$('dash').addEventListener('input', e => { if (e.target.id === 'pkq' || e.target.id === 'pkl') { clearTimeout(pkTimer); pkTimer = setTimeout(() => $('pkbox') && pkLoad(true), e.target.id === 'pkq' ? 250 : 0); } });
$('dash').addEventListener('change', e => { const k = e.target.dataset.pk; if (k) pkSet[e.target.checked ? 'add' : 'delete'](k); if (k || e.target.id === 'pkall') pkShow(); });
$('dash').addEventListener('click', async e => {
  if (e.target.id !== 'pkgo') return;
  const b = e.target, all = $('pkall')?.checked; b.disabled = true; let text = 'That did not go through. Check your connection and try again.';
  try {
    const r = await fetch('/opportunities/add', { method: 'POST', body: new URLSearchParams({ stage: $('pks').value, ...(all ? { all: 1, list: $('pkl').value, q: $('pkq').value } : { ids: [...pkSet].join(',') }) }) });
    if (r.ok || r.status === 400) text = await r.text(); if (r.ok) { oppPanel('', false); $('oppbox').last = ''; await loadOpps(); return toast(text); }
  } catch (x) {}
  b.disabled = false; toast(text);
});
// Click a stage's name on the board to change it. Enter or a click elsewhere saves, Escape does not.
function renameStage(s) {
  const b = s.querySelector('.stt'), x = document.createElement('input'); if (b.hidden) return;
  x.className = 'stname'; x.maxLength = 60; x.dataset.stage = s.dataset.stage; x.value = x.dataset.was = b.textContent.trim(); x.setAttribute('aria-label', 'Name of this stage');
  const head = b.parentElement; head.draggable = false; b.hidden = true; b.after(x); x.focus(); x.select();       // so you can select text with the mouse
  x.addEventListener('keydown', e => { if (e.key === 'Escape') { x.value = x.dataset.was; x.blur(); } });
  x.addEventListener('blur', () => { head.draggable = true; b.hidden = false; x.hidden = true; setTimeout(() => x.remove(), 0); });
}
$('dash').addEventListener('click', async e => {
  const t = e.target.closest('.stt'), n = e.target.closest('[data-newst]');
  if (t) renameStage(t.closest('.stage'));
  if (n) { n.disabled = true; if (await oppDo('stage-add', { id: n.dataset.newst, name: 'New stage' })) { const s = [...document.querySelectorAll('.stage')].at(-1); document.querySelector('.board').scrollLeft = 1e6; renameStage(s); } else n.disabled = false; }
});
// Making a pipeline: one box for each stage
function stageBoxes(ul) {
  const li = [...ul.children]; li.forEach((x, i) => { x.querySelector('input').setAttribute('aria-label', 'Stage ' + (i + 1)); x.querySelector('button').disabled = li.length === 1; });
  ul.nextElementSibling.disabled = li.length >= 30;
}
function stageBox(ul, after) {
  if (ul.children.length >= 30) return;
  const li = ul.firstElementChild.cloneNode(true), x = li.querySelector('input'); x.removeAttribute('value'); x.value = '';
  after ? after.after(li) : ul.append(li); stageBoxes(ul); x.focus();
}
$('dash').addEventListener('click', e => {
  if (e.target.closest('[data-stplus]')) stageBox(e.target.closest('.newst').querySelector('ul'));
  const x = e.target.closest('[data-stx]'); if (!x) return;
  const li = x.closest('li'), ul = li.parentElement, next = li.nextElementSibling || li.previousElementSibling; li.remove(); stageBoxes(ul); next?.querySelector('input').focus();
});
$('dash').addEventListener('keydown', e => {       // Enter goes to the next box, or opens one
  if (e.key !== 'Enter' || !e.target.matches('.newst input')) return; e.preventDefault();
  const li = e.target.closest('li'), next = li.nextElementSibling?.querySelector('input'); next ? next.focus() : e.target.value.trim() && stageBox(li.parentElement);
});
document.addEventListener('click', e => { for (const m of document.querySelectorAll('.cmenu[open]')) if (!m.contains(e.target)) m.open = false; });       // one menu at a time
document.addEventListener('keydown', e => { if (e.key === 'Escape') for (const m of document.querySelectorAll('.cmenu[open]')) { m.open = false; m.firstElementChild.focus(); } });
// Cards that move by themselves show up while you watch, but never while you are doing something on the board.
setInterval(() => {
  const box = $('oppbox'); if (document.hidden || !box.querySelector('.board') || box.closest('[hidden]') || lifted || carried || box.querySelector('.opp:not([hidden]), .cmenu[open]') || box.contains(document.activeElement) && document.activeElement.matches('input, select, textarea') || document.querySelector('dialog[open]')) return;
  loadOpps();
}, 4000);
function oppCounts(from, to) { for (const [s, n] of [[from, -1], [to, 1]]) { const x = s.querySelector('h2 small'); x.textContent = +x.textContent + n; } }
$('dash').addEventListener('click', async e => {
  const x = e.target.closest('#oppbox button'); if (!x) return; const d = x.dataset;
  if (d.opp) { const was = !$(d.opp).hidden; oppPanel(d.opp, !was); if (!was) { if (d.opp === 'opup') pkLoad(); if (d.opp === 'opnew') $('opn').focus(); } }
  else if ('oppx' in d) { const p = x.closest('.opp'); oppPanel(p.id, false); $('oppbox').last = ''; await loadOpps(); $('oppbox').querySelector(`[data-opp=${p.id}]`)?.focus(); }       // nothing is saved, and the boxes are as before next time
  else if (d.src) { for (const k of ['have', 'file']) { $('src' + k).hidden = k !== d.src; $('oppbox').querySelector(`[data-src=${k}]`).setAttribute('aria-pressed', k === d.src); } }
  else if (d.stmove) { await oppDo('stage-move', { stage: d.stage, way: d.stmove }); $('oppbox').querySelector(`.stage[data-stage="${d.stage}"] summary`)?.focus(); }
  else if (d.stdel) { if (confirm(d.ask)) oppDo('stage-delete', { stage: d.stdel }); }
  else if ('cdel' in d) { if (confirm('Remove this card from the pipeline? The contact stays under Leads.')) oppDo('remove', { card: x.closest('.opcard').dataset.card }); }
  else if (d.stall) { oppAll = d.stall; loadOpps(); }
});
$('dash').addEventListener('change', async e => {
  const x = e.target;
  if (x.id === 'pipepick') return loadOpps(x.value);
  if (x.matches('.cmove')) return oppDo('move', { card: x.closest('.opcard').dataset.card, stage: x.value });
  if (x.matches('.stname')) {
    const h = document.querySelector(`.stage[data-stage="${x.dataset.stage}"] h2 span`), name = x.value.trim().replace(/\s+/g, ' '); if (name === x.dataset.was) return;
    if (h && name) h.textContent = name;
    if (!(await oppSend('stage-name', { stage: x.dataset.stage, name }))) { x.value = x.dataset.was; if (h) h.textContent = x.dataset.was; return; }
    x.value = x.dataset.was = name;
    for (const o of document.querySelectorAll(`.cmove option[value="${x.dataset.stage}"], #opls option[value="${x.dataset.stage}"], #upst option[value="${x.dataset.stage}"], #pc option[value="s${x.dataset.stage}"]`)) o.textContent = x.value;
  }
});
$('dash').addEventListener('keydown', e => { if (e.key !== 'Enter') return; if (e.target.matches('.stname')) e.target.blur(); });
// Dragging a whole stage by its name. A green bar shows where it will go.
let carried = null; const stageBar = document.createElement('div'); stageBar.className = 'vdrop';
$('dash').addEventListener('dragstart', e => {
  const h = e.target.closest?.('.stage h2'); if (!h) return;
  carried = h.closest('.stage'); const r = carried.getBoundingClientRect(); e.dataTransfer.effectAllowed = 'move'; e.dataTransfer.setData('text/plain', h.querySelector('span').textContent); e.dataTransfer.setDragImage(carried, e.clientX - r.left, e.clientY - r.top);
  requestAnimationFrame(() => carried?.classList.add('lift'));
});
$('dash').addEventListener('dragover', e => {
  const b = carried && e.target.closest?.('.board'); if (!b) return;
  e.preventDefault(); e.dataTransfer.dropEffect = 'move'; edgeScroll(b, e.clientX);
  const next = [...b.querySelectorAll('.stage')].find(s => { const r = s.getBoundingClientRect(); return e.clientX < r.left + r.width / 2; }) || b.querySelector('.addst');
  if (next.previousSibling !== stageBar) b.insertBefore(stageBar, next);
});
$('dash').addEventListener('drop', async e => {
  const s = carried; if (!s || !stageBar.isConnected || !e.target.closest?.('.board')) return; e.preventDefault();
  let before = stageBar.previousElementSibling; if (before === s) before = s.previousElementSibling;
  const same = before === s.previousElementSibling || (!before && !s.previousElementSibling); s.classList.remove('lift'); if (same) return stageBar.remove();
  $('oppbox').last = ''; stageBar.replaceWith(s); await oppDo('stage-move', { stage: s.dataset.stage, after: before?.dataset.stage || '' });
});
$('dash').addEventListener('dragend', () => { carried?.classList.remove('lift'); carried = null; stageBar.remove(); });
const edgeScroll = (b, x) => { const r = b.getBoundingClientRect(); if (x > r.right - 60) b.scrollLeft += 14; else if (x < r.left + 60) b.scrollLeft -= 14; };      // reach stages that are off the screen
// Dragging a card. A green line shows where it will land.
let lifted = null; const dropLine = document.createElement('div'); dropLine.className = 'drop';
const dropEnd = () => { dropLine.remove(); document.querySelectorAll('.stage.over').forEach(s => s.classList.remove('over')); };
$('dash').addEventListener('dragstart', e => {
  const c = e.target.closest?.('.opcard'); if (!c) return;
  lifted = c; e.dataTransfer.effectAllowed = 'move'; e.dataTransfer.setData('text/plain', c.querySelector('h3').textContent); requestAnimationFrame(() => c.classList.add('lift'));
});
$('dash').addEventListener('dragover', e => {
  const b = lifted && e.target.closest?.('.board'); if (!b) return;
  edgeScroll(b, e.clientX);
  const s = [...b.querySelectorAll('.stage')].find(x => { const q = x.getBoundingClientRect(); return e.clientX >= q.left - 6 && e.clientX <= q.right + 6; }); if (!s) return;        // anywhere above or below its cards counts
  e.preventDefault(); e.dataTransfer.dropEffect = 'move'; document.querySelectorAll('.stage.over').forEach(x => x !== s && x.classList.remove('over')); s.classList.add('over');
  const next = [...s.querySelectorAll('.opcard:not(.lift)')].find(c => { const r = c.getBoundingClientRect(); return e.clientY < r.top + r.height / 2; }), list = s.querySelector('.cards');
  if (next ? next.previousSibling !== dropLine : list.lastChild !== dropLine) list.insertBefore(dropLine, next || null);
});
$('dash').addEventListener('drop', async e => {
  const s = lifted && dropLine.closest('.stage'), c = lifted; if (!s || !e.target.closest?.('.board')) return;
  e.preventDefault();
  let before = dropLine.previousElementSibling; if (before === c) before = c.previousElementSibling;
  $('oppbox').last = ''; const from = c.closest('.stage'); dropLine.replaceWith(c); c.classList.remove('lift'); dropEnd(); if (from !== s) { oppCounts(from, s); c.querySelector('.cmove').value = s.dataset.stage; }
  if (!(await oppSend('move', { card: c.dataset.card, stage: s.dataset.stage, after: before?.dataset.card || '' }))) loadOpps();
});
$('dash').addEventListener('dragend', () => { lifted?.classList.remove('lift'); lifted = null; dropEnd(); });

// ----- calendar -----
const cal = { view: ['day', 'week', 'month'].includes(saved('cal')) ? saved('cal') : 'day', at: '' }; let calAsked = 0;
async function loadCal(move) {        // move: another day or view, so start at the right hour again
  const box = $('calbox'), mine = ++calAsked, top = box.querySelector('.hours')?.scrollTop;
  try {
    const r = current(await fetch('/calendar?' + new URLSearchParams(cal))); if (!r.ok) throw Error();
    const h = await r.text(); if (mine !== calAsked || (box.last === h && !move && box.querySelector('.calbar'))) return;
    box.innerHTML = box.last = h; const g = box.querySelector('.hours'); if (g) g.scrollTop = !move && top !== undefined ? top : Math.max(0, g.dataset.first - 96);
  } catch (e) { if (mine === calAsked && !box.querySelector('.calbar')) box.textContent = 'Could not load the calendar. Check your connection and open the page again.'; else if (move) toast('Could not load that. Check your connection.'); }
}
setInterval(() => { if (!document.hidden && !$('calbox').closest('[hidden]') && !$('taskbox').open && !$('calbox').querySelector('button:focus-visible')) loadCal(); }, 60000);        // moves the line for now
function openTask(t) {
  const f = $('tkf'), m = $('tkm'), read = t.id && t.edit === 0; f.reset(); f.dataset.id = t.id || ''; f.dataset.kind = t.kind || ''; f.dataset.cal = t.cal || '';
  f.dataset.uid = [...crypto.getRandomValues(new Uint8Array(16))].map(b => b.toString(16).padStart(2, '0')).join('');          // so a second try can not make a second event
  for (const x of [$('tkn'), $('tko'), $('tkdone'), $('tkdel'), f.querySelector('.go')]) x.disabled = !!read; $('tkwhen').disabled = !!read || !!t.span; for (const x of f.querySelectorAll('.tktime')) x.hidden = t.kind === 'todo';
  const say = read ? 'This one can only be changed in Google Calendar, because it has guests or belongs to someone else.' : t.span ? 'This goes over more than one day. Change its days in Google Calendar.' : t.again ? 'This repeats. What you change here is only for this day.' : t.kind === 'todo' ? 'From Google Tasks. Google does not tell RingAt the time of a task, only the day.' : '';
  $('tksay').textContent = say; $('tksay').hidden = !say; $('tklink').hidden = !/^https:\/\//.test(t.link || ''); if (!$('tklink').hidden) $('tklink').firstChild.href = t.link; $('tkt').textContent = t.id ? 'Task' : 'New task'; $('tkbad').hidden = true; $('tkdel').hidden = !t.id; $('tkdone').closest('label').hidden = !t.id;
  $('tkn').value = t.title || ''; $('tkd').value = t.day; $('tka').value = t.at || ''; $('tko').value = t.note || ''; $('tkdone').checked = !!t.done;
  m.querySelector('[data-own]')?.remove(); if (![...m.options].some(o => +o.value === (t.mins || 30))) { const o = new Option(t.mins + ' minutes', t.mins); o.dataset.own = 1; m.add(o); } m.value = t.mins || 30;
  $('taskbox').showModal(); if (!t.id) $('tkn').focus();
}
$('dash').addEventListener('click', e => {
  if (!e.target.closest('#calbox')) return; const b = e.target.closest('button, a'), d = b?.dataset;
  if (b) {
    if ('caloff' in d) { if (confirm('Disconnect Google Calendar? Your tasks stay in Google, and stop showing in RingAt.')) calSend('disconnect', {}); }
    else if (d.calview) { cal.view = d.calview; saved('cal', cal.view); loadCal(true); } else if (d.calat) { cal.at = d.calat; loadCal(true); } else if (d.calday) { cal.view = 'day'; saved('cal', 'day'); cal.at = d.calday; loadCal(true); }
    else if (d.caladd) openTask({ day: d.caladd }); else if (d.task) openTask(JSON.parse(d.task));
    return;
  }
  const s = e.target.closest('[data-slot]'); if (!s) return;
  if (!s.matches('.dcol')) return openTask({ day: s.dataset.slot });
  const half = Math.max(0, Math.min(47, Math.floor((e.clientY - s.getBoundingClientRect().top) / (s.offsetHeight / 48)))); openTask({ day: s.dataset.slot, at: String(half >> 1).padStart(2, '0') + (half % 2 ? ':30' : ':00') });
});
async function calSend(what, data) {
  let text = 'That was not saved. Check your connection and try again.';
  try { const r = await fetch('/calendar/' + what, { method: 'POST', body: new URLSearchParams(data) }); if (r.ok) { $('taskbox').close(); return loadCal(); } if (r.status === 400) text = await r.text(); } catch (e) {}
  if (!$('taskbox').open) return toast(text); $('tkbad').textContent = text; $('tkbad').hidden = false;
}
addEventListener('focus', () => { if (!$('calbox').closest('[hidden]') && !$('taskbox').open) loadCal(); });       // back from Google
$('tkf').addEventListener('submit', async e => { e.preventDefault(); const f = e.target, b = f.querySelector('.go'); b.disabled = true; await calSend('save', { ...Object.fromEntries(new FormData(f)), ...f.dataset, day: $('tkd').value, at: $('tka').value, mins: $('tkm').value }); b.disabled = false; });
$('tkx').addEventListener('click', () => $('taskbox').close());
$('tkdel').addEventListener('click', () => { if (confirm('Delete this task?')) calSend('delete', { ...$('tkf').dataset }); });

// ----- automated pipeline changes -----
async function loadChanges() { await fill('chgbox', '/opportunities/changes'); chgStages(); }
function chgStages(from, to) {       // only the stages of the pipeline you picked
  if (!$('chgp')) return;
  const all = () => [...[...$('chgstages').content.querySelectorAll('optgroup')].find(g => g.label === $('chgp').value).children].map(o => o.cloneNode(true));
  $('chgf').replaceChildren(new Option('Any stage', '0'), ...all()); $('chgt').replaceChildren(...all());
  if (to) { $('chgf').value = from; $('chgt').value = to; } else if ($('chgt').options.length > 1) { $('chgf').selectedIndex = 1; $('chgt').selectedIndex = 1; }
}
$('dash').addEventListener('change', e => { if (e.target.id === 'chgp') chgStages(); });
$('dash').addEventListener('submit', async e => {
  if (e.target.id !== 'chgform') return; e.preventDefault(); e.stopImmediatePropagation();
  const f = e.target, b = f.querySelector('.go'); b.disabled = true; let text = 'That was not saved. Check your connection and try again.';
  try {
    const r = await fetch('/opportunities/change-save', { method: 'POST', body: new URLSearchParams({ ...Object.fromEntries(new FormData(f)), id: f.dataset.id }) });
    if (r.ok) { await loadChanges(); return toast('Saved.'); } if (r.status === 400) text = await r.text();
  } catch (x) {}
  b.disabled = false; $('chgbad').textContent = text; $('chgbad').hidden = false;
}, true);
$('dash').addEventListener('click', async e => {
  const x = e.target.closest('#chgbox button'); if (!x) return; const d = x.dataset;
  if (d.chgon) { await oppSend('change-toggle', { id: d.chgon }); await loadChanges(); document.querySelector(`[data-chgon="${d.chgon}"]`)?.focus(); }
  else if (d.chgdel) { if (confirm('Delete this change?')) { await oppSend('change-delete', { id: d.chgdel }); loadChanges(); } }
  else if (d.chgedit) {
    const c = JSON.parse(d.chgedit), f = $('chgform'); f.dataset.id = c.id; $('chgo').value = c.outcome; $('chgp').value = c.pipeline; chgStages(c.from, c.to);
    $('chgtitle').textContent = 'Edit change'; $('chgcancel').hidden = false; $('chgbad').hidden = true; f.closest('section').scrollIntoView({ block: 'center' }); $('chgo').focus();
  } else if (x.id === 'chgcancel') loadChanges();
});

// ----- phone numbers -----
// After an update, a page that is still open runs the old code: say so.
const pageV = document.currentScript?.dataset.v;
function current(r) { const v = r.headers.get('X-Page'); if (pageV && v && v !== pageV) $('stale').hidden = false; return r; }
const checkVersion = () => fetch('/health').then(current).catch(() => {});
setInterval(checkVersion, 60000); addEventListener('focus', checkVersion);
async function fill(id, url) {
  try { const r = current(await fetch(url)); if (!r.ok) throw Error(); $(id).innerHTML = await r.text(); }
  catch (e) { $(id).textContent = 'Could not load this. Check your connection and open the page again.'; }
}
async function loadNumbers() { await fill('numbox', '/numbers'); fill('areas', '/numbers/areas'); loadRegs(); }
async function loadRegs() { if (wizTyped) return; await fill('regbox', '/numbers/registrations'); document.querySelectorAll('#regbox .wiz').forEach(f => showSlide(f, 0)); }
async function findNumbers() {
  $('found').textContent = 'Searching.';
  await fill('found', '/numbers/search?' + new URLSearchParams({ area: $('ba').value.trim(), state: $('ba').value.trim() ? '' : $('bs').value.trim() }));
}
$('dash').addEventListener('click', e => {
  const a = e.target.closest('[data-area]');
  if (a) { $('ba').value = a.dataset.area; $('bs').value = ''; }
  if (a || e.target.id === 'bgo') findNumbers();
  if (e.target.id === 'regnow') { if (wizTyped && !confirm('Refresh? What you typed and have not submitted is cleared.')) return; wizTyped = false; e.target.disabled = true; e.target.textContent = 'Checking'; loadRegs(); }
});
$('dash').addEventListener('keydown', e => { if (e.key === 'Enter' && ['ba', 'bs'].includes(e.target.id)) findNumbers(); });

// ----- dial goals -----
let goalDirty = false, goalAsked = 0;     // what you are typing is never replaced, except when the goals lock
async function loadGoals() {
  goalAsked = Date.now();
  if (!goalDirty) { await fill('goalbox', '/goals/settings'); return countdown(); }
  try {          // something is typed but not saved: keep it, and only refresh the rule, its countdown and when the lock flips
    const r = current(await fetch('/goals/settings')); if (!r.ok) return;
    const d = new DOMParser().parseFromString(await r.text(), 'text/html');
    for (const x of ['.about', '[data-flip]']) $('goalbox').querySelector(x).replaceWith(d.querySelector(x));
    countdown();
  } catch (e) {}
}
setInterval(() => {          // the lock opens or closes while the page is open
  const flip = +document.querySelector('[data-flip]')?.dataset.flip;
  if (!flip || Date.now() / 1000 + clockGap < flip + 6 || Date.now() - goalAsked < 20000 || $('goalbox').closest('[hidden]')) return;
  goalDirty = false; loadGoals();
}, 5000);
const goalSay = t => { if ($('goalsay')) $('goalsay').textContent = t; };
const goalUnsaved = r => !r.querySelector('.goalput').disabled && (r.dataset.at || [...r.querySelectorAll('input')].some(x => x.value));
function goalTotal() {      // the most a day can cost, from the goals that are added
  const sum = [...document.querySelectorAll('#goalrows .goalrow')].reduce((t, r) => t + (r.dataset.at ? parseFloat(r.querySelector('[name=amount]').value) || 0 : 0), 0);
  $('goalmost').textContent = '$' + sum.toLocaleString('en-US', { minimumFractionDigits: sum % 1 ? 2 : 0, maximumFractionDigits: 2 });
}
async function goalSend(row, what) {      // the Add and Remove buttons: each row is saved by itself
  const v = n => row.querySelector(`[name=${n}]`).value, b = row.querySelectorAll('button'), was = [...b].map(x => x.disabled);
  b.forEach(x => { x.disabled = true; });
  let d;
  try {
    const r = await fetch('/goals/' + what, { method: 'POST', body: new URLSearchParams(what === 'add' ? { at: v('at'), dials: v('dials'), amount: v('amount'), old: row.dataset.at } : { at: row.dataset.at }) });
    if (!r.ok) throw Error(); d = await r.json();
  } catch (e) { d = { ok: false, text: 'That did not go through. Check your connection and try again.' }; }
  b.forEach((x, i) => { x.disabled = was[i]; });
  if (d.ok && what === 'add') { row.dataset.at = v('at'); b[0].textContent = 'Added'; b[0].disabled = true; }
  if (d.ok && what === 'remove') row.remove();
  goalTotal(); goalSay(d.text);
}
const charityList = () => {       // the popular ones, narrowed down by what is typed
  const t = $('charq').value.trim().toLowerCase(); let any = false;
  for (const c of document.querySelectorAll('#charpop .cause')) {
    const all = [...c.querySelectorAll('button')]; all.forEach(b => { b.hidden = !(b.dataset.char + ' ' + c.querySelector('h4').textContent).toLowerCase().includes(t); });
    c.hidden = all.every(b => b.hidden); any ||= !c.hidden;
  }
  $('charnone').hidden = any; $('charpop').hidden = false; $('charfound').textContent = '';
};
const findCharity = () => { if (!$('charq').value.trim()) return charityList(); $('charpop').hidden = true; $('charfound').textContent = 'Searching.'; fill('charfound', '/goals/charities?' + new URLSearchParams({ q: $('charq').value.trim() })); };
let goalFormTyped = false;
const goalCheck = () => { goalDirty = goalFormTyped || [...document.querySelectorAll('#goalrows .goalrow')].some(goalUnsaved); };
async function goalFresh() { goalCheck(); const t = $('goalsay').textContent; await loadGoals(); goalSay(t); }      // the countdown and order follow what was just saved
onPage('click', async e => {
  if (e.target.id === 'goaladd') { $('goalrows').append($('goalrow').content.cloneNode(true)); $('goalrows').lastElementChild.querySelector('input').focus(); }
  const row = e.target.closest('.goalrow');
  if (row && e.target.closest('.goalput')) { if ([...row.querySelectorAll('input')].every(x => x.reportValidity())) { await goalSend(row, 'add'); await goalFresh(); } }
  if (row && e.target.closest('.goaldrop')) { if (row.dataset.at) { await goalSend(row, 'remove'); await goalFresh(); } else { row.remove(); goalCheck(); } }
  if (e.target.id === 'chargo') findCharity();
  if (e.target.id === 'charq' && $('charpop').hidden) { $('charq').select(); const t = $('charq').value; $('charq').value = ''; charityList(); $('charq').value = t; }      // clicking always shows the whole list
  const pickOne = e.target.closest('[data-char]'); if (pickOne) { $('charq').value = pickOne.dataset.char; findCharity(); }
  if (e.target.closest('[data-goals]')) setTimeout(() => $('goalbox').scrollIntoView(), 50);
});
onPage('input', e => {
  const row = e.target.closest('.goalrow');
  if (row) { const b = row.querySelector('.goalput'); b.disabled = false; b.textContent = row.dataset.at ? 'Update' : 'Add'; goalCheck(); goalSay(row.dataset.at ? 'Not saved yet. Press Update on that row.' : 'Not added yet. Press Add on that row.'); }
  if (e.target.id === 'charq') charityList();
  if (e.target.closest('#goalform')) { goalFormTyped = true; goalCheck(); }
});
onPage('keydown', e => {
  if (e.key !== 'Enter') return;
  if (e.target.id === 'charq') { e.preventDefault(); findCharity(); }
  if (e.target.closest('.goalrow') && e.target.tagName === 'INPUT') { e.preventDefault(); e.target.closest('.goalrow').querySelector('.goalput').click(); }
});

// ----- Voice Integrity, one question at a time -----
let wizTyped = false;        // half-filled answers stay when you look at another section
const slides = f => [...f.querySelectorAll('.slide')];
function showSlide(f, n) {
  const all = slides(f), last = all.length - 1, at = Math.max(0, Math.min(n, last)); f.dataset.at = at;
  all.forEach((x, i) => { x.hidden = i !== at; });
  const step = f.querySelector('.wat'); step.hidden = false; step.textContent = `Step ${at + 1} of ${all.length}`; step.style.setProperty('--done', 100 * (at + 1) / all.length + '%');
  f.querySelector('.wnav').hidden = false; f.querySelector('.wback').hidden = !at;
  const go = f.querySelector('.wnext'); go.hidden = at === last; go.textContent = f.dataset.review ? 'Save and go back to the end' : 'Continue';
  if (at === last) { delete f.dataset.review; wizSummary(f); }
}
function wizSummary(f) {       // the last slide: every answer, each with a Change button
  const list = f.querySelector('.wsum'); list.replaceChildren();
  slides(f).slice(0, -1).forEach((s, i) => s.querySelectorAll('input, select, textarea').forEach(x => {
    const row = document.createElement('div'), dt = document.createElement('dt'), dd = document.createElement('dd'), b = document.createElement('button');
    dt.textContent = f.querySelector(`label[for="${x.id}"]`).textContent.replace(' (optional)', '');
    const v = x.value.trim(); dd.textContent = x.tagName === 'SELECT' ? x.selectedOptions[0].text : x.dataset.private !== undefined ? (v ? 'Ending in ' + v.slice(-4) : x.placeholder) : v || 'None';
    b.type = 'button'; b.className = 'link wchange'; b.dataset.to = i; b.dataset.field = x.id; b.textContent = 'Change'; b.setAttribute('aria-label', 'Change ' + dt.textContent);
    dd.append(' ', b); row.append(dt, dd); list.append(row);
  }));
}
function wizMove(f, to) { showSlide(f, to); const s = slides(f)[f.dataset.at]; (s.querySelector('input, select, textarea') || s.querySelector('button.go')).focus({ preventScroll: true }); f.scrollIntoView({ block: 'nearest' }); }
const wizNext = f => {
  const at = +f.dataset.at, bad = [...slides(f)[at].querySelectorAll('input, select, textarea')].find(x => !x.checkValidity());
  if (bad) return bad.reportValidity();
  wizMove(f, f.dataset.review ? slides(f).length - 1 : at + 1);
};
$('dash').addEventListener('click', e => {
  const f = e.target.closest('.wiz'); if (!f) return;
  if (e.target.closest('.wnext')) wizNext(f);
  if (e.target.closest('.wback')) { delete f.dataset.review; wizMove(f, +f.dataset.at - 1); }
  const c = e.target.closest('.wchange'); if (c) { f.dataset.review = 1; wizMove(f, +c.dataset.to); $(c.dataset.field).focus(); }
});
$('dash').addEventListener('input', e => { if (e.target.closest('.wiz')) wizTyped = true; });
$('dash').addEventListener('keydown', e => {      // Enter continues, and never submits early
  const f = e.target.closest('.wiz'); if (f && e.key === 'Enter' && ['INPUT', 'SELECT'].includes(e.target.tagName)) { e.preventDefault(); wizNext(f); }
});

// ----- new campaign: a popup with steps -----
// The Dialing mode, Dial goals and Mobile steps are the real sections from Settings, moved into the popup while it is open, so they always match.
const popup = $('newcamp'), steps = [...popup.querySelectorAll('.ncstep')];
let popupAt = 0;
const popupSay = t => { $('ncsay').textContent = t.trim(); $('ncsay').hidden = !t.trim(); };
function popupTake(s) {        // move a section from the page into its step, and mark where it came from
  const id = s.dataset.has, n = $('dash').querySelector('#' + id); if (!n) return;
  const mark = document.createElement('i'); mark.hidden = true; mark.dataset.home = id;
  n.replaceWith(mark); const old = s.querySelector('#' + id);
  if (old && id === 'newbox') return;            // what you typed for the campaign stays
  old ? old.replaceWith(n) : s.append(n); n.hidden = false;
}
function popupHome() {         // and back again
  for (const s of steps) {
    const n = s.querySelector('#' + s.dataset.has), mark = $('dash').querySelector(`[data-home=${s.dataset.has}]`);
    if (n && mark) { n.hidden = s.dataset.has === 'newbox'; mark.replaceWith(n); } else n?.remove();
  }
}
const isOn = q => popup.querySelector(q)?.getAttribute('aria-checked') === 'true';
function popupNow() {          // says plainly whether each one is on
  $('ncmode').textContent = `${isOn('[aria-labelledby=mmanual]') ? 'Manual' : 'Autopilot'} is on.`;
  $('ncgoals').textContent = `Dial goals are ${isOn('[aria-labelledby=gonl]') ? 'on' : 'off'}.`;
  if ($('ncmob')) $('ncmob').textContent = isOn('#mobile .switch') ? 'Mobile is on. Your phone rings if this computer is not connected when a session starts.' : 'Mobile is off. If this computer is not connected when a session starts, no leads are called.';
}
function popupShow(n) {
  popupAt = n; steps.forEach((s, i) => { s.hidden = i !== n; }); popupSay(''); popupNow();
  $('nctitle').textContent = steps[n].dataset.title; $('ncat').textContent = `Step ${n + 1} of ${steps.length}`; $('ncat').style.setProperty('--done', 100 * (n + 1) / steps.length + '%');
  $('ncback').hidden = !n; $('ncnext').textContent = n === steps.length - 1 ? 'Save campaign' : 'Continue'; popup.querySelector('.ncbody').scrollTo(0, 0);
}
function popupAfter(f) {       // a form was saved and the page behind was replaced
  const made = f.closest('#newbox') && !/^Not saved/.test(document.querySelector('.note')?.textContent.trim() || '');
  if (made) { f.closest('#newbox').remove(); popup.close(); popupHome(); return; }
  steps.forEach(popupTake); if (f.closest('#newbox')) popupShow(0); else popupNow();
}
async function goalsSettled() {        // what is typed but not saved in the goals step gets saved; false if it can not be
  for (const row of [...document.querySelectorAll('#goalrows .goalrow')].filter(goalUnsaved)) {
    if (![...row.querySelectorAll('input')].every(x => x.reportValidity())) return false;
    await goalSend(row, 'add'); if (goalUnsaved(row)) { popupSay($('goalsay').textContent); return false; }
  }
  await goalFresh(); if (!goalFormTyped) return true;
  if (!$('goalform').reportValidity()) return false;
  await saveForm({ target: $('goalform'), preventDefault() {} }); return !goalFormTyped;
}
function campaignProblem(f) {
  const bad = [...f.elements].find(x => x.offsetParent && !x.checkValidity()); if (bad) { bad.reportValidity(); return ' '; }
  if (f.elements.when.value === 'repeat' && !f.querySelector('[name=days]:checked')) return 'Pick at least one day.';
  if (f.elements.when.value === 'once' && !f.elements.date.value) return 'Pick a date.';
  return '';
}
async function popupNext() {
  const has = steps[popupAt].dataset.has, form = popup.querySelector('#newbox form'), go = $('ncnext'); if (go.disabled) return;
  if (has === 'newbox') { const t = campaignProblem(form); if (t) return popupSay(t); }
  if (has === 'mobile') { const x = $('ap'); if (x.value.trim() && x.value !== x.defaultValue) return popupSay('You typed a mobile number but have not saved it. Press the button next to it, or clear the number.'); }
  go.disabled = true;
  try {
    if (has === 'goalbox' && !(await goalsSettled())) return;
    if (popupAt < steps.length - 1) popupShow(popupAt + 1); else await saveForm({ target: form, preventDefault() {} });
  } finally { go.disabled = false; }
}
$('dash').addEventListener('click', e => {
  if (e.target.id !== 'newgo') return;
  steps.forEach(popupTake); popupShow(0); popup.showModal(); goalFresh().then(popupNow); $('nname').focus();
});
$('ncnext').onclick = popupNext; $('ncback').onclick = () => popupShow(popupAt - 1); $('ncx').onclick = () => popup.close();
popup.addEventListener('close', popupHome);
popup.addEventListener('click', e => { if (e.target.closest('a[href^="#"]')) popup.close(); });
popup.addEventListener('keydown', e => { if (e.key === 'Enter' && e.target.closest('#newbox') && e.target.tagName === 'INPUT') { e.preventDefault(); popupNext(); } });
setInterval(async () => {      // waiting for someone to press 1 on that phone
  const m = $('mobile'); if (!m?.offsetParent || !m.querySelector('[data-unconfirmed]') || document.activeElement?.id === 'ap' || document.hidden) return;
  try { const r = await fetch('/accountability'); if (r.ok) { const h = await r.text(); if (!h.includes('data-unconfirmed') && $('mobile')) { $('mobile').innerHTML = h; popupNow(); if (popup.open) popupSay('Your phone is confirmed. Turn Mobile on to use it.'); } } } catch (e) {}
}, 4000);

// ----- windows on top of the page: a list's CSV file, a contact's profile -----
document.addEventListener('click', async e => {
  const b = e.target.closest('[data-file], [data-contact]'), box = $('file'), no = e.target.closest('[data-block]');
  if (no) {
    if (!confirm('Never call this person again? This cannot be undone here.')) return;
    no.disabled = true;
    try { const r = await fetch('/dnc', { method: 'POST', body: new URLSearchParams({ phone: no.dataset.block }) }); if (!r.ok) throw Error(); await fill('file', '/contacts/' + no.dataset.who); screen(); }
    catch (x) { no.disabled = false; no.textContent = 'That did not go through. Try again'; }
    return;
  }
  const del = e.target.closest('[data-delete]'); if (del) return deletePeople([del.dataset.delete]);
  if (e.target.id === 'fclose' || e.target === box) return box.close();
  if (!b) return;
  if (!box.open) { box.textContent = 'Opening.'; box.showModal(); }
  await fill('file', b.dataset.contact ? '/contacts/' + b.dataset.contact : `/lists/${b.dataset.file}/file?page=${b.dataset.fpage || 1}`);
  box.querySelector('.fbody')?.scrollTo(0, 0);
  if (!$('fclose')) { const c = document.createElement('button'); c.id = 'fclose'; c.textContent = 'Close'; box.append(' ', c); }
});

// ----- change the disposition of a call you already made -----
let toastTimer;
function toast(t) {            // a short message, on top of whatever is open
  let n = $('toast'); if (!n) { n = document.createElement('p'); n.id = 'toast'; n.setAttribute('role', 'status'); }
  (document.querySelector('dialog[open]') || document.body).append(n); n.textContent = t; n.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => n.remove(), 6000);
}
document.addEventListener('change', async e => {
  const x = e.target; if (!x.matches?.('select.res')) return;
  const undo = () => { x.value = x.dataset.was; x.disabled = false; };
  if (x.value === 'do not call' && !confirm('Put this person on your do-not-call list? They will never be called again, and this cannot be undone here.')) return undo();
  x.disabled = true; let d;
  try { const r = await fetch(`/calls/${x.dataset.outcome}/change`, { method: 'POST', body: new URLSearchParams({ result: x.value }) }); if (!r.ok) throw Error(); d = await r.json(); }
  catch (y) { d = { ok: false, text: 'That did not go through. Check your connection and try again.' }; }
  if (!d.ok) { undo(); return toast(d.text); }
  x.dataset.was = x.value; x.disabled = false; x.blur();
  const box = x.closest('#file'), who = box?.querySelector('[data-note^="/notes/contact/"]')?.dataset.note.split('/').pop(), row = x.closest('.hist')?.previousElementSibling.querySelector('[data-history]')?.dataset.history;
  if (who) {                   // show the new totals, without losing a note being typed or your place
    await Promise.all([...waiting.keys()].map(sendNote)); const at = box.querySelector('.fbody').scrollTop;
    await fill('file', '/contacts/' + who); box.querySelector('.fbody')?.scrollTo(0, at);
  }
  if (!document.querySelector('[data-view=leads]').hidden) { await loadContacts(); if (row) document.querySelector(`[data-history="${row}"]`)?.click(); } else refreshLive();
  toast(d.text);
});

// ----- reports -----
const rep = { view: 'day', back: 0 };
let repAsked = 0;
async function loadReport() {
  for (const b of document.querySelectorAll('[data-period]')) b.setAttribute('aria-pressed', b.dataset.period === rep.view);
  const sheet = rep.view === 'sheet'; $('report').hidden = sheet; $('gsbox').hidden = !sheet;
  if (sheet) return;
  const mine = ++repAsked;
  try {
    const r = await fetch('/report?' + new URLSearchParams(rep)); if (!r.ok) throw Error();
    const h = await r.text(), box = $('report'); if (mine !== repAsked || box.last === h) return;
    const x = box.querySelector('.scroll')?.scrollLeft; box.innerHTML = box.last = h;
    if (x && box.querySelector('.scroll')) box.querySelector('.scroll').scrollLeft = x;
  } catch (e) { if (mine === repAsked) { $('report').last = ''; $('report').textContent = 'Could not load the report. Check your connection and try again.'; } }
}
$('dash').addEventListener('click', e => {
  const p = e.target.closest('[data-period]'), b = e.target.closest('[data-back]');
  if (p) { rep.view = p.dataset.period; rep.back = 0; } else if (b) rep.back = b.dataset.back; else return;
  loadReport();
});
// Google's own list of your sheets, in a window on top of this page
const gapiReady = () => new Promise((ok, no) => {
  if (window.google?.picker) return ok();
  const s = document.createElement('script'); s.src = 'https://apis.google.com/js/api.js'; s.onerror = no;
  s.onload = () => gapi.load('picker', { callback: ok, onerror: no }); document.head.append(s);
});
$('dash').addEventListener('click', async e => {
  const b = e.target.closest('.gspick'); if (!b) return;
  b.disabled = true; $('gsoops').hidden = true;
  try {
    const r = await fetch('/google/picker', { method: 'POST' }), d = await r.json();
    if (d.error) throw Error(d.error);
    await gapiReady().catch(() => { throw Error('Google did not open. Use the link below instead.'); });
    const P = google.picker, w = new P.PickerBuilder().setAppId(d.app).setOAuthToken(d.token).setOrigin(location.origin).setTitle('Choose a sheet for RingAt')
      .addView(new P.DocsView(P.ViewId.SPREADSHEETS).setMode(P.DocsViewMode.LIST)).setSize(Math.min(1050, innerWidth - 20), Math.min(650, innerHeight - 40))
      .setCallback(x => { if (x.action !== P.Action.PICKED) return; const f = $('gspickform'); f.elements.id.value = x.docs[0].id; f.requestSubmit(); });
    if (d.key) w.setDeveloperKey(d.key);
    w.build().setVisible(true);
  } catch (x) { $('gsoops').hidden = false; $('gsoops').textContent = x.message; }
  b.disabled = false;
});
let gsDirty = false;
addEventListener('input', e => { if (e.target.closest && e.target.closest('#gsbox')) gsDirty = true; });      // do not refresh over choices not saved yet
addEventListener('submit', e => { if (e.target.closest('#gsbox')) gsDirty = false; });
addEventListener('focus', () => { if (!$('musicbox').closest('[hidden]')) fill('musicbox', '/music/status'); });   // back from Spotify's sign-in tab
addEventListener('focus', () => { if (!$('paybox').closest('[hidden]')) fill('paybox', '/payments/status'); });               // back from adding money
addEventListener('focus', () => { if (location.hash === '#reports' && !gsDirty) fill('gsbox', '/google/status'); });   // back from Google's sign-in tab
setInterval(() => { if (!document.hidden && location.hash === '#reports') loadReport(); }, 5000);   // keeps up during a session

// ----- dialer -----
// Counts down every second. Uses the server's clock, so a wrong computer clock does not matter.
let clockGap = 0; const gaps = new Map();       // each part of the page remembers the server time it was made at
function countdown() {
  for (const e of document.querySelectorAll('[data-start]')) {
    if (gaps.has(e.dataset.now)) clockGap = gaps.get(e.dataset.now);
    else if (!document.hidden) { if (gaps.size > 50) gaps.clear(); clockGap = +e.dataset.now - Date.now() / 1000; gaps.set(e.dataset.now, clockGap); }
    const left = Math.max(0, Math.ceil(+e.dataset.start - Date.now() / 1000 - clockGap));
    const t = { d: Math.floor(left / 86400), h: Math.floor(left / 3600) % 24, m: Math.floor(left / 60) % 60, s: left % 60 }, two = n => String(n).padStart(2, '0');
    if (e.className === 'mini') { e.textContent = (t.d ? t.d + 'd ' : '') + [t.h, t.m, t.s].map(two).join(':'); continue; }
    for (const u of e.children) { u.querySelector('b').textContent = u.dataset.u === 'd' ? t.d : two(t[u.dataset.u]); if (u.dataset.u === 'd') u.hidden = !t.d; }
  }
  const w = document.querySelector('.noaudio'); if (w) w.hidden = !hasHeadset || ready;
}
setInterval(countdown, 1000);
let sessMoved = 0; $('dash').addEventListener('pointermove', e => { if (e.target.closest('#sess')) sessMoved = Date.now(); });
function showSess(h) {        // new calls never move the list under your mouse, and it stays where you scrolled to
  const box = $('sess'); if (box.last === h || box.contains(document.activeElement) && document.activeElement.matches('select') || Date.now() - sessMoved < 2500) return;
  const at = box.querySelector('.scroll')?.scrollTop || 0; box.innerHTML = box.last = h; if (at && box.querySelector('.scroll')) box.querySelector('.scroll').scrollTop = at;
}
async function freshCamps(now) {        // a campaign locked or opened by itself: show it, unless you are in the middle of editing one
  const box = $('camps'); if (!box || box.dataset.locks === now || box.querySelector('details[open]') || box.contains(document.activeElement)) return;
  try { const r = await fetch('/'); if (!r.ok) return; const n = new DOMParser().parseFromString(await r.text(), 'text/html').getElementById('camps'); if (n && $('camps') === box && !box.querySelector('details[open]')) { box.replaceWith(n); countdown(); } } catch (e) {}
}
async function refreshLive() {
  if (document.hidden || (document.querySelector('[data-view=campaigns]').hidden && document.querySelector('[data-view=inbox]').hidden)) return;
  try {
    const r = await fetch('/live'); if (!r.ok) return;
    const parts = await r.json();
    for (const id of ['goals', 'live', 'next', 'missed', 'recent']) if (!$(id).contains(document.activeElement)) $(id).innerHTML = parts[id];
    showSess(parts.sess); countdown(); freshCamps(parts.locks);
  } catch (e) {}
}
setInterval(refreshLive, 3000);
document.addEventListener('click', async e => {
  const b = e.target.closest('[data-copy]'); if (!b) return;
  try { await navigator.clipboard.writeText(b.dataset.copy); b.textContent = 'Copied'; } catch (x) { b.previousElementSibling.select(); }
});
// Save forms in the background: a normal page load would disconnect the headset.
async function saveForm(e) {
  if (e.defaultPrevented || e.target.id === 'signout' || e.target.method === 'get') return;
  e.preventDefault();
  const inPopup = $('newcamp').contains(e.target), f = e.target, b = f.querySelector('button') || {}, stay = inPopup || !!f.closest('[data-view=settings], [data-view=numbers], [data-view=reports], [data-view=inbox], [data-view=opportunities], .camp') && !f.action.endsWith('/start'), y = scrollY, body = new FormData(f, e.submitter); b.disabled = true;
  try {
    const r = await fetch(f.action, { method: 'POST', body });
    const d = r.ok && new DOMParser().parseFromString(await r.text(), 'text/html').getElementById('dash');
    if (!d) throw Error();
    const keep = ['audio', 'state', 'numbox', 'buybox', 'regbox', 'gsbox', 'musicbox', 'paybox', 'custbox', 'oppbox', 'chgbox', 'calbox'].map($).filter(Boolean);       // these hold the live audio setup and call buttons
    if (f.id === 'pickform' && /^(Added|Removed)/.test(d.querySelector('.note')?.textContent.trim() || '')) picks.clear();
    if (f.id === 'delform' && /^Deleted/.test(d.querySelector('.note')?.textContent.trim() || '')) f.elements.ids.value.split(',').forEach(i => picks.delete(i));
    if (f.matches('.wiz')) wizTyped = false;
    const goalsBefore = $('goalbox'); $('dash').innerHTML = d.innerHTML; const refused = f.id === 'goalform' && /^Not saved/.test(d.querySelector('.note')?.textContent.trim() || ''), rowsOpen = [...goalsBefore.querySelectorAll('#goalrows .goalrow')].some(goalUnsaved);
    if (refused || (goalDirty && !goalsBefore.contains(f)) || (f.id === 'goalform' && rowsOpen)) { b.disabled = false; keep.push(goalsBefore); if (f.id === 'goalform' && !refused) goalFormTyped = false; } else goalFormTyped = false; keep.forEach(n => $(n.id).replaceWith(n)); if ($('newcamp').open) popupAfter(f); goalCheck(); if (f.matches('.buy') && /^You bought/.test(d.querySelector('.note')?.textContent.trim() || '')) $('found').textContent = ''; banner(); screen(); countdown(); scrollTo(0, stay ? y : 0);
    const n = document.querySelector('.note'); if (n && $('newcamp').open) { popupSay(n.textContent); n.remove(); } else if (n && stay) setTimeout(() => n.remove(), 7000);
  } catch (x) { b.disabled = false; if (inPopup) return popupSay('That did not go through. Check your connection and try again.'); $('oops').hidden = false; $('oops').textContent = 'That did not go through. Check your connection and try again.'; scrollTo(0, 0); }
}
onPage('submit', saveForm);
banner(); screen(); countdown();
if (hasHeadset) autoConnect();
