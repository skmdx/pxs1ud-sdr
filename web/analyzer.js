// SPDX-License-Identifier: Apache-2.0 OR MIT
'use strict';
const el = (id) => document.getElementById(id),
  num = (id) => Number(el(id).value);
const DEFAULT_BW_KHZ = { wfm: 180, nfm: 12, am: 10, usb: 2.7, lsb: 2.7 };
let sweep = false,
  running = null,
  sessionId = null,
  sweepGaps = [],
  trace = null,
  high = [],
  low = [],
  marks = [],
  nextMark = 0;
let historyRows = [],
  generation = 0,
  skipped = 0,
  acquired = 0,
  lastDetections = null;
let audioEnabled = false,
  audioCtx = null,
  gainNode = null,
  nextAudioTime = 0,
  activeSources = [],
  demodSyncTimer = null;
let view = null,
  suppressClickUntil = 0;

const presets = [
  ['Full', Number(el('hz').min), Number(el('hz').max)],
  ['FM', 76, 108],
  ['Air', 118, 137],
  ['VHF', 136, 222],
  ['UHF', 380, 476],
  ['TV', 470, 710],
  ['LTE', 850, 960],
];
for (const rate of [1, 1.2, 1.5, 2, 2.4, 3]) {
  el('subspans').append(new Option(rate.toFixed(1) + ' Msps FIR', String(rate * 1e6)));
}

function clampFreqMhz(mhz) {
  return Math.min(Number(el('hz').max), Math.max(Number(el('hz').min), mhz));
}

function offsetCenterMhz(targetMhz) {
  // Keep target signal off the center DC spike and avoid the 84-96 MHz sel=8 clock-shift zone when possible.
  const prof = el('profile').value;
  const off = prof === 'fir4' || num('profile') ? 0.35 : 1.0;
  let lo = clampFreqMhz(targetMhz + off);
  if (Math.abs(lo - targetMhz) < 0.1 || (lo >= 314 && lo < 356)) lo = clampFreqMhz(targetMhz - off);
  return lo;
}

function guessMode(mhz, bwHz) {
  if (mhz >= 76 && mhz <= 108) return 'wfm';
  if (mhz >= 118 && mhz <= 137) return 'am';
  if (bwHz && bwHz >= 90000 && mhz < 200) return 'wfm';
  return 'nfm';
}

function applyDemodMode(m) {
  el('demodMode').value = m;
  el('demodBw').value = DEFAULT_BW_KHZ[m] || 12;
}

function setCenter(mhz) {
  el('hz').value = clampFreqMhz(mhz).toFixed(6);
  if (running) start();
}

for (const [label, mhz, dmode, desc] of [
  ['FM802', 80.2, 'wfm', 'FM802'],
  ['NHK-FM', 88.1, 'wfm', 'NHK-FM 大阪'],
  ['伊丹 ATIS', 128.6, 'am', '伊丹空港 ATIS'],
  ['関空 ATIS', 127.85, 'am', '関西空港 ATIS'],
  ['伊丹 TWR', 118.1, 'am', '大阪(伊丹)タワー'],
  ['関空 TWR', 118.2, 'am', '関西タワー'],
  ['神戸 TWR', 118.5, 'am', '神戸タワー'],
  ['関西 DEP', 119.5, 'am', '関西デパーチャー (伊丹出発)'],
  ['関西 APP', 120.45, 'am', '関西アプローチ (伊丹到着)'],
  ['関西 APP2', 124.7, 'am', '関西アプローチ (補助)'],
  ['神戸 ACC', 123.9, 'am', '神戸コントロール N44 (阪神)'],
  ['神戸 ACC北', 133.55, 'am', '神戸コントロール N47 (近畿北部)'],
  ['緊急 121.5', 121.5, 'am', '航空緊急周波数'],
  ['2m', 145.0, 'nfm', 'アマチュア無線 2m'],
  ['70cm', 433.0, 'nfm', 'アマチュア無線 70cm'],
]) {
  const b = document.createElement('button');
  b.textContent = label;
  b.title = desc + ' · ' + mhz.toFixed(3) + ' MHz ' + dmode.toUpperCase();
  b.onclick = () => {
    applyDemodMode(dmode);
    el('demodHz').value = mhz.toFixed(4);
    if (audioEnabled) ensureAudio();
    setCenter(offsetCenterMhz(mhz));
  };
  el('stations').append(b);
}
el('down').onclick = () => setCenter(num('hz') - num('increment'));
el('up').onclick = () => setCenter(num('hz') + num('increment'));
for (const [label, a, b] of presets) {
  const button = document.createElement('button');
  button.textContent = label + ' ' + a + '–' + b;
  button.onclick = () => {
    el('lo').value = a;
    el('hi').value = b;
    if (running) start();
  };
  el('presets').append(button);
}

