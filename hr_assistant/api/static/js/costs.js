// Cost dashboard. Server text is only ever set with textContent (no HTML parsing of server data).
const statusLine = document.getElementById('status');
const daysSelect = document.getElementById('days');
const userDay = document.getElementById('userDay');
let report = null;

function cell(row, text) {
  const td = document.createElement('td');
  td.textContent = text;
  row.appendChild(td);
}

function usd(value) {
  return `$${Number(value || 0).toFixed(value && value < 0.01 ? 6 : 4)}`;
}

function tile(container, label, value) {
  const box = document.createElement('div');
  box.className = 'cost-tile';
  const name = document.createElement('span');
  name.textContent = label;
  const number = document.createElement('strong');
  number.textContent = value;
  box.append(name, number);
  container.appendChild(box);
}

function renderUsers() {
  const rows = document.getElementById('userRows');
  rows.replaceChildren();
  const day = (report?.days || []).find((d) => d.day === userDay.value);
  if (!day || !day.top_users.length) {
    const row = document.createElement('tr');
    cell(row, 'No requests on this day');
    rows.appendChild(row);
    return;
  }
  for (const u of day.top_users) {
    const row = document.createElement('tr');
    cell(row, u.user);
    cell(row, String(u.requests));
    cell(row, usd(u.cost_usd));
    rows.appendChild(row);
  }
}

function render() {
  const days = report.days;
  const sum = (key) => days.reduce((total, d) => total + d[key], 0);
  const requests = sum('requests');
  const totals = document.getElementById('totals');
  totals.replaceChildren();
  tile(totals, 'Cost', usd(sum('cost_usd')));
  tile(totals, 'Requests', String(requests));
  tile(totals, 'Cache hit rate', requests ? `${Math.round((100 * sum('cache_hits')) / requests)}%` : '–');
  tile(totals, 'Cost per request', requests ? usd(sum('cost_usd') / requests) : '–');
  tile(totals, 'Unpriced model calls', String(sum('unpriced_calls')));

  const rows = document.getElementById('dayRows');
  rows.replaceChildren();
  for (const d of days) {
    const row = document.createElement('tr');
    cell(row, d.day);
    cell(row, String(d.requests));
    cell(row, String(d.cache_hits));
    cell(row, String(d.llm_calls));
    cell(row, String(d.prompt_tokens + d.completion_tokens));
    cell(row, String(d.users));
    cell(row, usd(d.cost_usd));
    cell(row, d.requests ? usd(d.cost_usd / d.requests) : '–');
    rows.appendChild(row);
  }

  const selected = userDay.value;
  userDay.replaceChildren();
  for (const d of days) {
    const option = document.createElement('option');
    option.value = d.day;
    option.textContent = d.day;
    userDay.appendChild(option);
  }
  if (days.some((d) => d.day === selected)) userDay.value = selected;
  renderUsers();

  const prices = document.getElementById('priceRows');
  prices.replaceChildren();
  for (const [model, [input, output]] of Object.entries(report.prices)) {
    const row = document.createElement('tr');
    cell(row, model);
    cell(row, `$${input}`);
    cell(row, `$${output}`);
    prices.appendChild(row);
  }
}

async function load() {
  statusLine.textContent = 'Loading…';
  try {
    const res = await send(`/api/admin/costs?days=${encodeURIComponent(daysSelect.value)}`);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
    report = data;
    render();
    statusLine.textContent = `Updated ${new Date().toLocaleTimeString()}`;
  } catch (error) {
    statusLine.textContent = error.message;
  }
}

daysSelect.addEventListener('change', load);
userDay.addEventListener('change', renderUsers);
document.getElementById('refresh').addEventListener('click', load);
load();
