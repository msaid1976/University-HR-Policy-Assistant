// Both sign-in pages. The session is an HttpOnly cookie: this script never sees it.
const form = document.getElementById('loginForm');
const error = document.getElementById('loginError');
const submit = document.getElementById('signIn');
const portal = form.dataset.portal;
let busy = false;

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (busy) return;
  busy = true;
  submit.setAttribute('aria-disabled', 'true');
  error.textContent = '';
  try {
    const res = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'hr-assistant' },
      body: JSON.stringify({
        email: document.getElementById('email').value.trim(),
        password: document.getElementById('password').value,
        portal,
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `Sign in failed (${res.status}).`);
    const base = portal === 'admin' ? '/admin' : '';
    if (data.must_change_password) location.assign(`${base}/account`);
    else location.assign(portal === 'admin' ? '/admin/reviews' : '/');
  } catch (e) {
    error.textContent = e.message;
    document.getElementById('password').value = '';
    document.getElementById('password').focus();
    busy = false;
    submit.removeAttribute('aria-disabled');
  }
});