function ensureAudio() {
  if (!audioCtx) {
    const Ctor = window.AudioContext || window.webkitAudioContext;
    if (!Ctor) throw Error('このブラウザは Web Audio API に対応していません');
    audioCtx = new Ctor({ sampleRate: 48000 });
    gainNode = audioCtx.createGain();
    gainNode.gain.value = num('volume') / 100;
    gainNode.connect(audioCtx.destination);
    nextAudioTime = 0;
  }
  if (audioCtx.state === 'suspended') audioCtx.resume();
}

function flushAudio() {
  for (const src of activeSources) {
    try {
      src.stop();
    } catch {}
  }
  activeSources = [];
  nextAudioTime = 0;
}

function playAudio(rate, b64) {
  if (!audioEnabled || !audioCtx) return;
  if (audioCtx.state === 'suspended') audioCtx.resume();
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  const pcm = new Int16Array(bytes.buffer);
  if (!pcm.length) return;
  const buf = audioCtx.createBuffer(1, pcm.length, rate);
  const ch = buf.getChannelData(0);
  for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 32768;
  const src = audioCtx.createBufferSource();
  src.buffer = buf;
  src.connect(gainNode);
  const now = audioCtx.currentTime;
  if (nextAudioTime < now + 0.015 || nextAudioTime > now + 0.35) {
    nextAudioTime = now + 0.07;
  }
  src.start(nextAudioTime);
  nextAudioTime += buf.duration;
  activeSources.push(src);
  src.onended = () => {
    const idx = activeSources.indexOf(src);
    if (idx >= 0) activeSources.splice(idx, 1);
  };
}

function demodPayload() {
  return {
    enabled: audioEnabled,
    mode: el('demodMode').value,
    freq_hz: Math.round(num('demodHz') * 1e6),
    bw_hz: Math.round(num('demodBw') * 1e3),
    squelch_db: num('squelch'),
  };
}

async function syncDemod() {
  if (!running || sweep || !sessionId) return;
  const f = num('demodHz') * 1e6;
  if (trace && audioEnabled) {
    const span = trace.df * (trace.db.length - 1);
    if (f < trace.lo + 0.03 * span || f > trace.lo + 0.97 * span) {
      setCenter(offsetCenterMhz(f / 1e6));
      return;
    }
  }
  try {
    await fetch('/demod', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign({ session: sessionId }, demodPayload())),
    });
  } catch {}
  draw();
}

function scheduleDemodSync() {
  clearTimeout(demodSyncTimer);
  demodSyncTimer = setTimeout(syncDemod, 45);
}

function setAudioUi(enabled) {
  audioEnabled = enabled;
  el('audioToggle').setAttribute('aria-pressed', String(enabled));
  el('audioToggle').textContent = enabled ? '音声 ON' : '音声 OFF';
  if (!enabled) {
    flushAudio();
    el('audioMeter').textContent = 'ミュート';
  }
  draw();
}

function updateSweepUi() {
  const cleanSweep = sweep && el('clean').checked;
  el('stepWrap').hidden = cleanSweep;
  el('banksWrap').hidden = cleanSweep;
  if (cleanSweep) el('corr').checked = true;
}

function stop() {
  generation++;
  if (running) running.abort();
  running = null;
  sessionId = null;
  flushAudio();
  el('status').textContent = '停止';
  if (!audioEnabled) el('audioMeter').textContent = '待機';
}

function mode(value) {
  stop();
  sweep = value;
  el('liveFields').hidden = value;
  el('audioBar').hidden = value;
  el('sweepFields').hidden = !value;
  el('pickMode').hidden = !value;
  el('subspans').disabled = value;
  if (value && num('profile')) el('profile').value = 'raw12';
  el('liveMode').setAttribute('aria-pressed', String(!value));
  el('sweepMode').setAttribute('aria-pressed', String(value));
  updateSweepUi();
  updateAdvMeta();
}

