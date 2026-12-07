// Employee chat: conversation list, streamed answers, citations, feedback and escalation.
const chat = document.getElementById('chat');
const welcome = document.getElementById('welcome');
const form = document.getElementById('chatForm');
const question = document.getElementById('question');
const sendButton = document.getElementById('send');
const progress = document.getElementById('progress');
const chatError = document.getElementById('chatError');
const waiting = document.getElementById('waiting');
const threadList = document.getElementById('threadList');
const threadsStatus = document.getElementById('threadsStatus');
const threadsPanel = document.getElementById('threadsPanel');
const threadsToggle = document.getElementById('threadsToggle');
const newThread = document.getElementById('newThread');
const reportDialog = document.getElementById('reportDialog');
const reportForm = document.getElementById('reportForm');
const reportComment = document.getElementById('reportComment');
const reportError = document.getElementById('reportError');

const SOURCES = {
  private_kb: 'From company policy documents',
  insufficient_evidence: 'Not enough evidence in the policy documents',
  out_of_scope: 'Outside HR policy',
  guardrails: 'Safety check',
  direct: 'General reply',
  hr_review: 'From the HR review',
  hr_review_pending: 'Waiting for HR',
};
const ESCALATION_TEXT = 'Please pass my question to the HR team.';
const WAITING_TEXT = 'This conversation is waiting for the HR team.';
const NOT_SENT_TEXT = 'Your question has not reached the HR team yet. Press “Check for a reply” to try again.';
const AI_LABEL = 'AI-generated — verify with HR.';
// Replies with fixed wording (refusals, support messages, "not enough evidence"): no AI label.
const FIXED_REPLIES = ['guardrails', 'out_of_scope', 'insufficient_evidence', 'hr_review_pending'];
const HR_LABELS = {
  approve: 'AI draft, reviewed by the HR team. Ask HR if anything is unclear.',
  edit: 'Written or edited by the HR team. Ask HR if anything is unclear.',
  reject: 'Reply from the HR review.',
};

let threadId = null; // the server creates it with the first answer
let busy = false; // one request that changes the conversation at a time
let paused = false; // the open conversation waits for HR
let reportTarget = null;
let reportOpening = 0; // which opening of the report dialog a request belongs to
let reportSending = false;
let listRequest = 0;

function setBusy(value) {
  busy = value;
  chat.setAttribute('aria-busy', String(value));
  // aria-disabled keeps keyboard focus where it is; the handlers check `busy`.
  sendButton.setAttribute('aria-disabled', String(value));
  newThread.setAttribute('aria-disabled', String(value));
  markBusy();
}

function markBusy() {
  document.querySelectorAll('.thread button, .escalation button').forEach((node) => {
    node.setAttribute('aria-disabled', String(busy));
  });
}

function setPaused(value) {
  paused = value;
  waiting.classList.toggle('hidden', !value);
  form.classList.toggle('hidden', value);
}

function withLines(node, text) {
  String(text).split('\n').forEach((line, i) => {
    if (i) node.appendChild(document.createElement('br'));
    node.appendChild(document.createTextNode(line));
  });
}

function citationItem(c) {
  const item = el('li');
  const name = c.document || c.title;
  if (/^https?:\/\//i.test(c.url || '')) {
    const link = el('a', 'citation-title', name);
    link.href = c.url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    item.appendChild(link);
  } else {
    item.appendChild(el('span', 'citation-title', name));
  }
  if (c.version) item.appendChild(el('span', 'citation-detail', `Version ${c.version}`));
  if (c.effective_from) {
    const detail = el('span', 'citation-detail', 'Effective ');
    const time = el('time', '', formatDate(c.effective_from));
    time.dateTime = c.effective_from;
    detail.appendChild(time);
    item.appendChild(detail);
  }
  return item;
}

function addMessage(role, text, data = {}) {
  welcome.classList.add('hidden');
  const message = el('article', `message ${role}`);
  message.appendChild(el('h2', 'speaker', role === 'user' ? 'You' : 'Assistant'));
  const body = el('p', 'message-text');
  withLines(body, text);
  message.appendChild(body);
  if (role === 'assistant') decorate(message, data);
  chat.appendChild(message);
  // Scrolls the log (or, on small screens, the page). A long answer is shown from its start.
  message.scrollIntoView({ block: message.offsetHeight > window.innerHeight / 2 ? 'start' : 'nearest' });
  return message;
}

