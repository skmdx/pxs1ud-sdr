// SPDX-License-Identifier: Apache-2.0 OR MIT
'use strict';
const el = (id) => document.getElementById(id),
  num = (id) => Number(el(id).value);
let sweep = false,
  running = null,
  sweepGaps = [],
  trace = null,
  high = [],
  low = [],
  marks = [],
  nextMark = 0;
let historyRows = [],
  generation = 0,
  skipped = 0,
  acquired = 0;
const presets = [
  ['Full', Number(el('hz').min), Number(el('hz').max)],
  ['FM', 76, 108],
  ['Air', 118, 137],
  ['VHF', 136, 222],
  ['UHF / CATV', 400, 715],
  ['Band 28', 715, 800],
];
for (const rate of [1, 1.2, 1.5, 2, 2.4, 3]) {
  el('subspans').append(new Option(rate.toFixed(1) + ' Msps FIR', String(rate * 1e6)));
}
function setCenter(mhz) {
  const input = el('hz');
  input.value = Math.min(Number(input.max), Math.max(Number(input.min), mhz)).toFixed(6);
  if (running) start();
}
for (const [label, mhz] of [
  ['FM', 80],
  ['Air', 125],
  ['2m', 145],
  ['70cm', 433],
  ['411', 411],
  ['435', 435],
  ['Band 28', 788],
]) {
  const b = document.createElement('button');
  b.textContent = label;
  b.onclick = () => setCenter(mhz);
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
function stop() {
  generation++;
  if (running) running.abort();
  running = null;
  el('status').textContent = '停止';
}
function mode(value) {
  stop();
  sweep = value;
  el('liveFields').hidden = value;
  el('sweepFields').hidden = !value;
  el('pickMode').hidden = !value;
  el('subspans').disabled = value;
  if (value && num('profile')) el('profile').value = 'raw12';
  el('liveMode').setAttribute('aria-pressed', String(!value));
  el('sweepMode').setAttribute('aria-pressed', String(value));
}
function reset() {
  trace = null;
  high = [];
  low = [];
  marks = [];
  nextMark = 0;
  historyRows = [];
  sweepGaps = [];
  el('markers').textContent = 'A —　 B —';
  el('gaps').textContent = sweep
    ? '斜線部は VCO 未ロック区間（自動スキップ）'
    : 'クリック: マーカ配置 / Shift+クリック・ダブルクリック: 中心周波数を移動';
  draw();
}
function message(m) {
  if (m.event === 'error') throw Error(m.reason);
  if (m.event === 'busy') throw Error('デバイス使用中: 他のクライアントを終了してから開始してください');
  if (m.event === 'skip') {
    skipped++;
    el('status').textContent = (m.hz / 1e6).toFixed(3) + ' MHz · ' + m.reason;
    el('gaps').textContent = '斜線部は VCO 未ロック区間（自動スキップ）';
    return;
  }
  if (m.event === 'terminal') acquired++;
  if (m.event === 'start') {
    el('status').textContent =
      m.profile + ' · ' + (m.span_hz / 1e6).toFixed(3) + ' Msps · ' + (m.hz / 1e6).toFixed(3) + ' MHz';
    return;
  }
  if (m.event !== 'spectrum') return;
  trace = m;
  if (!high.length) {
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
  const cmd = {
    op: sweep ? 'sweep' : 'stream',
    profile,
    fft: num('fft'),
    average: num('avg'),
    if_correction: el('corr').checked,
  };
  if (!sweep && num('profile')) cmd.subspan = num('profile');
  if (profile === 'stride') {
    cmd.decim = num('decim');
    cmd.shift = num('shift');
  }
  if (sweep)
    Object.assign(cmd, {
      start_hz: Math.round(num('lo') * 1e6),
      stop_hz: Math.round(num('hi') * 1e6),
      step_hz: Math.round(num('step') * 1e6),
      banks: num('banks'),
    });
  else cmd.hz = Math.round(num('hz') * 1e6);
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
      // Release the previous USB session before starting another sweep.
      await new Promise((r) => setTimeout(r, again ? 180 : 100));
    }
    el('status').textContent = 'スイープ完了 · ' + acquired + ' 点取得 / ' + skipped + ' 点スキップ';
  } catch (e) {
    if (!controller.signal.aborted) el('status').textContent = e.message;
  } finally {
    if (id === generation) running = null;
  }
}
function draw() {
  const c = el('spectrum'),
    wf = el('waterfall'),
    w = c.clientWidth,
    h = c.clientHeight,
    wh = wf.clientHeight;
  const left = 52,
    right = 18,
    top = 10,
    bottom = h - 26,
    pw = w - left - right,
    ph = bottom - top;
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
  g.font = '11px monospace';
  for (let j = 0; j <= 4; j++) {
    const yy = top + (ph * j) / 4;
    g.strokeStyle = '#33414b';
    g.beginPath();
    g.moveTo(left, yy);
    g.lineTo(w - right, yy);
    g.stroke();
    g.fillStyle = '#abbec5';
    g.fillText((ref - (range * j) / 4).toFixed(0), 7, yy + 5);
  }
  if (!trace) return;
  const n = trace.db.length,
    span = trace.df * (n - 1),
    x = (i) => left + (i * pw) / (n - 1);
  for (let j = 0; j <= 4; j++) {
    let px = left + (pw * j) / 4;
    g.fillStyle = '#abbec5';
    g.textAlign = 'center';
    g.fillText(
      ((trace.lo + (j * span) / 4) / 1e6).toFixed(span > 100e6 ? 1 : 3),
      Math.min(w - 36, px),
      h - 7,
    );
  }
  g.textAlign = 'left';
  g.save();
  g.beginPath();
  g.rect(left, top, pw, ph);
  g.clip();
  if (sweep)
    for (const [a, b] of sweepGaps) {
      const l = x((a - trace.lo) / trace.df),
        r = x((b - trace.lo) / trace.df);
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
  for (const [data, color, id] of [
    [high, '#e7b576', 'showMax'],
    [low, '#92bbef', 'showMin'],
    [trace.db, '#82e3b3', 'showLive'],
  ]) {
    if (!el(id).checked) continue;
    g.strokeStyle = color;
    g.beginPath();
    let move = true;
    data.forEach((v, i) => {
      if (!Number.isFinite(v)) {
        move = true;
        return;
      }
      if (move) g.moveTo(x(i), y(v));
      else g.lineTo(x(i), y(v));
      move = false;
    });
    g.stroke();
  }
  marks.forEach((m, j) => {
    let px = x((m.f - trace.lo) / trace.df);
    g.fillStyle = ['#f3ce89', '#aacdf1'][j];
    g.fillRect(px, top, 1, ph);
    g.fillText('AB'[j], px + 4, top + 12);
  });
  g.restore();
  const cols = Math.max(1, Math.floor(pw)),
    rows = historyRows.length,
    img = new ImageData(cols, rows);
  for (let j = 0; j < rows; j++)
    for (let k = 0; k < cols; k++) {
      const v = historyRows[j][Math.round((k * (n - 1)) / Math.max(1, cols - 1))],
        t = v === null ? 0 : Math.max(0, Math.min(1, 1 + (v - ref) / range)),
        idx = (j * cols + k) * 4;
      img.data[idx] = 10 + 230 * t ** 3;
      img.data[idx + 1] = 20 + 200 * t;
      img.data[idx + 2] = 34 + 85 * Math.sin(t * Math.PI);
      img.data[idx + 3] = 255;
    }
  const tile = document.createElement('canvas');
  tile.width = cols;
  tile.height = rows;
  tile.getContext('2d').putImageData(img, 0, 0);
  z.drawImage(tile, left, 0, pw, (wh * rows) / 100);
}
function graphPoint(e) {
  const i = Math.round(((e.offsetX - 52) / (el('spectrum').clientWidth - 70)) * (trace.db.length - 1));
  return i >= 0 && i < trace.db.length ? i : -1;
}
el('spectrum').ondblclick = (e) => {
  if (!trace || sweep) return;
  const i = graphPoint(e);
  if (i >= 0) setCenter((trace.lo + i * trace.df) / 1e6);
};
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
el('peak').onclick = () => {
  if (!trace) return;
  const peak = Math.max(...trace.db.filter(Number.isFinite));
  if (Number.isFinite(peak)) mark(trace.db.indexOf(peak));
};
el('auto').onclick = () => {
  if (!trace) return;
  const levels = trace.db.filter(Number.isFinite);
  if (!levels.length) return;
  const top = 5 * Math.ceil((Math.max(...levels) + 3) / 5);
  el('ref').value = top;
  el('range').value = Math.max(20, top - 5 * Math.floor(Math.min(...levels) / 5));
  draw();
};
el('spectrum').onclick = (e) => {
  if (!trace) return;
  const i = graphPoint(e);
  if (i < 0 || i >= trace.db.length) return;
  if (sweep && el('action').value === 'zoom') {
    const f = trace.lo + i * trace.df;
    mode(false);
    setCenter(f / 1e6);
    start(true);
    return;
  }
  if (!sweep && e.shiftKey) {
    setCenter((trace.lo + i * trace.df) / 1e6);
    return;
  }
  mark(i);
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
for (const id of ['ref', 'range', 'showLive', 'showMax', 'showMin']) el(id).oninput = draw;
for (const id of ['hz', 'profile', 'decim', 'shift', 'fft', 'avg', 'corr', 'lo', 'hi', 'step', 'banks'])
  el(id).onchange = () => {
    el('decim').disabled = el('shift').disabled = el('profile').value !== 'stride';
    if (running) start();
  };
window.addEventListener('resize', draw);
draw();
