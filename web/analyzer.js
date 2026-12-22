// SPDX-License-Identifier: Apache-2.0 OR MIT
'use strict';
const el = (id) => document.getElementById(id),
  num = (id) => Number(el(id).value);
const DEFAULT_BW_KHZ = { wfm: 180, nfm: 12, am: 6, usb: 2.7, lsb: 2.7 };
let appMode = 'live',
  running = null,
  pendingAutoLo = false,
  sessionId = null,
  trace = null,
  high = [],
  low = [],
  marks = [],
  nextMark = 0;
let receivers = [],
  activeReceiver = {
    id: 'native',
    kind: 'native',
    label: 'PX-S1UD',
    available: true,
    freq_min_hz: Math.round(Number(el('hz').min) * 1e6),
    freq_max_hz: Math.round(Number(el('hz').max) * 1e6),
  };
const soapyStateById = new Map();
const isSoapy = () => Boolean(activeReceiver && activeReceiver.kind === 'soapy');
// Auto-fit applies to the current trace. Keep the user's scale for the next acquisition.
const dbScale = { ref: num('ref'), range: num('range') },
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

const basePresets = [
  ['FM', 76, 108],
  ['Air', 118, 137],
  ['VHF', 136, 222],
  ['UHF', 380, 476],
  ['TV', 470, 710],
  ['LTE', 850, 960],
];
let presets = [];

function formatRate(hz) {
  return hz >= 1e6
    ? (hz / 1e6).toFixed(3).replace(/\.?0+$/, '') + ' Msps'
    : (hz / 1e3).toFixed(1).replace(/\.0$/, '') + ' ksps';
}

function formatBw(hz) {
  return hz >= 1e6
    ? (hz / 1e6).toFixed(3).replace(/\.?0+$/, '') + ' MHz'
    : (hz / 1e3).toFixed(1).replace(/\.0$/, '') + ' kHz';
}

function rebuildPresets() {
  const minMhz = Number(el('hz').min),
    maxMhz = Number(el('hz').max);
  presets = [['Full', minMhz, maxMhz]];
  for (const [label, lo, hi] of basePresets) {
    if (hi > minMhz && lo < maxMhz) {
      presets.push([label, Math.max(minMhz, lo), Math.min(maxMhz, hi)]);
    }
  }
  const sel = el('presets');
  sel.length = 1;
  for (const [index, [label, lo, hi]] of presets.entries()) {
    const loStr = Number(lo.toFixed(2));
    const hiStr = Number(hi.toFixed(2));
    sel.add(new Option(label + ' · ' + loStr + '–' + hiStr + ' MHz', index));
  }
}

function clampFreqMhz(mhz) {
  return Math.min(Number(el('hz').max), Math.max(Number(el('hz').min), mhz));
}

function activeSpanMhz() {
  if (isSoapy()) {
    const r = num('soapyRate');
    return (r > 0 ? r : activeReceiver.default_rate || 2048000) / 1e6;
  }
  const prof = el('profile').value;
  const sub = Number(prof);
  if (sub > 0) return sub / 1e6;
  return Number(el('profile').selectedOptions[0].dataset.rate) / 1e6;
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
  const option = el('profile').selectedOptions[0];
  return option.dataset.tuned === '1';
}

function scanProfile() {
  const option = el('profile').selectedOptions[0];
  return option.dataset.scan === '1' && option.value !== 'raw12' ? option.value : 'auto';
}

function inSel8HarmonicCollision(mhz) {
  // 3*LO = m*SYSclk (180 MHz): 3*60=180 MHz and 3*120=360 MHz (missed by stock k*90 MHz shift).
  return (mhz >= 58.2 && mhz <= 61.8) || (mhz >= 117.8 && mhz <= 122.2);
}