function renderDetections(info) {
  lastDetections = info;
  const box = el('detectionsBox'),
    list = el('detList');
  list.textContent = '';
  if (!info || !info.signals) {
    box.hidden = true;
    return;
  }
  const counts = Object.entries(info.rejected_counts || {})
    .map(([k, v]) => k + '=' + v)
    .join(', ');
  el('detSummary').textContent =
    '検出された実波: ' +
    info.signals.length +
    ' 件　/　自動除外: ' +
    info.rejected_total +
    ' 件' +
    (counts ? ' (' + counts + ')' : '');
  for (const s of info.signals) {
    const btn = document.createElement('button');
    btn.className = 'det-pill';
    const bwText = s.bw_hz >= 1e6 ? (s.bw_hz / 1e6).toFixed(2) + ' MHz' : (s.bw_hz / 1e3).toFixed(1) + ' kHz';
    btn.textContent = (s.freq_hz / 1e6).toFixed(4) + ' MHz (+' + s.snr_db.toFixed(1) + ' dB · ' + bwText + ')';
    btn.onclick = () => jumpToListen(s.freq_hz / 1e6, s.bw_hz);
    list.append(btn);
  }
  box.hidden = false;
}

function jumpToListen(mhz, bwHz) {
  try {
    ensureAudio();
  } catch (e) {
    el('status').textContent = e.message;
  }
  mode(false);
  applyDemodMode(guessMode(mhz, bwHz));
  el('demodHz').value = clampFreqMhz(mhz).toFixed(6);
  el('hz').value = offsetCenterMhz(mhz).toFixed(6);
  setAudioUi(true);
  start(true);
}

function updateAdvMeta() {
  const sel = el('profile');
  const prof = sel.options[sel.selectedIndex] ? sel.options[sel.selectedIndex].textContent : sel.value;
  el('advMeta').textContent =
    prof + ' · FFT ' + el('fft').value + ' · 平均 ' + el('avg').value + ' · ' + el('ref').value + '/' + el('range').value + ' dB';
  const isStride = sel.value === 'stride';
  el('decim').disabled = el('shift').disabled = !isStride;
  el('decimWrap').hidden = el('shiftWrap').hidden = !isStride;
}

function reset() {
  trace = null;
  view = null;
  high = [];
  low = [];
  marks = [];
  nextMark = 0;
  historyRows = [];
  sweepGaps = [];
  renderDetections(null);
  el('markers').textContent = 'A —　 B —';
  el('gaps').textContent = sweep
    ? '斜線部は VCO 未ロック区間（自動スキップ）'
    : 'タップ: 復調移動/マーカ · ピンチ/ホイール: ズーム · ドラッグ: 移動';
  updateZoomUi();
  draw();
}

function message(m) {
  if (m.event === 'error') throw Error(m.reason);
  if (m.event === 'busy') throw Error('デバイス使用中: 他のクライアントを終了してから開始してください');
  if (m.event === 'audio') {
    playAudio(m.rate, m.pcm);
    el('audioMeter').textContent =
      m.level_db.toFixed(0) + 'dB ' + (m.open ? 'OPEN' : 'SQ');
    return;
  }
  if (m.event === 'detections') {
    renderDetections(m);
    return;
  }
  if (m.event === 'skip') {
    skipped++;
    el('status').textContent = (m.hz / 1e6).toFixed(3) + ' MHz · ' + m.reason;
    el('gaps').textContent = '斜線部は VCO 未ロック区間（自動スキップ）';
    return;
  }
  if (m.event === 'terminal') acquired++;
  if (m.event === 'start') {
    el('status').textContent =
      (m.clean ? 'クリーン掃引 · ' : '') +
      m.profile +
      ' · ' +
      (m.span_hz / 1e6).toFixed(3) +
      ' Msps · ' +
      (m.hz / 1e6).toFixed(3) +
      ' MHz';
    return;
  }
  if (m.event !== 'spectrum') return;
  const firstFrame = !trace;
  trace = m;
  if (firstFrame || (m.clean && !m.provisional)) updateZoomUi();
  if (m.clean && !m.provisional) {
    // Replace provisional preview holds with the finalized Dual-LO cleaned spectrum.
    high = m.db.map((v) => (v === null ? -Infinity : v));
    low = m.db.map((v) => (v === null ? Infinity : v));
    historyRows = [m.db];
    draw();
    return;
  }
  if (!high.length || high.length !== m.db.length) {
    high = Array(m.db.length).fill(-Infinity);
    low = Array(m.db.length).fill(Infinity);
  }
  for (let i = 0; i < m.db.length; i++) {
    if (m.db[i] !== null) {
      high[i] = Math.max(high[i], m.db[i]);
      low[i] = Math.min(low[i], m.db[i]);
    }
  }
  historyRows.unshift(m.db);
  if (historyRows.length > 100) historyRows.pop();
  draw();
}

