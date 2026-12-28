'use strict';

const $ = id => document.getElementById(id);
const RUN_GAP = 30 * 60e3;  // Checks closer together than this belong to the same run.
const MAX_LINES = 4;
const FREE_SEARCHES = 250;  // Per month, on SerpApi's free plan.

let state = null;      // The latest /api/state answer.
let selected = null;   // The id of the trip being shown.
let prices = [];      // Its saved prices, oldest first.
let picked = new Map();  // Date pair -> colour slot, for the lines on the chart.

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

async function api(path, body) {
  const response = await fetch(path, body && {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

// Formatting

function money(value, currency) {
  const digits = Number.isInteger(value) ? 0 : 2;
  try {
    return new Intl.NumberFormat(undefined, { style: 'currency', currency,
      minimumFractionDigits: digits, maximumFractionDigits: digits }).format(value);
  } catch { return `${currency} ${value}`; }
}
const shortDay = s => new Date(`${s}T00:00`).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
const moment = t => new Date(t).toLocaleString(undefined,
  { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
const pairKey = r => `${r.outbound_date}|${r.return_date}`;
const pairName = r => r.return_date ? `${shortDay(r.outbound_date)} to ${shortDay(r.return_date)}`
  : `${shortDay(r.outbound_date)}, one way`;
// Flight times are local to each airport, as Google gives them: "2027-04-30 18:30".
const parts = s => /^(\d{4})-(\d\d)-(\d\d) (\d\d):(\d\d)$/.exec(s || '');
function clock(s) {
  const m = parts(s);
  if (!m) return '';
  const h = Number(m[4]);
  return `${h % 12 || 12}:${m[5]} ${h < 12 ? 'AM' : 'PM'}`;
}
function daysLater(from, to) {
  const a = parts(from), b = parts(to);
  if (!a || !b) return 0;
  return Math.round((Date.UTC(b[1], b[2] - 1, b[3]) - Date.UTC(a[1], a[2] - 1, a[3])) / 864e5);
}
const hm = minutes => `${Math.floor(minutes / 60)}h${minutes % 60 ? ` ${String(minutes % 60).padStart(2, '0')}m` : ''}`;
const stopsText = n => n === 0 ? 'Nonstop' : `${n} stop${n === 1 ? '' : 's'}`;
// Short form for the table and tooltip: "Air Canada, 7h 40m, Nonstop".
const flightShort = r => r.airline
  ? [r.airline, r.duration_min ? hm(Number(r.duration_min)) : '', r.stops !== '' ? stopsText(Number(r.stops)) : '']
      .filter(Boolean).join(', ')
  : '';
// Long form under the current price.
function flightLong(r) {
  if (!r.airline) return '';
  const later = daysLater(r.departs, r.arrives);
  const times = r.departs && r.arrives
    ? `${clock(r.departs)} to ${clock(r.arrives)}${later > 0 ? ` (+${later} day${later > 1 ? 's' : ''})` : ''}` : '';
  const via = r.layovers ? ` via ${r.layovers.replace(/; /g, ', ')}` : '';
  return `Outbound: ${[r.airline, times, r.duration_min ? hm(Number(r.duration_min)) : '',
    r.stops !== '' ? stopsText(Number(r.stops)) + via : ''].filter(Boolean).join(' · ')}`;
}

function ago(time) {
  const minutes = Math.max(0, Math.round((Date.now() - time) / 60000));
  if (minutes < 1) return 'Just now';
  const [n, unit] = minutes < 60 ? [minutes, 'minute']
    : minutes < 2880 ? [Math.round(minutes / 60), 'hour'] : [Math.round(minutes / 1440), 'day'];
  return `${n} ${unit}${n === 1 ? '' : 's'} ago`;
}

const routeName = w => `${w.origins.join('/')} to ${w.destinations.join('/')}`;
const tripName = w => w.name || routeName(w);
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

// Trip list and details

const current = () => state.watches.find(w => w.id === selected);

let refreshing = null;
function refresh() {
  // Share one refresh between callers, so an old answer can't replace a newer one.
  return refreshing ??= load().finally(() => { refreshing = null; });
}
async function refreshAfterChange() {
  await refreshing;
  await refresh();
}

let shownKey = '';
async function load() {
  try {
    state = await api('/api/state');
    $('offline').hidden = true;
  } catch {
    $('offline').hidden = false;
    return;
  }
  if (!current()) selected = state.watches[0]?.id ?? null;
  const watch = current();
  // Fetch the history and redraw only when something changed, so the chart doesn't flicker.
  const key = JSON.stringify(watch ?? null);
  if (key !== shownKey) {
    if (watch) {
      try {
        prices = readRows(await api(`/api/history?id=${watch.id}`));
      } catch { return; }
    }
    shownKey = key;
    showTrip();
  }
  showList();
  showTimes();
}

function readRows(rows) {
  rows = rows.map(r => ({ ...r, time: Date.parse(r.checked_at), price: Number(r.price),
      target: r.target ? Number(r.target) : null, alerted: r.alerted === 'true' }))
    .filter(r => Number.isFinite(r.time) && r.price > 0)
    .sort((a, b) => a.time - b.time);
  // Pairs checked in the same run share one x position, so the tooltip lists them together.
  let runStart = -Infinity;
  for (const r of rows) {
    if (r.time - runStart > RUN_GAP) runStart = r.time;
    r.x = runStart;
  }
  return rows;
}

function showList() {
  $('no-key').hidden = state.has_key;
  $('empty').hidden = state.watches.length > 0;
  const focused = document.activeElement?.dataset?.trip;
  $('trips').replaceChildren(...state.watches.map(w => {
    const status = w.checking ? 'Checking…' : w.paused ? 'Paused' : !w.pairs ? 'Dates have passed'
      : w.errors.length ? 'Last check had errors'
      : w.best ? `${pairName(w.best)}` : 'Not checked yet';
    const card = el('button', { onclick: () => select(w.id) },
      el('span', { textContent: tripName(w) }),
      el('span', { className: 'price', textContent: w.best ? money(Number(w.best.price), w.currency) : '–' }),
      el('span', { className: 'note', textContent: status }));
    card.dataset.trip = w.id;
    if (w.id === selected) card.setAttribute('aria-current', 'true');
    return card;
  }));
  if (focused) $('trips').querySelector(`[data-trip="${CSS.escape(focused)}"]`)?.focus();
}

function select(id) {
  if (id !== selected) picked = new Map();
  selected = id;
  refreshAfterChange();
}

function showTrip() {
  const w = current();
  $('trip').hidden = !w;
  document.title = w?.best ? `${money(Number(w.best.price), w.currency)}, ${tripName(w)}` : 'flight-watch';
  if (!w) return;
  $('route').textContent = tripName(w);
  const cabin = { economy: '', premium: 'premium economy', business: 'business', first: 'first class' }[w.travel_class];
  const limits = [w.max_hours && `${hm(Math.round(w.max_hours * 60))} max`,
    w.max_stops === 0 ? 'nonstop' : w.max_stops && `${plural(w.max_stops, 'stop')} max`,
    w.max_layover_hours && `layovers ${hm(Math.round(w.max_layover_hours * 60))} max`].filter(Boolean).join(', ');
  $('summary').textContent = [w.name && routeName(w), w.return_dates.length ? 'Round trip' : 'One way',
    plural(w.adults, 'adult') + (w.children ? `, ${w.children} ${w.children === 1 ? 'child' : 'children'}` : ''),
    cabin, limits && `outbound ${limits}`].filter(Boolean).join(' · ');
  $('check').disabled = w.checking || !state.has_key || !w.pairs;
  $('check').textContent = w.checking ? 'Checking…' : 'Check now';
  $('pause').textContent = w.paused ? 'Resume' : 'Pause';
  $('errors').hidden = !w.errors.length;
  $('errors').replaceChildren(...w.errors.map(e => el('div', { textContent: e })));

  $('prices').hidden = !prices.length;
  $('waiting').hidden = prices.length > 0;
  $('waiting').textContent = w.checking ? 'Checking prices for the first time…'
    : !state.has_key ? 'Prices appear here after the first check. Add a SerpApi key to start.'
    : !w.pairs ? 'Every departure date has passed. Edit the trip to add new ones.'
    : w.errors.length ? 'No prices found yet.' : w.paused ? 'Paused before its first check.'
    : 'Prices appear here after the first check.';
  if (prices.length) showPrices(w);
}

// Every date pair with prices, cheapest first. Pairs whose departure has passed go only
// when others are left.
function pairsNow(w) {
  const today = new Date().toLocaleDateString('en-CA');
  const pairs = new Map();
  for (const r of prices) {
    if (w.pairs && r.outbound_date < today) continue;
    const key = pairKey(r);
    if (!pairs.has(key)) pairs.set(key, { key, rows: [] });
    pairs.get(key).rows.push(r);
  }
  return [...pairs.values()].sort((a, b) => a.rows.at(-1).price - b.rows.at(-1).price);
}

function showPrices(w) {
  const pairs = pairsNow(w);
  $('prices').hidden = !pairs.length;
  if (!pairs.length) return;
  for (const key of [...picked.keys()]) if (!pairs.some(p => p.key === key)) picked.delete(key);
  if (!picked.size) pairs.slice(0, MAX_LINES).forEach((p, i) => picked.set(p.key, i));

  const cash = v => money(v, w.currency);
  const now = pairs[0].rows.at(-1);
  const rows = pairs.flatMap(p => p.rows).sort((a, b) => a.time - b.time);
  const low = rows.reduce((a, b) => b.price < a.price ? b : a);
  const many = pairs.length > 1;
  $('current-label').textContent = many ? 'Cheapest now' : 'Current price';
  $('current').textContent = cash(now.price);
  const gap = w.target === null ? null : w.target - now.price;
  $('versus').textContent = (many ? `${pairName(now)}. ` : '') + (gap === null ? '' : gap > 0
    ? `${cash(gap)} below target` : gap < 0 ? `${cash(-gap)} above target` : 'At target');
  $('flight').textContent = flightLong(now);
  $('lowest').textContent = cash(low.price);
  $('lowest-when').textContent = (many ? `${pairName(low)}, ` : '') + `on ${moment(low.time)}`;

  $('pick-note').hidden = pairs.length <= MAX_LINES;
  $('pairs').replaceChildren(...pairs.map(p => {
    const last = p.rows.at(-1);
    const box = el('input', { type: 'checkbox', checked: picked.has(p.key),
      disabled: !picked.has(p.key) && picked.size >= MAX_LINES });
    box.onchange = () => {
      if (box.checked) {
        const used = new Set(picked.values());
        picked.set(p.key, [0, 1, 2, 3].find(slot => !used.has(slot)));
      } else picked.delete(p.key);
      showPrices(w);
      [...$('pairs').querySelectorAll('input')][pairs.indexOf(p)]?.focus();
    };
    return el('tr', {},
      el('td', {}, pairs.length > 1 ? el('label', {}, box, pairName(last)) : pairName(last)),
      el('td', { textContent: cash(last.price) }),
      el('td', { textContent: cash(Math.min(...p.rows.map(r => r.price))) }),
      el('td', { textContent: flightShort(last) || '–' }));
  }));

  $('rows').replaceChildren(...rows.slice(-80).reverse().map(r => el('tr', {}, ...[
    moment(r.time), pairName(r), cash(r.price), flightShort(r) || '–',
    r.target ? cash(r.target) : '–', r.alerted ? 'Sent' : '–',
  ].map(textContent => el('td', { textContent })))));

  const lines = pairs.filter(p => picked.has(p.key)).map(p => ({ ...p, slot: picked.get(p.key) }))
    .sort((a, b) => a.slot - b.slot);
  const legend = lines.map(p => {
    const key = el('i', { className: 'key' });
    key.style.borderColor = `var(--series-${p.slot + 1})`;
    return el('span', {}, key, pairName(p.rows[0]));
  });
  const drawn = rows.filter(r => picked.has(pairKey(r)));
  if (drawn.some(r => r.alerted)) legend.push(el('span', {}, el('i', { className: 'key alert' }), 'Alert sent'));
  if (drawn.some(r => r.target)) legend.push(el('span', {}, el('i', { className: 'key target' }), 'Target'));
  $('legend').replaceChildren(...legend);
  $('chart')?.setAttribute('aria-label', `Line chart of prices for ${plural(lines.length, 'date pair')}. ` +
    `Cheapest now ${cash(now.price)}, lowest seen ${cash(low.price)}.`);
  drawChart(drawn, lines);
}

function showTimes() {
  const w = current();
  if (!w || !prices.length) return;
  $('checked').textContent = ago(prices.at(-1).time);
  const next = w.next_run * 1000;
  $('next-check').textContent = w.checking ? 'Checking now' : w.paused ? 'Paused'
    : !w.pairs ? 'Every departure date has passed'
    : !state.has_key ? 'Waiting for a SerpApi key'
    : next <= Date.now() ? 'Next check soon' : `Next check ${moment(next)}`;
}

// Ticks on local midnights (or whole hours for a short history), thinned to fit.
function timeTicks(min, max, count) {
  const hours = (max - min) / 36e5;
  const step = hours > 48 ? Math.ceil(hours / 24 / count) * 24
    : [1, 2, 3, 6, 12, 24].find(s => hours / s <= count) || 24;
  const d = new Date(min);
  d.setHours(0, 0, 0, 0);
  const ticks = [];
  while (d.getTime() <= max) {
    if (d.getTime() >= min) ticks.push({ value: d.getTime() });
    if (step >= 24) d.setDate(d.getDate() + step / 24); else d.setHours(d.getHours() + step);
  }
  return ticks;
}

let chart;
function drawChart(rows, pairs) {
  if (!$('chart')) return;
  if (!window.Chart) {
    $('chart').parentElement.textContent = 'The chart needs an internet connection to load. Prices are listed below.';
    return;
  }
  const css = getComputedStyle(document.documentElement);
  const color = name => css.getPropertyValue(`--${name}`).trim();
  const currency = rows[rows.length - 1].currency;
  const hues = pairs.map(p => color(`series-${p.slot + 1}`));
  const first = rows[0].x, last = rows[rows.length - 1].x;
  const pad = Math.max((last - first) * 0.02, 36e5);
  const dots = rows.length / pairs.length <= 60 ? 4 : 0;
  // A gap in the line (null) where there was no target.
  const target = rows.map(r => ({ x: r.x, y: r.target }));
  target.unshift({ x: first - pad, y: rows[0].target });
  target.push({ x: last + pad, y: rows[rows.length - 1].target });

  const lines = pairs.map((p, i) => {
    const hue = hues[i];
    const pick = (yes, no) => p.rows.map(r => r.alerted ? yes : no);
    return {
      label: pairName(p.rows[0]), rows: p.rows, data: p.rows.map(r => ({ x: r.x, y: r.price })),
      borderColor: hue, borderWidth: 2, borderJoinStyle: 'round', borderCapStyle: 'round',
      pointStyle: pick('rectRot', 'circle'), pointRadius: pick(8, dots), pointHoverRadius: pick(10, 6),
      pointBackgroundColor: hue, pointBorderColor: color('surface'), pointBorderWidth: 2,
      pointHoverBorderColor: color('surface'),
    };
  });

  Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
  if (chart) chart.destroy();
  chart = new Chart($('chart'), {
    type: 'line',
    data: { datasets: [
      ...lines,
      { label: 'Target', data: target, borderColor: color('ink-2'), borderWidth: 1.5, borderDash: [6, 4],
        stepped: true, pointRadius: 0, pointHoverRadius: 0, pointHitRadius: 0 },
    ] },
    options: {
      responsive: true, maintainAspectRatio: false,
      animation: matchMedia('(prefers-reduced-motion: reduce)').matches ? false : { duration: 300 },
      interaction: { mode: 'nearest', axis: 'x', intersect: false },
      scales: {
        x: { type: 'linear', min: first - pad, max: last + pad,
          afterBuildTicks: axis => { axis.ticks = timeTicks(axis.min, axis.max, axis.width < 500 ? 4 : 7); },
          grid: { display: false }, border: { color: color('axis') },
          ticks: { color: color('ink-2'), maxRotation: 0, autoSkip: false,
            callback: value => {
              const d = new Date(value);
              return d.getHours() ? d.toLocaleTimeString(undefined, { hour: 'numeric' })
                : d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
            } } },
        y: { grace: '8%', grid: { color: color('grid') }, border: { display: false },
          ticks: { color: color('ink-2'), maxTicksLimit: 6, callback: value => money(value, currency) } },
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          filter: item => item.datasetIndex < lines.length,
          itemSort: (a, b) => a.parsed.y - b.parsed.y,
          backgroundColor: color('ink'), titleColor: color('surface'), bodyColor: color('surface'),
          usePointStyle: true, boxPadding: 4,
          callbacks: {
            title: items => items.length ? moment(items[0].parsed.x) : '',
            label: item => {
              const r = item.dataset.rows[item.dataIndex];
              const name = lines.length > 1 ? `${item.dataset.label}: ` : 'Price ';
              return `${name}${money(r.price, currency)}${r.alerted ? ', alert sent' : ''}`;
            },
            afterLabel: item => {
              const short = flightShort(item.dataset.rows[item.dataIndex]);
              return short ? `   ${short}` : '';
            },
            labelPointStyle: () => ({ pointStyle: 'circle', rotation: 0 }),
            labelColor: item => ({ backgroundColor: item.dataset.borderColor, borderColor: item.dataset.borderColor }),
            footer: () => rows[rows.length - 1].target ? `Target ${money(rows[rows.length - 1].target, currency)}` : '',
          },
          footerColor: color('surface'), footerFont: { weight: 'normal' } },
      },
    },
  });
}

// Trip form

const form = $('trip-form');
let airportList = null;
let editing = null;

async function loadAirports() {
  airportList ??= (await (await fetch('/airports.json')).json()).map(([code, name, city, country, keywords]) => ({
    code, name, city, country, text: fold(`${city} ${name} ${country} ${keywords}`) }));
}
const fold = s => s.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();

function findAirports(query, taken) {
  const words = fold(query).split(/\s+/).filter(Boolean);
  if (!words.length || !airportList) return [];
  const code = query.trim().toUpperCase();
  const starts = a => (` ${a.text}`).includes(` ${words[0]}`);
  // Big airports come first in the file, and sorting keeps that order within each rank.
  return airportList
    .filter(a => !taken.includes(a.code) && (a.code === code || words.every(w => a.text.includes(w))))
    .sort((a, b) => (b.code === code) - (a.code === code) || starts(b) - starts(a))
    .slice(0, 8);
}

function chips(values, label, remove) {
  return el('div', { className: 'chips' }, ...values.map(v => {
    const chip = el('button', { type: 'button', textContent: `${label(v)} ×`, onclick: () => remove(v) });
    chip.setAttribute('aria-label', `Remove ${label(v)}`);
    return chip;
  }));
}

function airportPicker(box, name) {
  let codes = [], options = [], active = 0;
  const input = el('input', { id: `${box.id}-input`, placeholder: 'City or airport code', autocomplete: 'off' });
  const list = el('ul', { className: 'options', id: `${box.id}-options`, hidden: true });
  let tags = el('div');
  input.setAttribute('role', 'combobox');
  input.setAttribute('aria-controls', list.id);
  input.setAttribute('aria-autocomplete', 'list');
  list.setAttribute('role', 'listbox');
  box.append(tags, input, list);

  function show() {
    list.hidden = !options.length;
    input.setAttribute('aria-expanded', String(!list.hidden));
    list.replaceChildren(...options.map((a, i) => {
      const item = el('li', { id: `${list.id}-${i}` }, `${a.city || a.name} (${a.code})`,
        el('small', { textContent: `${a.name}, ${a.country}` }));
      item.setAttribute('role', 'option');
      item.setAttribute('aria-selected', String(i === active));
      // mousedown, so the choice lands before the input loses focus.
      item.onmousedown = event => { event.preventDefault(); add(a.code); };
      return item;
    }));
    if (list.hidden) input.removeAttribute('aria-activedescendant');
    else {
      input.setAttribute('aria-activedescendant', `${list.id}-${active}`);
      list.children[active].scrollIntoView({ block: 'nearest' });
    }
  }
  function redraw() {
    const next = chips(codes, code => {
      const found = airportList?.find(a => a.code === code);
      return found?.city ? `${found.city} (${code})` : code;
    }, code => { codes = codes.filter(c => c !== code); redraw(); input.focus(); });
    tags.replaceWith(next);
    tags = next;
  }
  function add(code) {
    if (!codes.includes(code)) codes.push(code);
    input.value = '';
    options = [];
    show();
    redraw();
  }
  // Text left in the box counts if it's an airport code. Otherwise say so instead of losing it.
  function finish() {
    const code = input.value.trim().toUpperCase();
    if (/^[A-Z]{3}$/.test(code) && (codes.includes(code) || airportList?.some(a => a.code === code))) add(code);
  }
  input.oninput = () => { active = 0; options = findAirports(input.value, codes); show(); };
  input.onblur = () => { options = []; show(); finish(); };
  input.onkeydown = event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      if (options.length) add(options[active].code);
      else if (/^[a-z]{3}$/i.test(input.value.trim())) add(input.value.trim().toUpperCase());
    } else if ((event.key === 'ArrowDown' || event.key === 'ArrowUp') && options.length) {
      event.preventDefault();
      active = (active + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length;
      show();
    } else if (event.key === 'Escape' && options.length) {
      event.preventDefault();
      options = [];
      show();
    }
  };
  return {
    get: () => codes,
    set: values => { codes = [...values]; input.value = ''; options = []; show(); redraw(); },
    check: () => {
      finish();
      if (input.value.trim()) throw new Error(`Choose an airport from the list for "${input.value.trim()}" (${name})`);
    },
  };
}

function datePicker(box, name) {
  let days = [];
  const first = el('input', { type: 'date' }), last = el('input', { type: 'date' });
  const add = el('button', { type: 'button', textContent: 'Add' });
  let tags = el('div');
  box.append(tags, el('div', { className: 'add-dates' },
    el('label', {}, 'Date', first), el('label', {}, 'Through (optional)', last), add));

  function redraw() {
    const next = chips(days, d => new Date(`${d}T00:00`).toLocaleDateString(undefined,
      { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' }),
      d => { days = days.filter(x => x !== d); redraw(); first.focus(); });
    tags.replaceWith(next);
    tags = next;
    showUsage();
  }
  function take() {
    if (!first.value && !last.value) return;
    if (!first.value) throw new Error(`${name}: choose the first date too`);
    const end = last.value || first.value;
    if (end < first.value) throw new Error(`${name}: the "through" date is before the first one`);
    if (Date.parse(end) - Date.parse(first.value) > 60 * 864e5) throw new Error(`${name}: add up to 60 days at a time`);
    const found = new Set(days);
    for (let t = Date.parse(first.value); t <= Date.parse(end); t += 864e5) {
      found.add(new Date(t).toISOString().slice(0, 10));
    }
    days = [...found].sort();
    first.value = last.value = '';
    redraw();
  }
  add.onclick = () => attempt(form, take);
  for (const input of [first, last]) {
    input.onkeydown = event => {
      if (event.key === 'Enter') { event.preventDefault(); attempt(form, take); }
    };
  }
  return {
    get: () => days,
    set: values => {
      days = [...values];
      first.value = last.value = '';
      const now = new Date().toLocaleDateString('en-CA');
      first.min = last.min = now;
      redraw();
    },
    check: take,  // A date chosen but not added yet still counts.
  };
}

// Run something from a form and show what went wrong, if anything, in that form.
async function attempt(target, action) {
  const box = target.querySelector('.error');
  box.textContent = '';
  try {
    await action();
    return true;
  } catch (error) {
    box.textContent = error instanceof TypeError ? "Couldn't reach flight-watch. Is it still running?" : error.message;
    box.scrollIntoView({ block: 'nearest' });
    return false;
  }
}

const pickers = {};
pickers.origins = airportPicker($('from'), 'From');
pickers.destinations = airportPicker($('to'), 'To');
pickers.outbound_dates = datePicker($('outbound'), 'Departure dates');
pickers.return_dates = datePicker($('return'), 'Return dates');

function countPairs(w) {
  const today = new Date().toLocaleDateString('en-CA');
  let count = 0;
  for (const out of w.outbound_dates) {
    if (out < today) continue;
    for (const back of w.return_dates.length ? w.return_dates : [null]) {
      const nights = back && Math.round((Date.parse(back) - Date.parse(out)) / 864e5);
      if (!back || (nights >= (Number(w.min_nights) || 0) &&
          (w.max_nights === '' || w.max_nights === null || nights <= Number(w.max_nights)))) count++;
    }
  }
  return count;
}
const perMonth = (pairs, hours) => Math.ceil(pairs * 30 * 24 / hours);

function showUsage() {
  if (!pickers.return_dates) return;  // Still setting up.
  $('nights').hidden = !pickers.return_dates.get().length;
  const w = readForm();
  const pairs = countPairs(w);
  if (!pairs) { $('usage').textContent = ''; return; }
  const mine = perMonth(pairs, Number(w.interval_hours));
  const others = state.watches.filter(o => o.id !== editing && !o.paused)
    .reduce((sum, o) => sum + perMonth(o.pairs, o.interval_hours), 0);
  const total = mine + others;
  $('usage').textContent = `${plural(pairs, w.return_dates.length ? 'date pair' : 'date')}, about ${plural(mine, 'search')
    .replace(/searchs$/, 'searches')} a month` + (others ? `, or ${total} with your other trips` : '') + '. ' +
    (total > FREE_SEARCHES ? `That's over SerpApi's free ${FREE_SEARCHES}. Use fewer dates or check less often.`
      : `SerpApi's free plan has ${FREE_SEARCHES}.`);
}

function readForm() {
  const data = Object.fromEntries(new FormData(form));
  for (const [key, picker] of Object.entries(pickers)) data[key] = picker.get();
  return data;
}

function openTrip(w) {
  editing = w?.id ?? null;
  const last = state.watches.at(-1);
  const values = w ?? { name: '', origins: last?.origins ?? [], destinations: [], outbound_dates: [], return_dates: [],
    currency: last?.currency ?? 'USD', adults: 1, children: 0, travel_class: 'economy', interval_hours: 12 };
  $('trip-heading').textContent = w ? 'Edit trip' : 'Add trip';
  form.querySelector('.error').textContent = '';
  for (const input of form.elements) {
    if (!input.name) continue;
    if (input.name === 'interval_hours' && ![...input.options].some(o => Number(o.value) === values.interval_hours)) {
      input.append(new Option(`${values.interval_hours} hours`, values.interval_hours));
    }
    input.value = values[input.name] ?? '';
  }
  $('more').open = Boolean(w && (w.adults !== 1 || w.children || w.travel_class !== 'economy' ||
    [w.max_hours, w.max_stops, w.max_layover_hours].some(v => v !== null)));
  for (const [key, picker] of Object.entries(pickers)) picker.set(values[key]);
  $('trip-dialog').showModal();
  // Chips show codes until the city names arrive.
  loadAirports().then(() => { for (const key of ['origins', 'destinations']) pickers[key].set(pickers[key].get()); });
}

form.addEventListener('input', showUsage);
form.onsubmit = async event => {
  event.preventDefault();
  let id;
  const saved = await attempt(form, async () => {
    for (const picker of Object.values(pickers)) picker.check();
    const data = readForm();
    if (!data.return_dates.length) data.min_nights = data.max_nights = '';
    ({ id } = await api('/api/watch', { ...data, id: editing }));
  });
  if (!saved) return;
  $('trip-dialog').close();
  if (!state.has_key) openSettings();
  select(id);
};

// Settings form

const settings = $('settings-form');
function openSettings() {
  settings.reset();
  settings.querySelector('.error').textContent = $('test-result').textContent = '';
  settings.api_key.placeholder = state.has_key ? 'Saved. Paste a new key to replace it' : 'Paste your key';
  settings.topic.value = state.topic;
  $('settings-dialog').showModal();
}
async function saveSettings() {
  const data = { topic: settings.topic.value };
  if (settings.api_key.value.trim()) data.api_key = settings.api_key.value;
  await api('/api/settings', data);
}
settings.onsubmit = async event => {
  event.preventDefault();
  if (await attempt(settings, saveSettings)) {
    $('settings-dialog').close();
    refreshAfterChange();
  }
};
$('make-topic').onclick = () => {
  const bytes = crypto.getRandomValues(new Uint8Array(10));
  settings.topic.value = 'flights-' + [...bytes].map(b => b.toString(36).padStart(2, '0')).join('');
  $('test-result').textContent = 'Subscribe to this topic in the ntfy app, then send a test alert.';
};
$('test-alert').onclick = () => attempt(settings, async () => {
  $('test-result').textContent = 'Saving and sending…';
  try {
    await saveSettings();
    await api('/api/test-alert', {});
    $('test-result').textContent = 'Sent. It should reach your phone within a minute.';
  } catch (error) {
    $('test-result').textContent = '';
    throw error;
  }
});

// Buttons

for (const button of document.querySelectorAll('.cancel')) button.onclick = () => button.closest('dialog').close();
$('add-trip').onclick = () => state && openTrip(null);
$('open-settings').onclick = $('add-key').onclick = () => state && openSettings();
$('edit').onclick = () => openTrip(current());

async function act(path, body) {
  try {
    await api(path, body);
  } catch (error) {
    alert(error instanceof TypeError ? "Couldn't reach flight-watch. Is it still running?" : error.message);
  }
  refreshAfterChange();
}
$('check').onclick = () => act('/api/check', { id: selected });
$('pause').onclick = () => act('/api/pause', { id: selected, paused: !current().paused });
$('delete').onclick = () => {
  if (confirm(`Delete "${tripName(current())}"? It stops being checked.`)) act('/api/delete', { id: selected });
};

matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
  if (state && current() && prices.length) showPrices(current());
});
refresh();
setInterval(() => { if (!document.hidden) refresh(); }, 3000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