// Who wrote an answer, as far as it must be said: null for fixed replies.
function authorship(data) {
  if (FIXED_REPLIES.includes(data.source_used)) return null;
  if (data.source_used !== 'hr_review') return AI_LABEL;
  return HR_LABELS[data.review_decision] || 'Reviewed by the HR team. Ask HR if anything is unclear.';
}

function decorate(message, data) {
  const source = SOURCES[data.source_used];
  if (source) {
    const line = el('p', 'answer-source', source);
    if (data.cached) line.appendChild(el('span', 'badge', 'Saved answer'));
    message.appendChild(line);
  }
  const citations = data.citations || [];
  if (citations.length) {
    const box = el('div', 'citations');
    box.appendChild(el('h3', '', 'Sources'));
    const list = el('ul');
    list.append(...citations.map(citationItem));
    box.appendChild(list);
    message.appendChild(box);
  }
  const label = authorship(data);
  if (label) message.appendChild(el('p', 'verify', label));
  if ((data.trace || []).length) {
    const details = el('details', 'trace');
    details.appendChild(el('summary', '', 'How this answer was produced'));
    const steps = el('ol');
    steps.append(...data.trace.map((step) => el('li', '', step)));
    details.appendChild(steps);
    message.appendChild(details);
  }
  if (data.message_id && data.thread_id) message.appendChild(feedbackBar(data.thread_id, data.message_id));
  if (data.escalation_available) message.appendChild(escalation());
}

function sendFeedback(target, body) {
  return api('/api/feedback', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ thread_id: target.thread, message_id: target.message, ...body }),
  });
}

function feedbackBar(thread, messageId) {
  const bar = el('div', 'feedback-bar');
  bar.setAttribute('role', 'group');
  bar.setAttribute('aria-label', 'Rate this answer');
  const status = el('span', 'feedback-status');
  status.setAttribute('role', 'status');
  const target = { thread, message: messageId, status };
  const ratings = [
    ['Helpful', 1, 'Thanks for the feedback.'],
    ['Not helpful', -1, 'Thanks. This answer will be reviewed.'],
  ];
  const buttons = ratings.map(([label, rating, thanks]) => {
    const node = button(label, 'btn btn-small', async () => {
      try {
        await sendFeedback(target, { rating });
        buttons.forEach((other) => other.setAttribute('aria-pressed', String(other === node)));
        status.textContent = thanks;
      } catch (e) { status.textContent = `Feedback was not saved. ${e.message}`; }
    });
    node.setAttribute('aria-pressed', 'false');
    return node;
  });
  const report = button('Report wrong answer', 'btn btn-small', () => {
    reportOpening += 1;
    reportSending = false;
    reportTarget = target;
    reportComment.value = '';
    reportError.textContent = '';
    reportDialog.showModal();
  });
  bar.append(...buttons, report, status);
  return bar;
}

reportForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const target = reportTarget;
  const opening = reportOpening;
  if (!target || reportSending) return;
  reportSending = true;
  // The dialog may be closed, or reopened for another answer, before the request ends.
  const stillOpen = () => opening === reportOpening && reportDialog.open;
  try {
    await sendFeedback(target, { rating: -1, report: true, comment: reportComment.value.trim() });
    target.status.textContent = 'Reported. Thank you.';
    if (stillOpen()) reportDialog.close();
  } catch (e) {
    const text = `The report was not sent. ${e.message}`;
    if (stillOpen()) reportError.textContent = text;
    else target.status.textContent = text;
  } finally {
    if (opening === reportOpening) reportSending = false;
  }
});

function escalation() {
  const box = el('div', 'escalation');
  const offer = button('Pass my question to HR', 'btn btn-primary', () => escalate(box));
  offer.setAttribute('aria-disabled', String(busy));
  box.appendChild(offer);
  return box;
}

// Shows an answer from the stream's final event or an escalation.
function showAnswer(data) {
  if (data.thread_id) threadId = data.thread_id;
  addMessage('assistant', data.answer, data);
  setWaitingText(false);
  setPaused(data.status === 'pending_review');
}

// Reads server-sent events from a POST response (EventSource can only GET).
async function* serverEvents(res) {
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += value.replace(/\r/g, '');
    let end = buffer.indexOf('\n\n');
    while (end !== -1) {
      const lines = buffer.slice(0, end).split('\n');
      buffer = buffer.slice(end + 2);
      const name = lines.find((line) => line.startsWith('event:'));
      const data = lines.filter((line) => line.startsWith('data:')).map((line) => line.slice(5).trimStart()).join('\n');
      if (name && data) yield { event: name.slice(6).trim(), data: JSON.parse(data) };
      end = buffer.indexOf('\n\n');
    }
  }
}

