// SPDX-License-Identifier: Apache-2.0 OR MIT
'use strict';
const el = (id) => document.getElementById(id),
  num = (id) => Number(el(id).value);
const DEFAULT_BW_KHZ = { wfm: 180, nfm: 12, am: 6, usb: 2.7, lsb: 2.7 };
const PROFILE_SPAN_MHZ = { raw12: 12, raw14: 14.8, raw16: 16.27, raw19: 19.47, full12: 12, fir4: 6 };
let appMode = 'live',
  running = null,
  sessionId = null,
  trace = null,
  high = [],
  low = [],
  marks = [],
  nextMark = 0;
let dbScale = { ref: -60, range: 80 },
  sigmaScale = { ref: 50, range: 50 };
const isBandMode = () => appMode !== 'live',
  isEntropy = () => appMode === 'entropy';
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
  suppressClickUntil = 0,
  prevWideLpf = 0;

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

function activeSpanMhz() {
  const prof = el('profile').value;
  const sub = Number(prof);
  if (sub > 0) return sub / 1e6;
  if (prof === 'stride') return 12 / Math.max(1, num('decim') || 2);
  return PROFILE_SPAN_MHZ[prof] || 12;
}

function integerNGridMhz(mhz) {
  // True SMS2270 Integer-N (SD=0, 0x85200c[18:14]=0) step for a 12 MHz XTAL.
  if (mhz < 84) return 0.75; // Band 0: f_ref / 16
  if (mhz < 356) return 1.5; // Band 1 & 2: f_ref / 8
  return 24.0; // Band 3: f_ref * 2
}

function isIntegerNLoMhz(mhz) {
  const hz = Math.round(mhz * 1e6);
  const stepHz = Math.round(integerNGridMhz(mhz) * 1e6);
  return hz % stepHz === 0;
}

function loCandidateGridMhz(mhz) {
  // Coarse LO snap/probe grid including clean half-steps (SD=-4096) in Bands 0/1 and 1/8-steps in Band 3.
  if (mhz < 84) return 0.375;
  if (mhz < 150) return 0.75;
  if (mhz < 356) return 1.5;
  return 3.0;
}

function isSel8Profile() {
  const prof = el('profile').value;
  return !['raw14', 'raw16', 'raw19'].includes(prof);
}

function inSel8HarmonicCollision(mhz) {
  // 3*LO = m*SYSclk (180 MHz): 3*60=180 MHz and 3*120=360 MHz (missed by stock k*90 MHz shift).
  return (mhz >= 58.2 && mhz <= 61.8) || (mhz >= 117.8 && mhz <= 122.2);
}

function isNarrowLpf() {
  return num('lpf') >= 8;
}

function defaultNarrowLpf(dmode = el('demodMode').value) {
  return dmode === 'wfm' ? 11 : 8;
}

function narrowIfOffsetMhz(dmode = el('demodMode').value) {
  return dmode === 'wfm' ? 0.1 : 0.08;
}

function syncNarrowLpfForMode(dmode) {
  if (!isNarrowLpf()) return;
  const cur = num('lpf');
  if (dmode === 'wfm' && cur === 8) el('lpf').value = '11';
  else if (dmode !== 'wfm' && cur === 11) el('lpf').value = '8';
}

function updateNarrowUi() {
  const on = isNarrowLpf();
  el('narrowRx').setAttribute('aria-pressed', String(on));
  el('autoLo').disabled = on;
}

