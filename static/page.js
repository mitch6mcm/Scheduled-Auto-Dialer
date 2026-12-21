// The dialer and headset screens share one page, so moving between them never drops the call.
const $ = i => document.getElementById(i), hasHeadset = !!$('headset');
let device, ready = false, wanted = false, connecting = false, call = null, lock = null, lastState = '';

function screen() {
  const h = hasHeadset && location.hash === '#headset';
  if (hasHeadset) $('headset').hidden = !h;
  $('dash').hidden = h;
  if (h) refreshState(); else refreshLive();
}
addEventListener('hashchange', () => { screen(); scrollTo(0, 0); });

// ----- headset -----
function banner() {
  if (!$('hb')) return;
  $('hb').className = 'status ' + (ready ? 'on' : 'warn');
  $('hbt').textContent = ready ? (call ? 'Headset on a session' : 'Headset connected') : connecting ? 'Headset connecting' : 'Headset not connected';
  $('hbp').textContent = ready ? 'Sessions start by themselves. Leave this page open.' : 'Connect before your start time and leave this page open. No leads are called without it.';
  $('hbb').textContent = ready || connecting ? 'View headset' : 'Connect headset';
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
async function connect() {
  if (ready || connecting) return;
  connecting = true; $('go').disabled = true; show(false, 'Connecting');
  try {
    const m = await navigator.mediaDevices.getUserMedia({ audio: true });
    m.getTracks().forEach(t => t.stop());
    if (!device) {
      device = new Twilio.Device(await token(), { closeProtection: true, tokenRefreshMs: 60000 });
      device.audio.incoming(false);
      device.on('registered', () => { ready = true; connecting = false; $('go').hidden = true; if (call) show(true, 'On a session'); else idle(); });
      device.on('unregistered', () => { ready = false; if (!call) idle(); else banner(); });
      device.on('tokenWillExpire', async () => { try { device.updateToken(await token()); } catch (e) {} });
      device.on('error', e => { console.error(e); if (!ready) show(false, 'Connection problem', e.message); });
      device.on('incoming', c => {
        call = c;
        c.on('accept', () => { show(true, 'On a session'); location.hash = 'headset'; });
        for (const e of ['disconnect', 'cancel', 'error']) c.on(e, () => { if (call === c) { call = null; idle(); } });
        c.accept();
      });
    }
    await device.register(); wanted = true; awake();
  } catch (e) {
    connecting = false; $('go').hidden = false; $('go').disabled = false;
    show(false, 'Not connected', e.name === 'NotAllowedError' ? 'Allow the microphone for this site in your browser, then try again.'
      : e.name === 'NotFoundError' ? 'No microphone found. Plug in your headset and try again.' : e.message);
  }
}
async function refreshState() {
  try {
    const r = await fetch('/headset/state?ready=' + (ready ? 1 : 0));
    if (r.ok) { const h = await r.text(); if (h !== lastState) $('state').innerHTML = lastState = h; }
  } catch (e) {}
}
if (hasHeadset) {
  $('go').onclick = connect;
  document.addEventListener('visibilitychange', awake);
  setInterval(async () => {
    if (wanted && !ready && device.state === 'unregistered') try { device.updateToken(await token()); await device.register(); } catch (e) {}
  }, 10000);
  setInterval(() => { if (ready || !$('headset').hidden) refreshState(); }, 1000);
  $('state').addEventListener('click', async e => {
    const b = e.target.closest('[data-post]'); if (!b) return;
    b.disabled = true;
    try { await fetch(b.dataset.post, { method: 'POST', body: new URLSearchParams(b.dataset.result ? { result: b.dataset.result } : {}) }); } catch (x) {}
    b.disabled = false; lastState = ''; refreshState();
  });
}

// ----- dialer -----
async function refreshLive() {
  const b = $('live');
  if (document.hidden || $('dash').hidden || b.contains(document.activeElement)) return;
  try { const r = await fetch('/live'); if (r.ok) b.innerHTML = await r.text(); } catch (e) {}
}
setInterval(refreshLive, 3000);
$('dash').addEventListener('click', e => { if (e.target.id === 'hbb') { location.hash = 'headset'; connect(); } });
// Save forms in the background: a normal page load would disconnect the headset.
$('dash').addEventListener('submit', async e => {
  if (e.defaultPrevented) return;
  e.preventDefault();
  const f = e.target, b = f.querySelector('button'); b.disabled = true;
  try {
    const r = await fetch(f.action, { method: 'POST', body: new FormData(f) });
    const d = r.ok && new DOMParser().parseFromString(await r.text(), 'text/html').getElementById('dash');
    if (!d) throw Error();
    $('dash').innerHTML = d.innerHTML; banner(); scrollTo(0, 0);
  } catch (x) { b.disabled = false; $('oops').hidden = false; $('oops').textContent = 'That did not go through. Check your connection and try again.'; scrollTo(0, 0); }
});
banner(); screen();