async function streamAnswer(text) {
  const payload = threadId ? { question: text, thread_id: threadId } : { question: text };
  const res = await send('/api/chat/stream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw await failure(res);
  for await (const { event, data } of serverEvents(res)) {
    // A step without a description arrives as its internal name ("cache_store"): keep the last one.
    if (event === 'progress' && !/^[a-z_]+$/.test(data.step)) progress.textContent = `Working: ${data.step}`;
    if (event === 'final') return data;
    if (event === 'error') throw new Error(`${data.detail} (reference ${data.request_id})`);
  }
  throw new Error('The connection ended before the answer arrived.');
}

async function ask(text) {
  if (busy || paused) return;
  setBusy(true);
  chatError.textContent = '';
  progress.textContent = 'Working on your question…';
  // The offer only covers the last unanswered question: a successful new turn withdraws it.
  const offers = [...chat.querySelectorAll('.escalation')];
  const sent = addMessage('user', text);
  let conflict = null;
  question.value = '';
  try {
    const data = await streamAnswer(text);
    progress.textContent = '';
    // A blocked question changes nothing on the server, so an earlier offer still stands.
    if (data.source_used !== 'guardrails' || data.message_id) offers.forEach((node) => node.remove());
    showAnswer(data);
    if (paused) document.getElementById('checkReply').focus(); // the question box is gone
  } catch (e) {
    progress.textContent = '';
    if (e.status === 404) threadId = null; // the conversation is gone: the next send starts a new one
    sent.classList.add('failed');
    sent.appendChild(el('p', 'verify', 'Not answered.'));
    if (!question.value) question.value = text; // keep it, to try again
    chatError.textContent = e.message;
    if (e.status === 409 && threadId) conflict = e.message;
  } finally {
    setBusy(false);
    loadThreads();
  }
  if (conflict) {
    // The conversation changed elsewhere (for example it now waits for HR): show it as it is.
    await openThread(threadId);
    chatError.textContent = conflict;
  }
}

async function escalate(box) {
  if (busy || !threadId) return;
  setBusy(true);
  chatError.textContent = '';
  progress.textContent = 'Passing your question to HR…';
  try {
    const data = await api(`/api/threads/${encodeURIComponent(threadId)}/escalate`, { method: 'POST' });
    box.remove();
    addMessage('user', ESCALATION_TEXT);
    showAnswer(data);
    (paused ? document.getElementById('checkReply') : question).focus();
  } catch (e) {
    chatError.textContent = e.message;
  } finally {
    progress.textContent = '';
    setBusy(false);
    loadThreads();
  }
}

function setWaitingText(missing) {
  document.getElementById('waitingText').textContent = missing ? NOT_SENT_TEXT : WAITING_TEXT;
}

function clearChat() {
  chat.querySelectorAll('.message').forEach((node) => node.remove());
  chatError.textContent = '';
  progress.textContent = '';
}

function startNew() {
  if (busy) return;
  threadId = null;
  clearChat();
  welcome.classList.remove('hidden');
  setPaused(false);
  setWaitingText(false);
  markCurrent();
  showThreads(false);
  question.focus();
}

async function openThread(id) {
  if (busy) return;
  setBusy(true);
  chatError.textContent = '';
  progress.textContent = 'Loading the conversation…';
  try {
    // What is on screen stays until the conversation has arrived.
    const data = await api(`/api/threads/${encodeURIComponent(id)}`);
    clearChat();
    welcome.classList.add('hidden');
    threadId = data.thread_id;
    data.messages.forEach((m, i) => {
      const last = i === data.messages.length - 1;
      addMessage(m.role, m.content, {
        ...m,
        message_id: m.id,
        thread_id: data.thread_id,
        escalation_available: last && data.escalation_available,
      });
    });
    if (data.pending_review) {
      if (data.pending_question) addMessage('user', data.pending_question);
      const holding = data.review_missing
        ? NOT_SENT_TEXT
        : 'The HR team is reviewing this question. Their reply will appear here.';
      addMessage('assistant', holding, { source_used: 'hr_review_pending' });
    }
    setWaitingText(data.review_missing);
    setPaused(data.pending_review);
    if (data.review_missing) progress.textContent = 'Not yet passed to HR.';
    else progress.textContent = data.pending_review ? 'Still waiting for HR.' : 'Conversation loaded.';
    markCurrent();
    showThreads(false);
    document.getElementById('main').focus({ preventScroll: true });
    chat.querySelector('.message:last-of-type')?.scrollIntoView({ block: 'nearest' });
  } catch (e) {
    progress.textContent = '';
    if (e.status === 404) {
      if (id === threadId) {
        threadId = null;
        clearChat();
        welcome.classList.remove('hidden');
        setPaused(false);
        setWaitingText(false);
      }
      loadThreads();
    }
    chatError.textContent = e.message;
  } finally {
    setBusy(false);
  }
}

async function removeThread(item) {
  if (busy) return;
  const cancels = item.pending_review ? ' The question waiting for HR will be cancelled.' : '';
  const sure = await confirmDialog(`“${item.title}” and its feedback will be deleted.${cancels} HR review records and audit records are kept for their retention periods. This cannot be undone.`);
  if (!sure || busy) return;
  setBusy(true);
  try {
    await api(`/api/threads/${encodeURIComponent(item.thread_id)}`, { method: 'DELETE' });
  } catch (e) {
    chatError.textContent = e.message;
    return;
  } finally {
    setBusy(false);
  }
  if (item.thread_id === threadId) startNew();
  await loadThreads();
  threadsStatus.textContent = 'Conversation deleted.';
  showThreads(true);
  newThread.focus();
}

function markCurrent() {
  threadList.querySelectorAll('.thread-open').forEach((node) => {
    if (node.dataset.thread === threadId) node.setAttribute('aria-current', 'true');
    else node.removeAttribute('aria-current');
  });
}

function threadItem(item) {
  const row = el('li', 'thread');
  const open = button('', 'thread-open', () => openThread(item.thread_id));
  open.dataset.thread = item.thread_id;
  open.appendChild(el('span', 'thread-title', item.title));
  open.appendChild(el('span', 'thread-date', formatDate(item.updated_at, true)));
  if (item.pending_review) open.appendChild(el('span', 'badge warn', 'Waiting for HR'));
  const remove = button('Delete', 'btn btn-small thread-delete', () => removeThread(item));
  remove.dataset.thread = item.thread_id;
  remove.setAttribute('aria-label', `Delete conversation: ${item.title}`);
  row.append(open, remove);
  return row;
}

async function loadThreads() {
  const mine = ++listRequest;
  try {
    const data = await api('/api/threads');
    if (mine !== listRequest) return; // a newer load replaced this one
    // Rebuilding the list must not drop the keyboard focus that is inside it.
    const active = threadList.contains(document.activeElement) ? document.activeElement : null;
    const control = active?.classList.contains('thread-delete') ? '.thread-delete' : '.thread-open';
    const focused = active?.dataset.thread;
    threadList.replaceChildren(...data.threads.map(threadItem));
    if (data.incomplete) threadsStatus.textContent = 'Some conversations could not be loaded.';
    else threadsStatus.textContent = data.threads.length ? '' : 'No conversations yet.';
    markCurrent();
    markBusy();
    if (focused) threadList.querySelector(`${control}[data-thread="${focused}"]`)?.focus();
  } catch (e) {
    if (mine === listRequest) threadsStatus.textContent = `Conversations could not be loaded. ${e.message}`;
  }
}

function showThreads(open) {
  threadsPanel.classList.toggle('open', open);
  threadsToggle.setAttribute('aria-expanded', String(open));
  threadsToggle.textContent = open ? 'Hide' : 'Show';
}

threadsToggle.addEventListener('click', () => showThreads(threadsToggle.getAttribute('aria-expanded') !== 'true'));
newThread.addEventListener('click', startNew);
document.getElementById('checkReply').addEventListener('click', async () => {
  if (!threadId) return;
  await openThread(threadId);
  loadThreads();
});
form.addEventListener('submit', (event) => {
  event.preventDefault();
  if (busy) return;
  const text = question.value.trim();
  if (text.length >= 2) ask(text);
  else {
    chatError.textContent = 'Type a question of at least 2 characters.';
    question.focus();
  }
});
question.addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    form.requestSubmit();
  }
});
document.querySelectorAll('.example').forEach((node) => {
  node.addEventListener('click', () => {
    question.focus(); // the example buttons disappear with the welcome text
    ask(node.textContent.trim());
  });
});
loadThreads();