function offsetCenterMhz(targetMhz, preferredLoMhz = null) {
  // In ultra-narrow analog LPF mode (280..490 kHz), place the station at +80/+100 kHz IF.
  if (isNarrowLpf()) {
    const off = narrowIfOffsetMhz();
    let lo = clampFreqMhz(targetMhz - off);
    if (Math.abs(lo - targetMhz) < 0.05) lo = clampFreqMhz(targetMhz + off);
    return lo;
  }
  // Keep the demodulated signal away from the DC spike, avoid sel=8 3*LO=m*180 MHz clock-harmonic
  // collision bands, and snap to the PLL candidate grid (preferring SD=0 Integer-N on distance ties).
  const span = activeSpanMhz();
  const minMhz = Number(el('hz').min);
  const maxMhz = Number(el('hz').max);
  const avoidSel8 = isSel8Profile();
  if (
    preferredLoMhz !== null &&
    preferredLoMhz >= minMhz &&
    preferredLoMhz <= maxMhz &&
    Math.abs(preferredLoMhz - targetMhz) >= 0.15 &&
    Math.abs(preferredLoMhz - targetMhz) <= 0.43 * span &&
    !(avoidSel8 && inSel8HarmonicCollision(preferredLoMhz))
  ) {
    return preferredLoMhz;
  }
  const narrow = el('profile').value === 'fir4' || Boolean(num('profile'));
  const off = narrow ? Math.min(0.35, 0.32 * span) : 1.0;
  const minOff = Math.min(0.15, 0.15 * span);
  const maxOff = 0.42 * span;

  const pickGrid = (skipCollision) => {
    let best = null;
    let bestDist = Infinity;
    const grids = new Set([
      loCandidateGridMhz(targetMhz),
      loCandidateGridMhz(Math.max(minMhz, targetMhz - maxOff)),
      loCandidateGridMhz(Math.min(maxMhz, targetMhz + maxOff)),
    ]);
    for (const grid of grids) {
      const kLo = Math.ceil((Math.max(minMhz, targetMhz - maxOff)) / grid);
      const kHi = Math.floor((Math.min(maxMhz, targetMhz + maxOff)) / grid);
      for (let k = kLo; k <= kHi; k++) {
        const cand = k * grid;
        const d = Math.abs(cand - targetMhz);
        if (cand < minMhz || cand > maxMhz || d < minOff || d > maxOff) continue;
        if (loCandidateGridMhz(cand) !== grid) continue;
        if (skipCollision && inSel8HarmonicCollision(cand)) continue;
        const dist = Math.abs(d - off) + (isIntegerNLoMhz(cand) ? 0 : 0.005) + (cand < targetMhz ? 0.001 : 0);
        if (dist < bestDist) {
          best = cand;
          bestDist = dist;
        }
      }
    }
    return best;
  };

  if (avoidSel8) {
    const clean = pickGrid(true);
    if (clean !== null) return clean;
  }
  const anyGrid = pickGrid(false);
  if (anyGrid !== null) return anyGrid;
  let lo = clampFreqMhz(targetMhz + off);
  if (Math.abs(lo - targetMhz) < minOff) lo = clampFreqMhz(targetMhz - off);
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
  syncNarrowLpfForMode(m);
  updateNarrowUi();
}

function setCenter(mhz, autoLo = false) {
  el('hz').value = clampFreqMhz(mhz).toFixed(6);
  if (running) start(false, autoLo);
}

