// Shared helpers. Server and user text is only ever set with textContent (never parsed as HTML).
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function button(label, className, onClick) {
  const node = el('button', className || 'btn', label);
  node.type = 'button';
  if (onClick) node.addEventListener('click', onClick);
  return node;
}

// An Error carrying the server's safe message and the HTTP status.
async function failure(res) {
  const data = await res.json().catch(() => ({}));
  const reference = data.request_id ? ` (reference ${data.request_id})` : '';
  const error = new Error(`${data.detail || `Request failed (${res.status}).`}${reference}`);
  error.status = res.status;
  error.code = data.code || '';
  return error;
}

// Sent with every changing request: another site cannot add it (the server requires it).
const APP_HEADERS = { 'X-Requested-With': 'hr-assistant' };
const signInPage = () => (location.pathname.startsWith('/admin') ? '/admin/login' : '/login');

async function send(path, options = {}) {
  const res = await fetch(path, { ...options, headers: { ...APP_HEADERS, ...(options.headers || {}) } });
  if (res.status === 401) location.assign(signInPage()); // the session ended
  return res;
}

async function api(path, options = {}) {
  const res = await send(path, options);
  if (!res.ok) throw await failure(res);
  return res.status === 204 ? null : res.json();
}

function formatDate(value, withTime = false) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value || '');
  const options = { day: 'numeric', month: 'short', year: 'numeric' };
  if (withTime) Object.assign(options, { hour: '2-digit', minute: '2-digit' });
  else options.timeZone = 'UTC'; // a plain date must not move a day with the viewer's time zone
  return date.toLocaleString('en-GB', options);
}

document.getElementById('signOut')?.addEventListener('click', async (event) => {
  const next = event.currentTarget.dataset.next;
  const res = await fetch('/api/auth/logout', { method: 'POST', headers: APP_HEADERS }).catch(() => null);
  if (!res) window.alert('Sign out failed: the server could not be reached. You are still signed in.');
  else if (!res.ok) window.alert((await failure(res)).message);
  if (res) location.assign(next);
});

// <dialog> with "data-close" buttons. The browser traps focus, closes on Escape and
// returns focus to where it was.
document.querySelectorAll('dialog [data-close]').forEach((node) => {
  node.addEventListener('click', () => node.closest('dialog').close());
});

// Resolves true only if the user chose the confirm button.
function confirmDialog(text) {
  const dialog = document.getElementById('confirmDialog');
  const yes = document.getElementById('confirmYes');
  if (text) document.getElementById('confirmText').textContent = text;
  return new Promise((resolve) => {
    let confirmed = false;
    const accept = () => { confirmed = true; dialog.close(); };
    yes.addEventListener('click', accept);
    dialog.addEventListener('close', () => {
      yes.removeEventListener('click', accept);
      resolve(confirmed);
    }, { once: true });
    dialog.showModal();
  });
}