async function start(jumping = false) {
  const replacing = jumping === true || Boolean(running);
  stop();
  reset();
  const id = generation,
    controller = new AbortController();
  running = controller;
  const profile = el('profile').value;
  const clean = el('clean').checked;
  const cmd = {
    op: sweep ? 'sweep' : 'stream',
    profile: sweep && clean && (profile === 'raw12' || profile === 'full12' || profile === 'stride') ? 'auto' : profile,
    fft: sweep && clean ? Math.max(4096, num('fft')) : num('fft'),
    average: num('avg'),
    if_correction: el('corr').checked,
    clean,
  };
  if (!sweep) {
    sessionId = 's' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
    cmd.session = sessionId;
    cmd.demod = demodPayload();
    if (num('profile')) cmd.subspan = num('profile');
  }
  if (profile === 'stride' && !(sweep && clean)) {
    cmd.decim = num('decim');
    cmd.shift = num('shift');
  }
  if (sweep) {
    Object.assign(cmd, {
      start_hz: Math.round(num('lo') * 1e6),
      stop_hz: Math.round(num('hi') * 1e6),
      step_hz: Math.round(num('step') * 1e6),
      banks: num('banks'),
    });
  } else {
    cmd.hz = Math.round(num('hz') * 1e6);
  }
  try {
    let retryUntil = replacing ? performance.now() + 2300 : 0;
    for (;;) {
      acquired = skipped = 0;
      el('status').textContent = '接続中…';
      const res = await fetch('/measure', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(cmd),
        signal: controller.signal,
      });
      if (!res.ok) throw Error('HTTP ' + res.status);
      const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
      let text = '',
        again = false,
        ended = false;
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        text += value;
        let newline;
        while ((newline = text.indexOf('\n')) >= 0) {
          const m = JSON.parse(text.slice(0, newline));
          text = text.slice(newline + 1);
          if (m.event === 'busy' && performance.now() < retryUntil) {
            again = true;
            continue;
          }
          if (m.event === 'end') ended = true;
          if (m.event === 'gaps') {
            sweepGaps = m.ranges;
            continue;
          }
          message(m);
        }
      }
      if (!again && !ended) throw Error('データの受信途中で接続が切れました');
      if (!again && !(sweep && el('repeat').checked)) break;
      if (ended) retryUntil = performance.now() + 2300;
      await new Promise((r) => setTimeout(r, again ? 180 : 100));
    }
    if (sweep && clean && lastDetections) {
      el('status').textContent =
        'クリーンスイープ完了 · 実波 ' +
        lastDetections.signals.length +
        ' 件 / 除外 ' +
        lastDetections.rejected_total +
        ' 件';
    } else {
      el('status').textContent = 'スイープ完了 · ' + acquired + ' 点取得 / ' + skipped + ' 点スキップ';
    }
  } catch (e) {
    if (!controller.signal.aborted) el('status').textContent = e.message;
  } finally {
    if (id === generation) {
      running = null;
      sessionId = null;
    }
  }
}

function plotMargins(w) {
  return w < 520 ? { left: 34, right: 8 } : { left: 52, right: 18 };
}

function fullRange() {
  if (!trace || trace.db.length < 2) return null;
  const span = trace.df * (trace.db.length - 1);
  return { lo: trace.lo, hi: trace.lo + span, span };
}

function minViewSpan(full) {
  return Math.min(full.span, Math.max(trace.df * 16, full.span / 64));
}

function visibleRange() {
  const full = fullRange();
  if (!full || !view) return full;
  const span = Math.max(minViewSpan(full), Math.min(full.span, view.hi - view.lo));
  if (span >= full.span * 0.995) return full;
  const lo = Math.max(full.lo, Math.min(full.hi - span, view.lo));
  return { lo, hi: lo + span, span };
}

function updateZoomUi() {
  const full = fullRange(),
    vis = visibleRange();
  const ratio = full && vis ? full.span / vis.span : 1;
  const zoomed = ratio > 1.005;
  const maxed = Boolean(full && vis && vis.span <= minViewSpan(full) * 1.01);
  el('zoomReset').textContent = zoomed
    ? (ratio >= 10 ? String(Math.round(ratio)) : ratio.toFixed(1).replace(/\.0$/, '')) + '×'
    : '1×';
  el('zoomReset').disabled = !zoomed;
  el('zoomOut').disabled = !zoomed;
  el('zoomIn').disabled = !full || maxed;
  el('zoomReset').dataset.zoomed = String(zoomed);
  el('graphCard').dataset.zoomed = String(zoomed);
}