function isNarrowLpf() {
  return !isSoapy() && num('lpf') >= 8;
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

function offsetCenterMhz(targetMhz, preferredLoMhz = null) {
  if (isSoapy()) {
    const span = activeSpanMhz();
    const off = Math.min(1.0, Math.min(0.4 * span, Math.max(0.25, 0.25 * span)));
    let lo = clampFreqMhz(targetMhz + off);
    if (Math.abs(lo - targetMhz) < Math.min(0.1, 0.15 * span)) lo = clampFreqMhz(targetMhz - off);
    return lo;
  }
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
  for (const lo of Array.isArray(preferredLoMhz) ? preferredLoMhz : [preferredLoMhz]) {
    const off = Math.abs(lo - targetMhz);
    if (lo >= minMhz && lo <= maxMhz && off >= 0.15 && off <= 0.43 * span &&
        !(avoidSel8 && inSel8HarmonicCollision(lo))) return lo;
  }
  const narrow = el('profile').selectedOptions[0].dataset.narrow === '1' || Boolean(num('profile'));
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
  updateLoTarget();
}

// Only user navigation selects the center. A measured LO must never become
// the target of the next optimization.
function updateLoTarget() {
  const select = el('loTarget');
  for (const option of select.options) {
    const input = el(option.value);
    const label = option.value === 'hz' ? '中心' : '復調';
    option.disabled = !input.value || !input.validity.valid;
    const mhz = Math.round(input.valueAsNumber * 1e6) / 1e6;
    option.text = label + (option.disabled ? ' —' : ' ' + mhz + ' MHz');
  }
  const target = select.selectedOptions[0];
  const narrow = isNarrowLpf();
  el('narrowRx').setAttribute('aria-pressed', String(narrow));
  el('autoLo').disabled = target.disabled || narrow;
  el('narrowRx').disabled = target.disabled;
  el('autoLo').setAttribute('aria-label', '最適 LO · ' + target.text);
  el('narrowRx').setAttribute('aria-label', '単局狭帯域 · ' + target.text);
}

function editFrequency(id) {
  el('stations').value = '';
  el('loTarget').value = id;
  pendingAutoLo = false;
  updateLoTarget();
}

function setCenter(mhz) {
  el('hz').value = clampFreqMhz(mhz).toFixed(6);
  editFrequency('hz');
  retune();
}

function centerOnStation(preferredLo = null) {
  el('loTarget').value = 'demodHz';
  el('hz').value = offsetCenterMhz(num('demodHz'), preferredLo).toFixed(6);
  pendingAutoLo = !isSoapy() && !isNarrowLpf();
  retune();
}

function applyLoTarget() {
  if (el('loTarget').value === 'hz') {
    el('demodHz').value = num('hz').toFixed(6);
    editFrequency('demodHz');
  }
}

const stations = [
  ['FM COCOLO', 76.5, 'wfm', 'FM COCOLO'],
  ['FM802', 80.2, 'wfm', 'FM802 (LTE 11次高調波回避 LO 81.75 / 81.0 MHz)', [81.75, 81.0]],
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
];
const stationGroups = { wfm: 'fmStations', am: 'airStations', nfm: 'hamStations' };
for (const [index, [name, mhz, modulation, description]] of stations.entries()) {
  const option = new Option(name + ' · ' + mhz + ' MHz', index);
  option.title = description;
  el(stationGroups[modulation]).append(option);
}

el('stations').onchange = () => {
  if (!el('stations').value) return;
  const [, mhz, modulation, , preferredLo] = stations[Number(el('stations').value)];
  applyDemodMode(modulation);
  el('demodHz').value = mhz.toFixed(4);
  if (audioEnabled) ensureAudio();
  centerOnStation(preferredLo);
};
el('down').onclick = () => setCenter(num('hz') - num('increment'));
el('up').onclick = () => setCenter(num('hz') + num('increment'));
el('loTarget').onchange = updateLoTarget;
el('autoLo').onclick = () => {
  applyLoTarget();
  el('hz').value = offsetCenterMhz(num('demodHz')).toFixed(6);
  start(true);
};
el('narrowRx').onclick = () => {
  applyLoTarget();
  if (isNarrowLpf()) {
    el('lpf').value = String(prevWideLpf);
  } else {
    prevWideLpf = num('lpf');
    el('lpf').value = String(defaultNarrowLpf());
  }
  centerOnStation();
};
rebuildPresets();
el('presets').onchange = () => {
  if (!el('presets').value) return;
  const [, lo, hi] = presets[Number(el('presets').value)];
  el('lo').value = lo;
  el('hi').value = hi;
  retune();
};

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
    dc_remove: el('dcRemove').checked,
  };
}

