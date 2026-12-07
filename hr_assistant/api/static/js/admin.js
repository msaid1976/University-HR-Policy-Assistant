// HR review queue.
const list = document.getElementById('reviews');
const statusLine = document.getElementById('status');
const filter = document.getElementById('statusFilter');
const DONE = { approve: 'Review approved.', edit: 'Edited answer sent.', reject: 'Review rejected.' };
let deciding = false;
let listRequest = 0;

function field(card, label, text) {
  card.appendChild(el('h3', '', label));
  card.appendChild(el('p', 'quoted', text));
}

function reviewCard(r) {
  const card = el('article', 'card');
  const title = el('h2', '', r.kind === 'document' ? `Document approval: ${r.question}` : `Answer review: ${r.reason}`);
  title.id = `review-${r.id}`;
  card.setAttribute('aria-labelledby', title.id);
  card.appendChild(title);
  const overdue = r.status === 'escalated';
  card.appendChild(el('span', overdue ? 'badge warn' : 'badge', overdue ? 'overdue' : r.status));
  card.appendChild(el('p', 'muted small', `Due ${formatDate(r.due_at, true)} · created ${formatDate(r.created_at, true)} · id ${r.id}`));
  if (r.kind === 'chat') {
    field(card, 'Employee question', r.question || '(none)');
    field(card, 'Draft answer', r.draft || '(no draft: write an answer below)');
  } else if (r.reason !== 'new_document') {
    card.appendChild(el('p', 'warning', `Held by the ingestion scan: ${r.reason}`));
  }
  if (r.decision) {
    card.appendChild(el('p', 'muted', `Decision: ${r.decision} by ${r.decided_by} at ${formatDate(r.decided_at, true)}`));
  }
  if (r.status === 'pending' || r.status === 'escalated') card.appendChild(actionsFor(r, card));
  card.appendChild(auditTrail(r));
  return card;
}

function actionsFor(r, card) {
  const actions = el('div', 'actions');
  const approve = button(r.kind === 'document' ? 'Approve and publish' : 'Approve draft', 'btn btn-primary', () => decide(r.id, 'approve'));
  approve.disabled = r.kind === 'chat' && !r.draft;
  actions.appendChild(approve);
  if (r.kind === 'chat') {
    const text = el('textarea');
    text.id = `answer-${r.id}`;
    text.rows = 5;
    text.maxLength = 4000;
    text.value = r.draft || '';
    const label = el('label', '', 'Edited answer');
    label.htmlFor = text.id;
    card.append(label, text);
    actions.appendChild(button('Send edited answer', 'btn', () => {
      if (!text.value.trim()) {
        statusLine.textContent = 'Write an answer first.';
        text.focus();
        return;
      }
      decide(r.id, 'edit', text.value);
    }));
  }
  actions.appendChild(button(r.kind === 'document' ? 'Reject (archive)' : 'Reject', 'btn btn-danger', async () => {
    if (await confirmDialog()) decide(r.id, 'reject');
  }));
  return actions;
}

function auditTrail(r) {
  const details = el('details', 'audit');
  details.appendChild(el('summary', '', 'Audit trail'));
  const rows = el('ul');
  details.appendChild(rows);
  details.addEventListener('toggle', async () => {
    if (!details.open) return;
    try {
      const entries = await api(`/api/admin/reviews/${r.id}/audit`);
      rows.replaceChildren(...entries.map((a) => el('li', '', `${formatDate(a.at, true)} · ${a.actor} · ${a.action} ${a.detail}`)));
    } catch (e) { rows.replaceChildren(el('li', '', e.message)); }
  });
  return details;
}

async function decide(id, action, answer) {
  if (deciding) return;
  deciding = true;
  statusLine.textContent = 'Saving the decision…';
  let outcome = DONE[action];
  try {
    const options = { method: 'POST' };
    if (action === 'edit') {
      options.headers = { 'Content-Type': 'application/json' };
      options.body = JSON.stringify({ answer });
    }
    await api(`/api/admin/reviews/${id}/${action}`, options);
  } catch (e) {
    // The cards are not rebuilt, so an edited answer is not lost.
    deciding = false;
    statusLine.textContent = `The decision was not saved. ${e.message} Your text is still here; refreshing the list will replace it.`;
    statusLine.focus();
    return;
  }
  await load();
  deciding = false;
  statusLine.textContent = outcome;
  statusLine.focus(); // the decided card is gone: put the keyboard somewhere sensible
}

async function load() {
  const mine = ++listRequest;
  try {
    const rows = await api(`/api/admin/reviews?status=${encodeURIComponent(filter.value)}`);
    if (mine !== listRequest) return;
    list.replaceChildren(...rows.map(reviewCard));
    statusLine.textContent = rows.length === 1 ? '1 review.' : `${rows.length || 'No'} reviews.`;
  } catch (e) {
    if (mine === listRequest) statusLine.textContent = e.message;
  }
}

filter.addEventListener('change', load);
document.getElementById('refresh').addEventListener('click', load);
load();