function setView(lo, hi) {
  const full = fullRange();
  if (!full) return;
  const span = Math.max(minViewSpan(full), Math.min(full.span, hi - lo));
  if (span >= full.span * 0.995) {
    view = null;
  } else {
    const clampedLo = Math.max(full.lo, Math.min(full.hi - span, lo));
    view = { lo: clampedLo, hi: clampedLo + span };
  }
  updateZoomUi();
  draw();
}

function zoomAt(factor, anchorHz) {
  const vis = visibleRange();
  if (!vis) return;
  const anchor =
    anchorHz === undefined || anchorHz === null
      ? (vis.lo + vis.hi) / 2
      : Math.max(vis.lo, Math.min(vis.hi, anchorHz));
  const t = (anchor - vis.lo) / vis.span;
  const newSpan = vis.span / factor;
  setView(anchor - t * newSpan, anchor + (1 - t) * newSpan);
}

function panByPx(dxPx, canvasEl) {
  const vis = visibleRange();
  if (!vis || !view) return;
  const w = canvasEl.clientWidth,
    { left, right } = plotMargins(w),
    pw = Math.max(1, w - left - right);
  const shift = -(dxPx / pw) * vis.span;
  setView(vis.lo + shift, vis.hi + shift);
}

function pxToFreq(clientX, canvasEl) {
  const vis = visibleRange();
  if (!vis) return null;
  const rect = canvasEl.getBoundingClientRect(),
    { left, right } = plotMargins(rect.width),
    pw = Math.max(1, rect.width - left - right);
  const t = Math.max(0, Math.min(1, (clientX - rect.left - left) / pw));
  return vis.lo + t * vis.span;
}

function visibleBinSlice() {
  const vis = visibleRange();
  if (!vis) return [0, 0];
  const n = trace.db.length;
  const i0 = Math.max(0, Math.floor((vis.lo - trace.lo) / trace.df));
  const i1 = Math.min(n - 1, Math.ceil((vis.hi - trace.lo) / trace.df));
  return [i0, i1];
}