for (const [label, mhz, dmode, desc, prefLo] of [
  ['FM COCOLO', 76.5, 'wfm', 'FM COCOLO'],
  ['FM802', 80.2, 'wfm', 'FM802'],
  ['FM大阪', 85.1, 'wfm', 'FM大阪'],
  ['NHK-FM', 88.1, 'wfm', 'NHK-FM 大阪'],
  ['MBS', 90.6, 'wfm', 'MBSラジオ (ワイドFM)'],
  ['OBC', 91.9, 'wfm', 'ラジオ大阪 OBC (ワイドFM · クリーンLO 92.25 MHz)', 92.25],
  ['ABC', 93.3, 'wfm', 'ABCラジオ (ワイドFM · クリーンLO 92.25 MHz)', 92.25],
  ['伊丹 ATIS', 128.6, 'am', '伊丹空港 ATIS (高調波回避 LO 133.5 MHz)', 133.5],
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
    updateAdvMeta();
    if (audioEnabled) ensureAudio();
    setCenter(offsetCenterMhz(mhz, prefLo ?? null), !isNarrowLpf());
  };
  el('stations').append(b);
}
el('down').onclick = () => setCenter(num('hz') - num('increment'));
el('up').onclick = () => setCenter(num('hz') + num('increment'));
el('autoLo').onclick = () => {
  if (isNarrowLpf()) return;
  const target = num('demodHz');
  el('hz').value = offsetCenterMhz(target).toFixed(6);
  start(Boolean(running), true);
};
el('narrowRx').onclick = () => {
  const target = num('demodHz');
  if (isNarrowLpf()) {
    el('lpf').value = String(prevWideLpf);
  } else {
    prevWideLpf = num('lpf');
    el('lpf').value = String(defaultNarrowLpf());
  }
  updateNarrowUi();
  updateAdvMeta();
  setCenter(offsetCenterMhz(target), !isNarrowLpf());
};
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
  if (!running || isBandMode() || !sessionId) return;
  const f = num('demodHz') * 1e6;
  if (trace && audioEnabled) {
    const span = trace.df * (trace.db.length - 1);
    const loHz = num('hz') * 1e6;
    const narrow = isNarrowLpf();
    const outOfPassband = narrow
      ? Math.abs(f - loHz) > 140_000 || Math.abs(f - loHz) < 40_000
      : f < trace.lo + 0.15 * span || f > trace.lo + 0.85 * span;
    if (outOfPassband) {
      setCenter(offsetCenterMhz(f / 1e6), !narrow);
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
  const ent = isEntropy();
  const cleanSweep = appMode === 'sweep' && el('clean').checked;
  el('stepWrap').hidden = ent || cleanSweep;
  el('banksWrap').hidden = ent || cleanSweep;
  el('repeatWrap').hidden = ent;
  el('dwellWrap').hidden = !ent;
  el('zThreshWrap').hidden = !ent;
  el('singleLoWrap').hidden = !ent;
  if (cleanSweep || ent) el('corr').checked = true;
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

function mode(next) {
  stop();
  const prevEntropy = isEntropy();
  const nextEntropy = next === 'entropy';
  if (prevEntropy !== nextEntropy) {
    if (prevEntropy) sigmaScale = { ref: num('ref'), range: num('range') };
    else dbScale = { ref: num('ref'), range: num('range') };
    const target = nextEntropy ? sigmaScale : dbScale;
    el('ref').value = target.ref;
    el('range').value = target.range;
  }
  appMode = next;
  const band = isBandMode();
  el('liveFields').hidden = band;
  el('audioBar').hidden = band;
  el('sweepFields').hidden = !band;
  el('pickMode').hidden = !band;
  el('waterfall').hidden = nextEntropy;
  el('legendPsd').hidden = nextEntropy;
  el('legendEntropy').hidden = !nextEntropy;
  el('clear').hidden = nextEntropy;
  el('subspans').disabled = band;
  if (band && num('profile')) el('profile').value = 'raw12';
  if (band && isNarrowLpf()) {
    el('lpf').value = String(prevWideLpf);
    updateNarrowUi();
  }
  el('liveMode').setAttribute('aria-pressed', String(next === 'live'));
  el('sweepMode').setAttribute('aria-pressed', String(next === 'sweep'));
  el('entropyMode').setAttribute('aria-pressed', String(nextEntropy));
  updateSweepUi();
  if (prevEntropy !== nextEntropy) reset();
  updateAdvMeta();
  draw();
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
    (info.entropy ? '検出された低エントロピー波: ' : '検出された実波: ') +
    info.signals.length +
    ' 件　/　自動除外: ' +
    info.rejected_total +
    ' 件' +
    (counts ? ' (' + counts + ')' : '');
  for (const s of info.signals) {
    const btn = document.createElement('button');
    btn.className = info.entropy && s.lo_hits === 1 ? 'det-pill det-burst' : 'det-pill';
    const bwText = s.bw_hz >= 1e6 ? (s.bw_hz / 1e6).toFixed(2) + ' MHz' : (s.bw_hz / 1e3).toFixed(1) + ' kHz';
    if (info.entropy) {
      const pkSign = s.peak_snr_db >= 0 ? '+' : '';
      btn.textContent =
        (s.freq_hz / 1e6).toFixed(4) +
        ' MHz (' +
        s.z_t.toFixed(1) +
        'σ · ' +
        pkSign +
        s.peak_snr_db.toFixed(1) +
        'd · ' +
        bwText +
        (s.lo_hits === 1 ? ' · 1LO' : '') +
        ')';
      btn.title =
        'Z_t=' +
        s.z_t.toFixed(1) +
        'σ, H_t=' +
        s.h_t.toFixed(4) +
        ', Mean=' +
        s.mean_snr_db.toFixed(1) +
        'dB, Peak=' +
        s.peak_snr_db.toFixed(1) +
        'dB, Duty=' +
        s.duty_pct.toFixed(1) +
        '%, LOs=' +
        s.lo_hits +
        '/' +
        s.lo_cov +
        ' (' +
        s.kind +
        ')';
    } else {
      btn.textContent = (s.freq_hz / 1e6).toFixed(4) + ' MHz (+' + s.snr_db.toFixed(1) + ' dB · ' + bwText + ')';
    }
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
  mode('live');
  applyDemodMode(guessMode(mhz, bwHz));
  el('demodHz').value = clampFreqMhz(mhz).toFixed(6);
  el('hz').value = offsetCenterMhz(mhz).toFixed(6);
  setAudioUi(true);
  start(true, true);
}

function updateAdvMeta() {
  const sel = el('profile');
  const prof = sel.options[sel.selectedIndex] ? sel.options[sel.selectedIndex].textContent : sel.value;
  const lpfSel = el('lpf');
  const lpfTag =
    num('lpf') > 0 && lpfSel.options[lpfSel.selectedIndex]
      ? ' · LPF ' + lpfSel.options[lpfSel.selectedIndex].textContent
      : '';
  if (isEntropy()) {
    const entProf = ['fir4', 'raw16', 'raw19'].includes(sel.value) ? prof : 'raw14 (自動)';
    const entFft = Math.max(8192, num('fft'));
    el('advMeta').textContent =
      entProf +
      lpfTag +
      ' · FFT ' +
      entFft +
      ' · 滞在 ' +
      num('dwell').toFixed(1) +
      's · Z>=' +
      num('zThresh').toFixed(1) +
      'σ · ' +
      el('ref').value +
      '/' +
      el('range').value +
      ' σ';
  } else {
    el('advMeta').textContent =
      prof +
      lpfTag +
      ' · FFT ' +
      el('fft').value +
      ' · 平均 ' +
      el('avg').value +
      ' · ' +
      el('ref').value +
      '/' +
      el('range').value +
      ' dB';
  }
  const isStride = sel.value === 'stride' && !isEntropy();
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
  renderDetections(null);
  el('markers').textContent = 'A —　 B —';
  updateZoomUi();
  draw();
}

function message(m) {
  if (m.event === 'error') throw Error(m.reason);
  if (m.event === 'recover') {
    el('status').textContent = '自動再接続中 (' + (m.count || 1) + ') · ' + (m.reason || 'overrun');
    return;
  }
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
  if (m.event === 'progress') {
    el('status').textContent =
      'エントロピー [' +
      m.step +
      '/' +
      m.steps +
      '] ' +
      (m.hz / 1e6).toFixed(3) +
      ' MHz · ' +
      m.elapsed_s.toFixed(1) +
      '/' +
      m.dwell_s.toFixed(1) +
      's';
    return;
  }
  if (m.event === 'skip') {
    skipped++;
    el('status').textContent = (m.hz / 1e6).toFixed(3) + ' MHz · ' + m.reason;
    return;
  }
  if (m.event === 'terminal') acquired++;
  if (m.event === 'start') {
    if (m.entropy) {
      el('status').textContent =
        'エントロピー [' +
        m.step +
        '/' +
        m.steps +
        '] ' +
        m.profile +
        ' · ' +
        (m.hz / 1e6).toFixed(3) +
        ' MHz (0.0/' +
        m.dwell_s.toFixed(1) +
        's)';
    } else {
      if (!isBandMode() && Number.isFinite(m.hz)) {
        el('hz').value = (m.hz / 1e6).toFixed(6);
      }
      el('status').textContent =
        (m.clean ? 'クリーン掃引 · ' : '') +
        m.profile +
        ' · ' +
        (m.span_hz / 1e6).toFixed(3) +
        ' Msps · ' +
        (m.hz / 1e6).toFixed(3) +
        ' MHz';
    }
    return;
  }
  if (m.event !== 'spectrum') return;
  const firstFrame = !trace;
  trace = m;
  if (firstFrame || (m.clean && !m.provisional)) updateZoomUi();
  if (m.entropy && !m.provisional) {
    let maxVal = (m.z_threshold || 5) * 2;
    for (const v of m.db) if (Number.isFinite(v) && v > maxVal) maxVal = v;
    const top = Math.min(120, Math.max(25, 10 * Math.ceil((maxVal * 1.1) / 10)));
    el('ref').value = top;
    el('range').value = top;
    sigmaScale = { ref: top, range: top };
    updateAdvMeta();
  }
  if (m.clean && !m.provisional) {
    // Replace provisional preview holds with the finalized Dual-LO cleaned spectrum.
    high = m.db.map((v) => (v === null ? -Infinity : v));
    low = m.db.map((v) => (v === null ? Infinity : v));
    historyRows = m.entropy ? [] : [m.db];
    draw();
    return;
  }
  if (m.entropy) {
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

async function start(jumping = false, autoLo = false) {
  const replacing = jumping === true || Boolean(running);
  stop();
  reset();
  const id = generation,
    controller = new AbortController();
  running = controller;
  const profile = el('profile').value;
  const clean = el('clean').checked;
  const ent = isEntropy();
  const swp = appMode === 'sweep';
  let cmd;
  if (ent) {
    cmd = {
      op: 'entropy',
      profile: ['fir4', 'raw16', 'raw19'].includes(profile) ? profile : 'auto',
      fft: Math.max(8192, num('fft')),
      start_hz: Math.round(num('lo') * 1e6),
      stop_hz: Math.round(num('hi') * 1e6),
      dwell_s: num('dwell'),
      z_threshold: num('zThresh'),
      include_single_lo: el('singleLo').checked,
    };
  } else {
    cmd = {
      op: swp ? 'sweep' : 'stream',
      profile: swp && clean && (profile === 'raw12' || profile === 'full12' || profile === 'stride') ? 'auto' : profile,
      fft: swp && clean ? Math.max(4096, num('fft')) : num('fft'),
      average: num('avg'),
      if_correction: el('corr').checked,
      clean,
    };
    if (!swp) {
      sessionId = 's' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
      cmd.session = sessionId;
      cmd.demod = demodPayload();
      if (autoLo && !isNarrowLpf()) cmd.auto_lo = true;
      if (num('profile')) cmd.subspan = num('profile');
    }
    if (profile === 'stride' && !(swp && clean)) {
      cmd.decim = num('decim');
      cmd.shift = num('shift');
    }
    if (swp) {
      Object.assign(cmd, {
        start_hz: Math.round(num('lo') * 1e6),
        stop_hz: Math.round(num('hi') * 1e6),
        step_hz: Math.round(num('step') * 1e6),
        banks: num('banks'),
      });
    } else {
      cmd.hz = Math.round(num('hz') * 1e6);
    }
  }
  cmd.pga = num('pga');
  cmd.lna = num('lna');
  cmd.mixer = num('mixer');
  cmd.lpf = num('lpf');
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
          message(m);
        }
      }
      if (!again && !ended) throw Error('データの受信途中で接続が切れました');
      if (!again && !(swp && el('repeat').checked)) break;
      if (ended) retryUntil = performance.now() + 2300;
      await new Promise((r) => setTimeout(r, again ? 180 : 100));
    }
    if (ent && lastDetections) {
      el('status').textContent =
        'エントロピー完了 · 実波 ' +
        lastDetections.signals.length +
        ' 件 / 除外 ' +
        lastDetections.rejected_total +
        ' 件' +
        (skipped ? ' / スキップ ' + skipped + ' 点' : '');
    } else if (swp && clean && lastDetections) {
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
  const wfVisible = !wf.hidden && wh > 0;
  for (const [cn, ch] of wfVisible ? [[c, h], [wf, wh]] : [[c, h]]) {
    if (cn.width !== Math.round(w * dpr) || cn.height !== Math.round(ch * dpr)) {
      cn.width = Math.round(w * dpr);
      cn.height = Math.round(ch * dpr);
    }
    cn.getContext('2d').setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  const g = c.getContext('2d'),
    z = wfVisible ? wf.getContext('2d') : null;
  g.clearRect(0, 0, w, h);
  if (z) z.clearRect(0, 0, w, wh);
  const sigmaMode = isEntropy() || Boolean(trace && trace.unit === 'sigma');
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
    const val = (ref - (range * j) / 4).toFixed(0);
    g.fillText(sigmaMode && j === 0 ? val + 'σ' : val, left - 4, yy + 4);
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
  // Draw demodulation passband overlay in live mode.
  if (!isBandMode()) {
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
  // Draw horizontal Z_t threshold guide line in entropy mode.
  if (sigmaMode && Number.isFinite(trace.z_threshold)) {
    const yt = y(trace.z_threshold);
    if (yt >= top && yt <= bottom) {
      g.save();
      g.strokeStyle = '#e7b576aa';
      g.setLineDash([4, 4]);
      g.beginPath();
      g.moveTo(left, yt);
      g.lineTo(w - right, yt);
      g.stroke();
      g.restore();
      g.fillStyle = '#e7b576';
      g.textAlign = 'right';
      g.fillText(Number(trace.z_threshold).toFixed(1) + 'σ', w - right - 4, Math.max(top + 11, yt - 3));
      g.textAlign = 'left';
    }
  }
  const [i0Raw, i1Raw] = visibleBinSlice();
  const i0 = Math.max(0, i0Raw - 1),
    i1 = Math.min(n - 1, i1Raw + 1);
  const series = sigmaMode
    ? [[trace.db, '#82e3b3', null]]
    : [
        [high, '#e7b576', 'showMax'],
        [low, '#92bbef', 'showMin'],
        [trace.db, '#82e3b3', 'showLive'],
      ];
  for (const [data, color, id] of series) {
    if ((id && !el(id).checked) || !data.length) continue;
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
  // Highlight detected real signals on clean sweep / entropy trace.
  if (isBandMode() && lastDetections && lastDetections.signals) {
    for (const s of lastDetections.signals) {
      const px = xFreq(s.freq_hz);
      if (px >= left && px <= w - right) {
        g.fillStyle = lastDetections.entropy && s.lo_hits === 1 ? '#e7b576dd' : '#60d5f5cc';
        g.fillRect(px - 1, top, 2, 8);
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
  if (!z) return;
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
  if (!trace || isBandMode() || performance.now() < suppressClickUntil) return;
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
  const sigma = Boolean(trace && trace.unit === 'sigma');
  marks[nextMark] = { f, v };
  nextMark = 1 - nextMark;
  el('markers').textContent =
    marks
      .map(
        (m, j) =>
          'AB'[j] +
          ' ' +
          (m.f / 1e6).toFixed(6) +
          ' MHz  ' +
          (sigma ? m.v.toFixed(1) + 'σ' : m.v.toFixed(2) + ' dBFS/Hz')
      )
      .join('    ') +
    (marks.length === 2
      ? '    Δ ' +
        ((marks[1].f - marks[0].f) / 1e6).toFixed(6) +
        ' MHz  ' +
        (sigma ? (marks[1].v - marks[0].v).toFixed(1) + 'σ' : (marks[1].v - marks[0].v).toFixed(2) + ' dB')
      : '');
  draw();
}

function zoomButton(factor) {
  const vis = visibleRange();
  if (!vis) return;
  const df = num('demodHz') * 1e6;
  const anchor = !isBandMode() && df >= vis.lo && df <= vis.hi ? df : (vis.lo + vis.hi) / 2;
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
  if (trace.unit === 'sigma') {
    const peak = Math.max(...levels, Number(trace.z_threshold || 5) * 2);
    const top = Math.max(20, 10 * Math.ceil((peak * 1.1) / 10));
    el('ref').value = top;
    el('range').value = top;
    sigmaScale = { ref: top, range: top };
  } else {
    const top = 5 * Math.ceil((Math.max(...levels) + 3) / 5);
    el('ref').value = top;
    el('range').value = Math.max(20, top - 5 * Math.floor(Math.min(...levels) / 5));
  }
  updateAdvMeta();
  draw();
};
el('spectrum').onclick = (e) => {
  if (!trace || performance.now() < suppressClickUntil) return;
  const i = graphPoint(e);
  if (i < 0 || i >= trace.db.length) return;
  const f = trace.lo + i * trace.df;
  if (isBandMode() && el('action').value === 'zoom') {
    mode('live');
    el('demodHz').value = clampFreqMhz(f / 1e6).toFixed(6);
    el('hz').value = offsetCenterMhz(f / 1e6).toFixed(6);
    applyDemodMode(guessMode(f / 1e6, 0));
    start(true);
    return;
  }
  if (!isBandMode() && e.shiftKey) {
    setCenter(f / 1e6);
    return;
  }
  if (!isBandMode() && audioEnabled) {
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
  const dmode = el('demodMode').value;
  el('demodBw').value = DEFAULT_BW_KHZ[dmode] || 12;
  const prevLpf = num('lpf');
  syncNarrowLpfForMode(dmode);
  updateNarrowUi();
  updateAdvMeta();
  if (isNarrowLpf()) {
    const wantLo = offsetCenterMhz(num('demodHz'));
    if (num('lpf') !== prevLpf || Math.abs(wantLo - num('hz')) > 0.01) {
      setCenter(wantLo, false);
      return;
    }
  }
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
el('liveMode').onclick = () => mode('live');
el('sweepMode').onclick = () => mode('sweep');
el('entropyMode').onclick = () => mode('entropy');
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
el('lpf').onchange = () => {
  const cur = num('lpf');
  if (cur < 8) {
    prevWideLpf = cur;
  } else if (!isBandMode()) {
    const target = num('demodHz');
    const dist = Math.abs(target - num('hz'));
    if (dist > 0.14 || dist < 0.04) {
      el('hz').value = offsetCenterMhz(target).toFixed(6);
    }
  }
  updateNarrowUi();
  updateAdvMeta();
  if (running) start();
};
for (const id of ['hz', 'profile', 'pga', 'lna', 'mixer', 'decim', 'shift', 'fft', 'avg', 'corr', 'lo', 'hi', 'step', 'banks', 'dwell', 'zThresh', 'singleLo'])
  el(id).onchange = () => {
    updateAdvMeta();
    if (running) start();
  };
window.addEventListener('resize', draw);
updateSweepUi();
updateNarrowUi();
updateAdvMeta();
updateZoomUi();
draw();
