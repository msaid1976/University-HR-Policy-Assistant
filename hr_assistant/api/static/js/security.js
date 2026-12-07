// Blocked questions: review only. Question text is only ever set with textContent.
const filter = document.getElementById('filter');
const listStatus = document.getElementById('listStatus');
const rows = document.getElementById('blockedRows');
const LABELS = { open: 'to review', attack: 'real attack', false_alarm: 'false alarm' };

const json = (method, body) => ({ method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

async function act(request, done) {
  try {
    await request();
    await load();
    listStatus.textContent = done;
  } catch (e) {
    await load();
    listStatus.textContent = e.message;
  }
  listStatus.focus();
}

function blockedRow(item) {
  const who = item.user_email || item.user_id;
  const row = el('tr');
  const head = el('th');
  head.scope = 'row';
  head.append(el('span', 'thread-title', formatDate(item.at, true)), el('span', 'muted', who));
  if (item.user_active === false) head.appendChild(el('span', 'badge warn', 'suspended'));

  const category = el('td', '', item.category.replaceAll('_', ' '));
  const question = el('td', 'long-text', item.question);
  const status = el('td');
  status.appendChild(el('span', item.status === 'open' ? 'badge warn' : 'badge ok', LABELS[item.status]));

  const actions = el('div', 'actions');
  [['attack', 'Real attack'], ['false_alarm', 'False alarm']].forEach(([verdict, label]) => {
    if (item.status === verdict) return;
    const node = button(label, 'btn btn-small', () => act(
      () => api(`/api/admin/blocked-questions/${item.id}/decide`, json('POST', { verdict })),
      `Marked as ${LABELS[verdict]}.`,
    ));
    node.setAttribute('aria-label', `${label}: question from ${who}`);
    actions.appendChild(node);
  });
  if (item.user_active === true) {
    const suspend = button('Suspend user', 'btn btn-small btn-danger', async () => {
      if (!(await confirmDialog(`Suspend ${who}? They are signed out and cannot sign in until activated under Users.`))) return;
      await act(() => api(`/api/admin/users/${item.user_id}`, json('PATCH', { active: false })), `${who} is suspended.`);
    });
    suspend.setAttribute('aria-label', `Suspend user ${who}`);
    actions.appendChild(suspend);
  }
  const actionCell = el('td');
  actionCell.appendChild(actions);
  row.append(head, category, question, status, actionCell);
  return row;
}

async function load() {
  try {
    const items = await api(`/api/admin/blocked-questions?status=${encodeURIComponent(filter.value)}`);
    rows.replaceChildren(...items.map(blockedRow));
    listStatus.textContent = items.length === 1 ? '1 question.' : `${items.length} questions.`;
  } catch (e) { listStatus.textContent = `The list could not be loaded. ${e.message}`; }
}

filter.addEventListener('change', load);
document.getElementById('refresh').addEventListener('click', load);
load();