function draw() {
  const c = el('spectrum'),
    wf = el('waterfall'),
    w = c.clientWidth,
    h = c.clientHeight,
    wh = wf.clientHeight;
  if (!w || !h) return;
  const { left, right } = plotMargins(w),
    narrow = w < 520,
    top = 8,
    bottom = h - 22,
    pw = Math.max(1, w - left - right),
    ph = Math.max(1, bottom - top);
  const dpr = devicePixelRatio || 1;
  for (const [cn, ch] of [
    [c, h],
    [wf, wh],
  ]) {
    if (cn.width !== Math.round(w * dpr) || cn.height !== Math.round(ch * dpr)) {
      cn.width = Math.round(w * dpr);
      cn.height = Math.round(ch * dpr);
    }
    cn.getContext('2d').setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  const g = c.getContext('2d'),
    z = wf.getContext('2d');
  g.clearRect(0, 0, w, h);
  z.clearRect(0, 0, w, wh);
  let ref = num('ref'),
    range = Math.max(1, num('range'));
  const y = (v) => top + ((ref - v) * ph) / range;
  g.font = (narrow ? '10px' : '11px') + ' monospace';
  g.textAlign = 'right';
  for (let j = 0; j <= 4; j++) {
    const yy = top + (ph * j) / 4;
    g.strokeStyle = '#33414b';
    g.beginPath();
    g.moveTo(left, yy);
    g.lineTo(w - right, yy);
    g.stroke();
    g.fillStyle = '#abbec5';
    g.fillText((ref - (range * j) / 4).toFixed(0), left - 4, yy + 4);
  }
  const vis = visibleRange();
  if (!trace || !vis) return;
  const n = trace.db.length,
    xFreq = (f) => left + ((f - vis.lo) / vis.span) * pw,
    x = (i) => xFreq(trace.lo + i * trace.df);
  const ticks = narrow ? 2 : 4,
    decimals = vis.span > 100e6 ? 1 : vis.span < 2e6 ? 4 : 3;
  for (let j = 0; j <= ticks; j++) {
    const px = left + (pw * j) / ticks;
    g.fillStyle = '#abbec5';
    g.textAlign = j === 0 ? 'left' : j === ticks ? 'right' : 'center';
    g.fillText(((vis.lo + (j * vis.span) / ticks) / 1e6).toFixed(decimals), px, h - 6);
  }
  g.textAlign = 'left';
  g.save();
  g.beginPath();
  g.rect(left, top, pw, ph);
  g.clip();
  if (sweep)
    for (const [a, b] of sweepGaps) {
      const l = xFreq(a),
        r = xFreq(b);
      if (r < left || l > w - right) continue;
      g.fillStyle = '#9e705b40';
      g.fillRect(l, top, r - l, ph);
      g.save();
      g.beginPath();
      g.rect(l, top, r - l, ph);
      g.clip();
      g.strokeStyle = '#805e50';
      for (let p = Math.max(left, l) - ph; p < Math.min(w, r); p += 10) {
        g.beginPath();
        g.moveTo(p, bottom);
        g.lineTo(p + ph, top);
        g.stroke();
      }
      g.restore();
    }
  // Draw demodulation passband overlay in live mode.
  if (!sweep) {
    const df = num('demodHz') * 1e6,
      bw = num('demodBw') * 1e3;
    const x0 = xFreq(df - bw / 2),
      x1 = xFreq(df + bw / 2),
      xc = xFreq(df);
    if (x1 >= left && x0 <= w - right) {
      g.fillStyle = audioEnabled ? '#60d5f52b' : '#60d5f514';
      g.fillRect(x0, top, Math.max(2, x1 - x0), ph);
      g.strokeStyle = audioEnabled ? '#60d5f5' : '#60d5f577';
      g.beginPath();
      g.moveTo(xc, top);
      g.lineTo(xc, bottom);
      g.stroke();
      if (xc >= left && xc <= w - right) {
        g.fillStyle = audioEnabled ? '#60d5f5' : '#60d5f599';
        g.fillText(el('demodMode').value.toUpperCase(), xc + 4, top + 24);
      }
    }
  }
  const [i0Raw, i1Raw] = visibleBinSlice();
  const i0 = Math.max(0, i0Raw - 1),
    i1 = Math.min(n - 1, i1Raw + 1);
  for (const [data, color, id] of [
    [high, '#e7b576', 'showMax'],
    [low, '#92bbef', 'showMin'],
    [trace.db, '#82e3b3', 'showLive'],
  ]) {
    if (!el(id).checked || !data.length) continue;
    g.strokeStyle = color;
    g.beginPath();
    let move = true;
    for (let i = i0; i <= i1; i++) {
      const v = data[i];
      if (!Number.isFinite(v)) {
        move = true;
        continue;
      }
      if (move) g.moveTo(x(i), y(v));
      else g.lineTo(x(i), y(v));
      move = false;
    }
    g.stroke();
  }
  // Highlight detected real signals on clean sweep trace.
  if (sweep && lastDetections && lastDetections.signals) {
    g.fillStyle = '#60d5f5cc';
    for (const s of lastDetections.signals) {
      const px = xFreq(s.freq_hz);
      if (px >= left && px <= w - right) {
        g.fillRect(px - 1, top, 2, 7);
      }
    }
  }
  marks.forEach((m, j) => {
    const px = xFreq(m.f);
    if (px < left - 2 || px > w - right + 2) return;
    g.fillStyle = ['#f3ce89', '#aacdf1'][j];
    g.fillRect(px, top, 1, ph);
    g.fillText('AB'[j], px + 4, top + 12);
  });
  g.restore();
  const cols = Math.max(1, Math.floor(pw)),
    rows = historyRows.length;
  if (!rows) return;
  const colBins = new Int32Array(cols);
  for (let k = 0; k < cols; k++) {
    const f = vis.lo + (k * vis.span) / Math.max(1, cols - 1);
    colBins[k] = Math.max(0, Math.min(n - 1, Math.round((f - trace.lo) / trace.df)));
  }
  const img = new ImageData(cols, rows);
  for (let j = 0; j < rows; j++) {
    const row = historyRows[j];
    for (let k = 0; k < cols; k++) {
      const v = row[colBins[k]],
        t = v === null || v === undefined ? 0 : Math.max(0, Math.min(1, 1 + (v - ref) / range)),
        idx = (j * cols + k) * 4;
      img.data[idx] = 10 + 230 * t ** 3;
      img.data[idx + 1] = 20 + 200 * t;
      img.data[idx + 2] = 34 + 85 * Math.sin(t * Math.PI);
      img.data[idx + 3] = 255;
    }
  }
  const tile = document.createElement('canvas');
  tile.width = cols;
  tile.height = rows;
  tile.getContext('2d').putImageData(img, 0, 0);
  z.drawImage(tile, left, 0, pw, (wh * rows) / 100);
}

function graphPoint(e) {
  const vis = visibleRange();
  if (!vis) return -1;
  const w = el('spectrum').clientWidth,
    { left, right } = plotMargins(w),
    pw = Math.max(1, w - left - right);
  const f = vis.lo + ((e.offsetX - left) / pw) * vis.span;
  const i = Math.round((f - trace.lo) / trace.df);
  return i >= 0 && i < trace.db.length ? i : -1;
}
el('spectrum').ondblclick = (e) => {
  if (!trace || sweep || performance.now() < suppressClickUntil) return;
  const i = graphPoint(e);
  if (i >= 0) setCenter((trace.lo + i * trace.df) / 1e6);
};

function attachGraphGestures(cn) {
  cn.addEventListener(
    'wheel',
    (e) => {
      if (!trace) return;
      e.preventDefault();
      const anchor = pxToFreq(e.clientX, cn);
      const factor = Math.max(0.5, Math.min(2.0, Math.exp(-e.deltaY * 0.0025)));
      zoomAt(factor, anchor);
    },
    { passive: false },
  );

  // Mouse drag pan when zoomed in.
  cn.addEventListener('mousedown', (e) => {
    if (e.button !== 0 || !trace || !view) return;
    let startX = e.clientX,
      lastX = e.clientX,
      moved = false;
    const onMove = (ev) => {
      if (!moved && Math.abs(ev.clientX - startX) > 4) {
        moved = true;
        el('graphCard').dataset.dragging = 'true';
      }
      if (moved) {
        panByPx(ev.clientX - lastX, cn);
        lastX = ev.clientX;
      }
    };
    const onUp = () => {
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
      delete el('graphCard').dataset.dragging;
      if (moved) suppressClickUntil = performance.now() + 250;
    };
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
  });

  // Touch pinch-to-zoom (2 fingers) and horizontal pan (1 finger while zoomed).
  let pinch = null,
    pan = null;
  cn.addEventListener(
    'touchstart',
    (e) => {
      if (!trace) return;
      if (e.touches.length === 2) {
        e.preventDefault();
        pan = null;
        const [a, b] = e.touches;
        pinch = {
          dist: Math.max(1, Math.hypot(b.clientX - a.clientX, b.clientY - a.clientY)),
          midX: (a.clientX + b.clientX) / 2,
        };
        el('graphCard').dataset.dragging = 'true';
      } else if (e.touches.length === 1 && view) {
        const t = e.touches[0];
        pan = { startX: t.clientX, startY: t.clientY, lastX: t.clientX, locked: false, vertical: false };
      }
    },
    { passive: false },
  );
  cn.addEventListener(
    'touchmove',
    (e) => {
      if (!trace) return;
      if (pinch && e.touches.length === 2) {
        e.preventDefault();
        const [a, b] = e.touches;
        const dist = Math.max(1, Math.hypot(b.clientX - a.clientX, b.clientY - a.clientY));
        const midX = (a.clientX + b.clientX) / 2;
        if (view) panByPx(midX - pinch.midX, cn);
        zoomAt(dist / pinch.dist, pxToFreq(midX, cn));
        pinch.dist = dist;
        pinch.midX = midX;
        suppressClickUntil = performance.now() + 300;
      } else if (pan && e.touches.length === 1) {
        const t = e.touches[0];
        const dx = t.clientX - pan.startX,
          dy = t.clientY - pan.startY;
        if (!pan.locked && !pan.vertical && Math.hypot(dx, dy) > 6) {
          if (Math.abs(dx) >= Math.abs(dy)) {
            pan.locked = true;
            el('graphCard').dataset.dragging = 'true';
          } else {
            pan.vertical = true;
          }
        }
        if (pan.locked) {
          e.preventDefault();
          panByPx(t.clientX - pan.lastX, cn);
          pan.lastX = t.clientX;
          suppressClickUntil = performance.now() + 300;
        }
      }
    },
    { passive: false },
  );
  const endTouch = (e) => {
    if (pinch) suppressClickUntil = performance.now() + 300;
    if (e.touches.length < 2) pinch = null;
    if (e.touches.length === 0) {
      pan = null;
      delete el('graphCard').dataset.dragging;
    }
  };
  cn.addEventListener('touchend', endTouch);
  cn.addEventListener('touchcancel', endTouch);
}
attachGraphGestures(el('spectrum'));
attachGraphGestures(el('waterfall'));

function mark(i) {
  const f = trace.lo + i * trace.df,
    v = trace.db[i];
  if (v === null) return;
  marks[nextMark] = { f, v };
  nextMark = 1 - nextMark;
  el('markers').textContent =
    marks
      .map((m, j) => 'AB'[j] + ' ' + (m.f / 1e6).toFixed(6) + ' MHz  ' + m.v.toFixed(2) + ' dBFS/Hz')
      .join('    ') +
    (marks.length === 2
      ? '    Δ ' +
        ((marks[1].f - marks[0].f) / 1e6).toFixed(6) +
        ' MHz  ' +
        (marks[1].v - marks[0].v).toFixed(2) +
        ' dB'
      : '');
  draw();
}

function zoomButton(factor) {
  const vis = visibleRange();
  if (!vis) return;
  const df = num('demodHz') * 1e6;
  const anchor = !sweep && df >= vis.lo && df <= vis.hi ? df : (vis.lo + vis.hi) / 2;
  zoomAt(factor, anchor);
}
el('zoomIn').onclick = () => zoomButton(2);
el('zoomOut').onclick = () => zoomButton(0.5);
el('zoomReset').onclick = () => {
  view = null;
  updateZoomUi();
  draw();
};

el('peak').onclick = () => {
  if (!trace) return;
  const [i0, i1] = visibleBinSlice();
  let best = -1,
    bestVal = -Infinity;
  for (let i = i0; i <= i1; i++) {
    const v = trace.db[i];
    if (Number.isFinite(v) && v > bestVal) {
      bestVal = v;
      best = i;
    }
  }
  if (best >= 0) mark(best);
};
el('auto').onclick = () => {
  if (!trace) return;
  const [i0, i1] = visibleBinSlice();
  const levels = [];
  for (let i = i0; i <= i1; i++) {
    const v = trace.db[i];
    if (Number.isFinite(v)) levels.push(v);
  }
  if (!levels.length) return;
  const top = 5 * Math.ceil((Math.max(...levels) + 3) / 5);
  el('ref').value = top;
  el('range').value = Math.max(20, top - 5 * Math.floor(Math.min(...levels) / 5));
  updateAdvMeta();
  draw();
};
el('spectrum').onclick = (e) => {
  if (!trace || performance.now() < suppressClickUntil) return;
  const i = graphPoint(e);
  if (i < 0 || i >= trace.db.length) return;
  const f = trace.lo + i * trace.df;
  if (sweep && el('action').value === 'zoom') {
    mode(false);
    el('demodHz').value = clampFreqMhz(f / 1e6).toFixed(6);
    el('hz').value = offsetCenterMhz(f / 1e6).toFixed(6);
    applyDemodMode(guessMode(f / 1e6, 0));
    start(true);
    return;
  }
  if (!sweep && e.shiftKey) {
    setCenter(f / 1e6);
    return;
  }
  if (!sweep && audioEnabled) {
    el('demodHz').value = clampFreqMhz(f / 1e6).toFixed(6);
    syncDemod();
    return;
  }
  mark(i);
};

el('audioToggle').onclick = () => {
  if (!audioEnabled) {
    try {
      ensureAudio();
    } catch (e) {
      el('status').textContent = e.message;
      return;
    }
    setAudioUi(true);
    if (running) syncDemod();
    else start();
  } else {
    setAudioUi(false);
    if (running) syncDemod();
  }
};
el('demodMode').onchange = () => {
  el('demodBw').value = DEFAULT_BW_KHZ[el('demodMode').value] || 12;
  syncDemod();
};
el('demodHz').onchange = syncDemod;
el('demodBw').onchange = syncDemod;
el('squelch').oninput = () => {
  const v = num('squelch');
  el('squelchVal').textContent = v <= -120 ? 'OFF' : v + 'dB';
  scheduleDemodSync();
};
el('volume').oninput = () => {
  const v = num('volume');
  el('volumeVal').textContent = v + '%';
  if (gainNode) gainNode.gain.value = v / 100;
};

el('start').onclick = start;
el('stop').onclick = stop;
el('liveMode').onclick = () => mode(false);
el('sweepMode').onclick = () => mode(true);
el('clear').onclick = () => {
  if (trace) {
    high = trace.db.map((v) => v ?? -Infinity);
    low = trace.db.map((v) => v ?? Infinity);
    draw();
  }
};
el('clean').onchange = () => {
  updateSweepUi();
  if (running) start();
};
for (const id of ['ref', 'range', 'showLive', 'showMax', 'showMin'])
  el(id).oninput = () => {
    updateAdvMeta();
    draw();
  };
for (const id of ['hz', 'profile', 'decim', 'shift', 'fft', 'avg', 'corr', 'lo', 'hi', 'step', 'banks'])
  el(id).onchange = () => {
    updateAdvMeta();
    if (running) start();
  };
window.addEventListener('resize', draw);
updateSweepUi();
updateAdvMeta();
updateZoomUi();
draw();