async function syncDemod({ checkTuning = true } = {}) {
  if (!running || isBandMode() || !sessionId) return;
  const f = num('demodHz') * 1e6;
  if (checkTuning && trace && audioEnabled) {
    const span = trace.df * (trace.db.length - 1);
    const loHz = num('hz') * 1e6;
    const narrow = isNarrowLpf();
    const outOfPassband = narrow
      ? Math.abs(f - loHz) > 140_000 || Math.abs(f - loHz) < 40_000
      : f < trace.lo + 0.02 * span || f > trace.lo + 0.98 * span;
    if (outOfPassband) {
      centerOnStation();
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
  el('audioToggle').textContent = enabled ? 'ON' : 'OFF';
  el('tapText').textContent = enabled ? 'タップで復調周波数を変更' : 'タップでマーカーを配置';
  if (!enabled) {
    flushAudio();
    el('audioMeter').textContent = 'ミュート';
  }
  draw();
}

let preferredFft = num('fft');
let preferredProfile = el('profile').value;

function updateWaterfall() {
  const singleSweep = appMode === 'sweep' && el('clean').checked && !el('repeat').checked;
  const hidden = isEntropy() || singleSweep;
  el('waterfallHead').hidden = hidden;
  el('waterfallPlot').hidden = hidden;
  el('graphCard').classList.toggle('spectrum-only', hidden);
}

function updateSweepUi() {
  const ent = isEntropy();
  const cleanSweep = appMode === 'sweep' && el('clean').checked;
  const soapy = isSoapy();
  el('stepWrap').hidden = ent || cleanSweep;
  el('banksWrap').hidden = soapy || ent || cleanSweep;
  el('repeatWrap').hidden = ent;
  el('dwellWrap').hidden = !ent;
  el('zThreshWrap').hidden = !ent;
  el('singleLoWrap').hidden = !ent;
  el('cleanWrap').hidden = ent;
  updateWaterfall();
  el('corrWrap').hidden = soapy || ent || el('clean').checked;
  el('dcRemoveWrap').hidden = isBandMode();
  el('iqBalanceWrap').hidden = isBandMode();
  el('spurFilterWrap').hidden = soapy || isBandMode();
  el('avgWrap').hidden = isBandMode();
  el('ref').nextElementSibling.textContent = ent ? 'σ' : 'dBFS/Hz';
  el('range').nextElementSibling.textContent = ent ? 'σ' : 'dB';
  el('lpf').querySelector('optgroup').disabled = isBandMode();
  // Both analyzers choose a scan-safe clock when the live profile cannot sweep.
  for (const option of el('profile').querySelectorAll('option[data-rate]')) {
    option.disabled = (cleanSweep || ent) && option.dataset.scan !== '1';
  }
  const profile = el('profile');
  profile.value = preferredProfile;
  if (profile.selectedOptions[0].matches(':disabled')) profile.value = 'raw12';
  const base = el('profile').querySelector('option[value="raw12"]');
  base.dataset.label ??= base.text;
  base.text = ent ? '自動 · raw14' : cleanSweep ? '自動 · raw12 / raw14' : base.dataset.label;
  const minimum = ent ? 8192 : cleanSweep ? 4096 : 1024;
  for (const opt of el('fft').options) opt.disabled = Number(opt.value) < minimum;
  el('fft').value = String(Math.max(minimum, preferredFft));
}

function setState(label, error = false) {
  el('start').hidden = Boolean(running);
  el('stop').hidden = !running;
  el('state').textContent = label;
  el('state').classList.toggle('active', Boolean(running) && !error);
  el('state').classList.toggle('error', error);
  el('status').classList.toggle('error', error);
  el('empty').hidden = Boolean(trace);
  el('empty').querySelector('strong').textContent = error ? '測定エラー' : running ? '受信中' : '受信待機中';
  el('empty').querySelector('span').textContent = running ? 'データを待っています' : '「開始」で測定を始めます';
}

function retune() {
  if (running) return start();
  reset();
  setState('待機中');
}

function stop() {
  generation++;
  if (running) running.abort();
  running = null;
  sessionId = null;
  flushAudio();
  el('audioMeter').textContent = '待機';
  if (!trace) el('status').textContent = '';
  setState('停止中');
}

function mode(next) {
  if (next === appMode) return;
  stop();
  const nextEntropy = next === 'entropy';
  appMode = next;
  const band = isBandMode();
  el('liveFields').hidden = band;
  el('audioBar').hidden = band;
  el('sweepFields').hidden = !band;
  el('pickMode').hidden = !band;
  el('tapHint').hidden = band;
  el('tuneTitle').textContent = band ? '測定範囲' : '受信設定';
  el('legendPsd').hidden = nextEntropy;
  el('legendEntropy').hidden = !nextEntropy;
  el('clear').hidden = nextEntropy;
  el('subspans').disabled = band;
  if (band && isNarrowLpf()) {
    el('lpf').value = String(prevWideLpf);
    updateLoTarget();
  }
  el('liveMode').setAttribute('aria-pressed', String(next === 'live'));
  el('sweepMode').setAttribute('aria-pressed', String(next === 'sweep'));
  el('entropyMode').setAttribute('aria-pressed', String(nextEntropy));
  updateSweepUi();
  pendingAutoLo = false;
  retune();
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
  el('detSummary').textContent = '検出 ' + info.signals.length + ' 件';
  el('rejections').textContent = '除外 ' + info.rejected_total + ' 件';
  el('rejectionCounts').textContent = counts;
  el('rejectedDetails').hidden = !counts;
  el('listenHint').hidden = !info.signals.length;
  for (const s of info.signals) {
    const btn = document.createElement('button');
    btn.className = info.entropy && s.lo_hits === 1 ? 'det-pill det-burst' : 'det-pill';
    const bwText = s.bw_hz >= 1e6 ? (s.bw_hz / 1e6).toFixed(2) + ' MHz' : (s.bw_hz / 1e3).toFixed(1) + ' kHz';
    const frequency = document.createElement('strong');
    frequency.textContent = (s.freq_hz / 1e6).toFixed(4) + ' MHz';
    const details = document.createElement('span');
    const snr = info.entropy ? s.peak_snr_db : s.snr_db;
    const level = (snr >= 0 ? '+' : '') + snr.toFixed(1) + ' dB';
    details.textContent = level + ' · ' + bwText;
    btn.append(frequency, details);
    if (info.entropy) {
      const confidence = document.createElement('span');
      confidence.textContent = s.z_t.toFixed(1) + 'σ' + (s.lo_hits === 1 ? ' · 1 LO' : '');
      btn.append(confidence);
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
  editFrequency('demodHz');
  el('hz').value = offsetCenterMhz(mhz).toFixed(6);
  setAudioUi(true);
  start(true);
}

function updateAdvMeta() {
  const fields = ['FFT ' + el('fft').value];
  if (!isBandMode()) fields.push('平均 ' + el('avg').value);
  if (isSoapy()) {
    if (num('soapyBw')) fields.push('BW ' + el('soapyBw').selectedOptions[0].textContent);
    if (num('soapyPpm')) fields.push(num('soapyPpm') + ' ppm');
  } else if (num('lpf')) {
    fields.push('LPF ' + el('lpf').selectedOptions[0].textContent);
  }
  el('advMeta').textContent = fields.join(' · ');
  el('scaleMin').textContent = num('ref') - num('range');
  el('scaleMax').textContent = num('ref');
}

function selectedRange() {
  const span = activeSpanMhz();
  const lo = isBandMode() ? num('lo') : num('hz') - span / 2;
  const hi = isBandMode() ? num('hi') : num('hz') + span / 2;
  return { lo: lo * 1e6, span: (hi - lo) * 1e6 };
}

function resetMarks() {
  marks = [];
  nextMark = 0;
  for (const id of ['markA', 'markB', 'markDelta']) el(id).textContent = '—';
  el('clearMarks').disabled = true;
  el('markers').hidden = true;
  el('graphCard').classList.add('no-markers');
}

function reset() {
  updateLoTarget();
  const scale = isEntropy() ? sigmaScale : dbScale;
  el('ref').value = scale.ref;
  el('range').value = scale.range;
  trace = null;
  view = null;
  high = [];
  low = [];
  resetMarks();
  historyRows = [];
  renderDetections(null);
  const { lo, span } = selectedRange();
  el('status').textContent = (lo / 1e6).toFixed(3) + ' – ' + ((lo + span) / 1e6).toFixed(3) + ' MHz';
  if (!isBandMode() && (num('demodHz') * 1e6 < lo || num('demodHz') * 1e6 > lo + span)) {
    el('stations').value = '';
  }
  updateAdvMeta();
  updateZoomUi();
  draw();
}

function message(m) {
  if (m.event === 'error') throw Error(m.reason);
  if (m.event === 'recover') {
    el('status').textContent = '自動再接続中 (' + (m.count || 1) + ') · ' + (m.reason || 'overrun');
    return;
  }
  if (m.event === 'audio') {
    playAudio(m.rate, m.pcm);
    el('audioMeter').textContent =
      m.level_db.toFixed(0) + 'dB ' + (m.open ? 'OPEN' : 'SQ');
    return;
  }
  if (m.event === 'detections') {
    renderDetections(m);
    draw();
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
    setState(isBandMode() ? '測定中' : '受信中');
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
        updateLoTarget();
      }
      el('status').textContent =
        (m.clean ? 'クリーン掃引 · ' : '') +
        (m.requested_profile && m.requested_profile !== m.profile ? m.requested_profile + ' → ' : '') +
        m.profile +
        (m.bit_depth ? ' · ' + m.bit_depth + ' bit' : '') +
        (m.payload_bytes_per_second ? ' · ' + (m.payload_bytes_per_second / 1e6).toFixed(2) + ' MB/s' : '') +
        (m.down > 1 ? ' · 入力 ' + (m.rate_num / m.rate_den / 1e6).toFixed(3) + ' Msps → 出力 ' : ' · ') +
        (m.span_hz / 1e6).toFixed(3) +
        (isBandMode() ? ' Msps · ' : ' Msps · LO ') +
        (m.hz / 1e6).toFixed(3) +
        ' MHz';
    }
    return;
  }
  if (m.event !== 'spectrum') return;
  const firstFrame = !trace;
  trace = m;
  if (firstFrame) el('empty').hidden = true;
  if (firstFrame || (m.clean && !m.provisional)) updateZoomUi();
  if (m.entropy && !m.provisional) fitScale(0, m.db.length - 1);
  if (m.clean && !m.provisional) {
    // Replace provisional preview holds with the finalized Dual-LO cleaned spectrum.
    high = m.db.map((v) => (v === null ? -Infinity : v));
    low = m.db.map((v) => (v === null ? Infinity : v));
    if (!m.entropy) addWaterfallRow(m.db);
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
  if (!m.provisional) addWaterfallRow(m.db);
  draw();
}

function addWaterfallRow(row) {
  historyRows.unshift(row);
  if (historyRows.length > 100) historyRows.pop();
}

async function start(autoLo = pendingAutoLo) {
  pendingAutoLo = false;
  stop();
  reset();
  const id = generation,
    controller = new AbortController();
  running = controller;
  setState('接続中');
  const soapy = isSoapy();
  const profile = el('profile').value;
  const clean = el('clean').checked;
  const ent = isEntropy();
  const swp = appMode === 'sweep';
  let cmd;
  if (ent) {
    cmd = {
      op: 'entropy',
      fft: num('fft'),
      start_hz: Math.round(num('lo') * 1e6),
      stop_hz: Math.round(num('hi') * 1e6),
      dwell_s: num('dwell'),
      z_threshold: num('zThresh'),
      include_single_lo: el('singleLo').checked,
    };
    if (!soapy) cmd.profile = scanProfile();
  } else {
    cmd = {
      op: swp ? 'sweep' : 'stream',
      fft: num('fft'),
      average: num('avg'),
      clean,
    };
    if (!soapy) {
      cmd.profile = swp && clean ? scanProfile() : profile;
      cmd.if_correction = clean || el('corr').checked;
    }
    if (!swp) {
      sessionId = 's' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
      cmd.session = sessionId;
      cmd.iq_balance = el('iqBalance').checked;
      cmd.demod = demodPayload();
      if (!soapy) {
        cmd.spur_filter = el('spurFilter').checked;
        if (autoLo && !isNarrowLpf()) cmd.auto_lo = true;
        if (num('profile')) cmd.subspan = num('profile');
      }
    }
    if (swp) {
      Object.assign(cmd, {
        start_hz: Math.round(num('lo') * 1e6),
        stop_hz: Math.round(num('hi') * 1e6),
        step_hz: Math.round(num('step') * 1e6),
      });
      if (!soapy) cmd.banks = num('banks');
    } else {
      cmd.hz = Math.round(num('hz') * 1e6);
    }
  }
  cmd.receiver = activeReceiver.id;
  if (soapy) {
    Object.assign(cmd, collectSoapyConfig());
  } else {
    cmd.pga = num('pga');
    cmd.lna = num('lna');
    cmd.mixer = num('mixer');
    cmd.lpf = num('lpf');
  }
  let failed = false;
  try {
    for (;;) {
      acquired = skipped = 0;
      el('status').textContent = cmd.auto_lo
        ? (cmd.demod.freq_hz / 1e6) + ' MHz に適した LO を測定中…'
        : '接続中…';
      const res = await fetch('/measure', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(cmd),
        signal: controller.signal,
      });
      if (!res.ok) throw Error('HTTP ' + res.status);
      const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
      let text = '',
        ended = false;
      for (;;) {
        const { done, value } = await reader.read();
        if (id !== generation) return;
        if (done) break;
        text += value;
        let newline;
        while ((newline = text.indexOf('\n')) >= 0) {
          const m = JSON.parse(text.slice(0, newline));
          text = text.slice(newline + 1);
          if (m.event === 'end') ended = true;
          message(m);
        }
      }
      if (!ended) throw Error('データの受信途中で接続が切れました');
      if (!(swp && el('repeat').checked)) break;
      await new Promise((r) => setTimeout(r, 100));
    }
    if (id !== generation) return;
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
    } else if (swp) {
      el('status').textContent = 'スイープ完了 · ' + acquired + ' 点取得 / ' + skipped + ' 点スキップ';
    }
  } catch (e) {
    if (id === generation) {
      el('status').textContent = e.message;
      failed = true;
    }
  } finally {
    if (id === generation) {
      running = null;
      sessionId = null;
      setState(failed ? 'エラー' : '完了', failed);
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
  for (const id of ['auto', 'peak', 'clear']) el(id).disabled = !full;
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

// Use the same stops for the waterfall and its scale.
const stops = [[10,20,34], [33,91,177], [28,185,200], [119,232,161], [255,221,102], [255,132,89]];
document.querySelector('.scale i').style.background =
  'linear-gradient(90deg,' + stops.map(rgb => 'rgb(' + rgb + ')').join(',') + ')';
const palette = Array.from({length: 256}, (_, i) => {
  const v = i / 255 * (stops.length - 1);
  const j = Math.min(Math.floor(v), stops.length - 2);
  return stops[j].map((a, k) => a + (stops[j + 1][k] - a) * (v - j));
});
const tile = document.createElement('canvas');
tile.height = 100;

function draw() {
  const c = el('spectrum'),
    wf = el('waterfall'),
    w = c.clientWidth,
    h = c.clientHeight,
    wh = wf.clientHeight;
  if (!w || !h) return;
  const { left, right } = plotMargins(w),
    narrow = w < 520,
    top = 26,
    bottom = h - 30,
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
  const vis = visibleRange() || selectedRange();
  const ticks = w < 440 ? 2 : w < 750 ? 4 : 8;
  const divisions = ph >= 280 ? 8 : 4;
  const decimals = vis.span > 100e6 ? 1 : vis.span < 2e6 ? 4 : 3;
  g.fillStyle = '#93a6be';
  g.textAlign = 'left';
  g.fillText(sigmaMode ? 'Zₜ (σ)' : 'dBFS/Hz', 10, 15);
  g.textAlign = 'right';
  g.fillText('MHz', w - right, 15);
  g.beginPath();
  for (let j = 0; j <= divisions; j++) {
    const yy = top + (ph * j) / divisions;
    g.moveTo(left, Math.floor(yy) + 0.5);
    g.lineTo(w - right, Math.floor(yy) + 0.5);
    const val = ref - (range * j) / divisions;
    g.fillText(Number(val.toFixed(1)).toString(), left - 6, yy + 4);
  }
  for (let j = 0; j <= ticks; j++) {
    const px = left + (pw * j) / ticks;
    g.moveTo(Math.floor(px) + 0.5, top);
    g.lineTo(Math.floor(px) + 0.5, bottom);
    g.textAlign = j === 0 ? 'left' : j === ticks ? 'right' : 'center';
    g.fillText(((vis.lo + (j * vis.span) / ticks) / 1e6).toFixed(decimals), px, h - 10);
  }
  g.strokeStyle = '#243345';
  g.stroke();
  if (!trace || !vis.span) return;
  const n = trace.db.length,
    xFreq = (f) => left + ((f - vis.lo) / vis.span) * pw,
    x = (i) => xFreq(trace.lo + i * trace.df);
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
      g.fillStyle = audioEnabled ? '#82bcff2b' : '#82bcff14';
      g.fillRect(x0, top, Math.max(2, x1 - x0), ph);
      g.strokeStyle = audioEnabled ? '#82bcff' : '#82bcff77';
      g.beginPath();
      g.moveTo(xc, top);
      g.lineTo(xc, bottom);
      g.stroke();
      if (xc >= left && xc <= w - right) {
        g.fillStyle = audioEnabled ? '#82bcff' : '#82bcff99';
        g.fillText(el('demodMode').value.toUpperCase(), xc + 4, top + 24);
      }
    }
  }
  // Draw horizontal Z_t threshold guide line in entropy mode.
  if (sigmaMode && Number.isFinite(trace.z_threshold)) {
    const yt = y(trace.z_threshold);
    if (yt >= top && yt <= bottom) {
      g.save();
      g.strokeStyle = '#ffbf72aa';
      g.setLineDash([4, 4]);
      g.beginPath();
      g.moveTo(left, yt);
      g.lineTo(w - right, yt);
      g.stroke();
      g.restore();
      g.fillStyle = '#ffbf72';
      g.textAlign = 'right';
      g.fillText(Number(trace.z_threshold).toFixed(1) + 'σ', w - right - 4, Math.max(top + 11, yt - 3));
      g.textAlign = 'left';
    }
  }
  const [i0Raw, i1Raw] = visibleBinSlice();
  const i0 = Math.max(0, i0Raw - 1),
    i1 = Math.min(n - 1, i1Raw + 1);
  const series = sigmaMode
    ? [[trace.db, '#5ce5c1', null]]
    : [
        [high, '#ffbf72', 'showMax'],
        [low, '#82bcff', 'showMin'],
        [trace.db, '#5ce5c1', 'showLive'],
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
        g.fillStyle = lastDetections.entropy && s.lo_hits === 1 ? '#ffbf72dd' : '#82bcffcc';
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
      const rgb = palette[Math.round(t * 255)];
      img.data[idx] = rgb[0];
      img.data[idx + 1] = rgb[1];
      img.data[idx + 2] = rgb[2];
      img.data[idx + 3] = 255;
    }
  }
  if (tile.width !== cols) tile.width = cols;
  tile.getContext('2d').putImageData(img, 0, 0);
  z.drawImage(tile, 0, 0, cols, rows, left, 0, pw, (wh * rows) / 100);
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
  const level = (value, delta) => sigma ? value.toFixed(1) + ' σ' : value.toFixed(2) + (delta ? ' dB' : ' dBFS/Hz');
  for (const [j, m] of marks.entries()) {
    el(j ? 'markB' : 'markA').textContent = (m.f / 1e6).toFixed(6) + ' MHz\n' + level(m.v, false);
  }
  if (marks.length === 2) {
    el('markDelta').textContent = ((marks[1].f - marks[0].f) / 1e6).toFixed(6) + ' MHz\n' + level(marks[1].v - marks[0].v, true);
  }
  el('clearMarks').disabled = false;
  el('markers').hidden = false;
  el('graphCard').classList.remove('no-markers');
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
function fitScale(first, last) {
  let min = Infinity, max = -Infinity;
  for (let i = first; i <= last; i++) {
    const value = trace.db[i];
    if (!Number.isFinite(value)) continue;
    min = Math.min(min, value);
    max = Math.max(max, value);
  }
  if (max === -Infinity) return;
  if (trace.unit === 'sigma') {
    const peak = Math.max(max, Number(trace.z_threshold || 5) * 2);
    const top = Math.max(20, 10 * Math.ceil((peak * 1.1) / 10));
    el('ref').value = top;
    el('range').value = top;
  } else {
    const top = 5 * Math.ceil((max + 3) / 5);
    el('ref').value = top;
    el('range').value = Math.max(20, top - 5 * Math.floor(min / 5));
  }
  updateAdvMeta();
}

el('auto').onclick = () => {
  if (!trace) return;
  fitScale(...visibleBinSlice());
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
    editFrequency('demodHz');
    el('hz').value = offsetCenterMhz(f / 1e6).toFixed(6);
    applyDemodMode(guessMode(f / 1e6, 0));
    start();
    return;
  }
  if (!isBandMode() && e.shiftKey) {
    setCenter(f / 1e6);
    return;
  }
  if (!isBandMode() && audioEnabled) {
    el('demodHz').value = clampFreqMhz(f / 1e6).toFixed(6);
    editFrequency('demodHz');
    syncDemod({ checkTuning: false });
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
  el('stations').value = '';
  const dmode = el('demodMode').value;
  el('demodBw').value = DEFAULT_BW_KHZ[dmode] || 12;
  const prevLpf = num('lpf');
  syncNarrowLpfForMode(dmode);
  updateLoTarget();
  updateAdvMeta();
  if (isNarrowLpf()) {
    const wantLo = offsetCenterMhz(num('demodHz'));
    if (num('lpf') !== prevLpf || Math.abs(wantLo - num('hz')) > 0.01) {
      centerOnStation();
      return;
    }
  }
  syncDemod();
};
for (const id of ['hz', 'demodHz']) {
  el(id).oninput = () => {
    editFrequency(id);
    if (id === 'hz' && !running && !trace && el(id).value && el(id).validity.valid) reset();
  };
  el(id).onchange = () => {
    // A click on either LO button commits this edit as part of its own tune.
    if (document.querySelector('.lo-controls button:active')) return;
    if (!el(id).value || !el(id).reportValidity()) return;
    if (id === 'hz') retune();
    else syncDemod();
  };
}
el('demodBw').onchange = syncDemod;
el('dcRemove').onchange = () => syncDemod({ checkTuning: false });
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

el('start').onclick = () => start();
el('settings').onclick = () => el('advSettings').showModal();
el('closeSettings').onclick = () => el('advSettings').close();
el('clearMarks').onclick = () => {
  resetMarks();
  draw();
};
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
el('repeat').onchange = updateWaterfall;
el('clean').onchange = () => {
  updateSweepUi();
  retune();
};
for (const id of ['ref', 'range', 'showLive', 'showMax', 'showMin'])
  el(id).oninput = () => {
    if (id === 'ref' || id === 'range') {
      const scale = isEntropy() ? sigmaScale : dbScale;
      scale.ref = num('ref');
      scale.range = num('range');
    }
    updateAdvMeta();
    draw();
  };
el('lpf').onchange = () => {
  const cur = num('lpf');
  if (isNarrowLpf()) pendingAutoLo = false;
  if (cur < 8) {
    prevWideLpf = cur;
  } else if (!isBandMode()) {
    const target = num('demodHz');
    const dist = Math.abs(target - num('hz'));
    if (dist > 0.14 || dist < 0.04) {
      el('hz').value = offsetCenterMhz(target).toFixed(6);
    }
  }
  retune();
};
function collectSoapyConfig() {
  const gains = {};
  let overallGain = null;
  for (const input of el('soapyGainFields').querySelectorAll('input[data-gain]')) {
    const name = input.dataset.gain;
    const val = input.type === 'checkbox'
      ? Number(input.checked ? input.dataset.on : input.dataset.off)
      : Number(input.value);
    if (name === '__overall__') overallGain = val;
    else gains[name] = val;
  }
  const settings = {};
  for (const input of el('soapySettings').querySelectorAll('[data-setting]')) {
    const key = input.dataset.setting;
    settings[key] = input.type === 'checkbox' ? String(input.checked) : input.value;
  }
  const cfg = {
    sample_rate: num('soapyRate'),
    bandwidth: num('soapyBw'),
    ppm: num('soapyPpm') || 0,
    gains,
    settings,
  };
  if (overallGain !== null) cfg.gain = overallGain;
  if (activeReceiver.has_gain_mode) cfg.gain_mode = el('soapyAgc').checked;
  return cfg;
}

function saveSoapyState() {
  if (isSoapy()) soapyStateById.set(activeReceiver.id, collectSoapyConfig());
}

function syncSoapyAgcDisabled() {
  const auto = activeReceiver.has_gain_mode && el('soapyAgc').checked;
  for (const input of el('soapyGainFields').querySelectorAll('input[data-gain]')) input.disabled = auto;
}

function renderSoapyControls(rx) {
  const saved = soapyStateById.get(rx.id) || {};
  const rateSel = el('soapyRate');
  rateSel.textContent = '';
  const ratesList = rx.sample_rates && rx.sample_rates.length ? rx.sample_rates : [rx.default_rate || 2048000];
  for (const r of ratesList) {
    rateSel.add(new Option(formatRate(r), String(r)));
  }
  const targetRate = saved.sample_rate ?? rx.default_rate ?? ratesList[0];
  rateSel.value = String(targetRate);
  if (!rateSel.value && rateSel.options.length) rateSel.selectedIndex = 0;

  const bwSel = el('soapyBw');
  bwSel.length = 1;
  for (const b of rx.bandwidths || []) {
    bwSel.add(new Option(formatBw(b), String(b)));
  }
  const targetBw = saved.bandwidth ?? rx.default_bandwidth ?? 0;
  bwSel.value = String(targetBw);
  if (!bwSel.value) bwSel.value = '0';
  el('soapyBwWrap').hidden = !(rx.bandwidths && rx.bandwidths.length);

  el('soapyPpm').value = String(saved.ppm ?? rx.default_ppm ?? 0);

  el('soapyAgcWrap').hidden = !rx.has_gain_mode;
  el('soapyAgc').checked = Boolean(saved.gain_mode ?? rx.gain_mode ?? false);

  const toggleBox = el('soapyGainToggles');
  const gainsBox = el('soapyGains');
  toggleBox.textContent = '';
  gainsBox.textContent = '';
  const gainItems =
    rx.gains && rx.gains.length
      ? rx.gains
      : rx.gain_range && rx.gain_range[1] > rx.gain_range[0]
        ? [{ name: '__overall__', label: 'Gain', min: rx.gain_range[0], max: rx.gain_range[1], step: rx.gain_range[2] || 1, value: rx.gain_range[0] }]
        : [];
  for (const g of gainItems) {
    const val =
      g.name === '__overall__'
        ? (saved.gain ?? g.value ?? g.min)
        : (saved.gains && g.name in saved.gains ? saved.gains[g.name] : (g.value ?? g.min));
    const step = g.step > 0 ? g.step : 1;
    const isBinary = g.max > g.min && Math.abs((g.max - g.min) - step) < 1e-6;
    if (isBinary) {
      const wrap = document.createElement('label');
      wrap.className = 'toggle';
      wrap.textContent = (g.label || g.name) + ' (+' + g.max + ' dB)';
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.dataset.gain = g.name;
      cb.dataset.off = String(g.min);
      cb.dataset.on = String(g.max);
      cb.checked = Number(val) >= (g.min + g.max) / 2;
      cb.onchange = () => {
        saveSoapyState();
        retune();
      };
      wrap.append(cb);
      toggleBox.append(wrap);
      continue;
    }
    const row = document.createElement('label');
    row.className = 'gain-slider';
    const title = document.createElement('span');
    title.textContent = g.label || g.name;
    const slider = document.createElement('input');
    slider.type = 'range';
    slider.dataset.gain = g.name;
    slider.min = String(g.min);
    slider.max = String(g.max);
    slider.step = String(step);
    slider.value = String(val);
    const out = document.createElement('output');
    out.textContent = slider.value + ' dB';
    slider.oninput = () => {
      out.textContent = slider.value + ' dB';
    };
    slider.onchange = () => {
      saveSoapyState();
      retune();
    };
    row.append(title, slider, out);
    gainsBox.append(row);
  }
  toggleBox.hidden = !toggleBox.childElementCount;
  gainsBox.hidden = !gainsBox.childElementCount;
  syncSoapyAgcDisabled();

  const settingsBox = el('soapySettings');
  settingsBox.textContent = '';
  const sList = rx.settings || [];
  el('soapySettingsWrap').hidden = !sList.length;
  el('soapySettingsWrap').open = false;
  for (const s of sList) {
    const curVal = saved.settings && s.key in saved.settings ? saved.settings[s.key] : s.value;
    if (s.type === 'bool') {
      const wrap = document.createElement('label');
      wrap.className = 'toggle';
      wrap.title = s.description || '';
      wrap.textContent = s.name || s.key;
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.dataset.setting = s.key;
      cb.checked = curVal === 'true';
      cb.onchange = () => {
        saveSoapyState();
        retune();
      };
      wrap.append(cb);
      settingsBox.append(wrap);
    } else if (s.options && s.options.length) {
      const wrap = document.createElement('label');
      wrap.title = s.description || '';
      wrap.textContent = s.name || s.key;
      const sel = document.createElement('select');
      sel.dataset.setting = s.key;
      s.options.forEach((opt, i) => {
        const name = (s.option_names && s.option_names[i]) || opt;
        sel.add(new Option(name, opt));
      });
      if (curVal) sel.value = curVal;
      sel.onchange = () => {
        saveSoapyState();
        retune();
      };
      wrap.append(sel);
      settingsBox.append(wrap);
    } else {
      const wrap = document.createElement('label');
      wrap.title = s.description || '';
      wrap.textContent = s.name || s.key;
      const inp = document.createElement('input');
      inp.type = 'text';
      inp.dataset.setting = s.key;
      inp.value = curVal || '';
      inp.onchange = () => {
        saveSoapyState();
        retune();
      };
      wrap.append(inp);
      settingsBox.append(wrap);
    }
  }
}

function applyReceiver(rx) {
  saveSoapyState();
  stop();
  activeReceiver = rx;
  const soapy = isSoapy();
  el('brandTitle').textContent = rx.label || 'PX-S1UD';
  document.title = (rx.label || 'PX-S1UD') + ' · スペクトラムアナライザ';
  const minMhz = rx.freq_min_hz / 1e6;
  const maxMhz = rx.freq_max_hz / 1e6;
  for (const id of ['hz', 'demodHz', 'lo', 'hi']) {
    el(id).min = String(minMhz);
    el(id).max = String(maxMhz);
  }
  el('hz').value = clampFreqMhz(num('hz')).toFixed(6);
  el('demodHz').value = clampFreqMhz(num('demodHz')).toFixed(6);
  el('lo').value = String(Number(clampFreqMhz(num('lo')).toFixed(3)));
  el('hi').value = String(Number(clampFreqMhz(num('hi')).toFixed(3)));
  if (num('lo') >= num('hi')) {
    el('lo').value = String(Number(minMhz.toFixed(3)));
    el('hi').value = String(Number(Math.min(maxMhz, minMhz + 32).toFixed(3)));
  }
  rebuildPresets();
  el('loControls').hidden = soapy;
  el('profileWrap').hidden = soapy;
  el('soapyRateWrap').hidden = !soapy;
  el('nativeGainFields').hidden = soapy;
  el('soapyGainFields').hidden = !soapy;
  if (soapy) renderSoapyControls(rx);
  updateSweepUi();
  updateLoTarget();
  pendingAutoLo = false;
  reset();
  if (!rx.available && rx.error) {
    el('status').textContent = rx.label + ' 未接続: ' + rx.error;
    setState('未接続', true);
  } else {
    setState('待機中');
  }
}

async function loadReceivers() {
  try {
    const res = await fetch('/receivers');
    if (!res.ok) return;
    const data = await res.json();
    receivers = data.receivers || [];
    const sel = el('receiver');
    sel.textContent = '';
    for (const rx of receivers) {
      const label = rx.label + (rx.available ? '' : ' (未接続)');
      sel.add(new Option(label, rx.id));
    }
    const multi = receivers.length > 1;
    sel.hidden = !multi;
    el('brandText').hidden = multi;
    const defRx = receivers.find((r) => r.id === data.default) || receivers[0];
    if (defRx) {
      sel.value = defRx.id;
      applyReceiver(defRx);
    }
  } catch {}
}

el('receiver').onchange = () => {
  const rx = receivers.find((r) => r.id === el('receiver').value);
  if (rx) applyReceiver(rx);
};
el('soapyAgc').onchange = () => {
  syncSoapyAgcDisabled();
  saveSoapyState();
  retune();
};
for (const id of ['soapyRate', 'soapyBw', 'soapyPpm']) {
  el(id).onchange = () => {
    saveSoapyState();
    retune();
  };
}
for (const id of ['profile', 'pga', 'lna', 'mixer', 'fft', 'avg', 'corr', 'iqBalance', 'spurFilter', 'lo', 'hi', 'step', 'banks', 'dwell', 'zThresh', 'singleLo'])
  el(id).onchange = () => {
    if (id === 'profile') preferredProfile = el('profile').value;
    if (id === 'lo' || id === 'hi') el('presets').value = '';
    if (id === 'fft') preferredFft = num('fft');
    retune();
  };
const observer = new ResizeObserver(draw);
observer.observe(el('spectrum'));
observer.observe(el('waterfall'));
updateSweepUi();
retune();
loadReceivers();
