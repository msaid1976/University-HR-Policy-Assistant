// My account: change the password; download or delete my data.
const passwordForm = document.getElementById('passwordForm');
const passwordStatus = document.getElementById('passwordStatus');
const eraseButton = document.getElementById('eraseData');
const dataStatus = document.getElementById('dataStatus');
let saving = false;

passwordForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (saving) return;
  const next = document.getElementById('new').value;
  if (next !== document.getElementById('repeat').value) {
    passwordStatus.textContent = 'The two new passwords are different.';
    return;
  }
  saving = true;
  passwordStatus.textContent = 'Saving…';
  try {
    await api('/api/auth/password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ current_password: document.getElementById('current').value, new_password: next }),
    });
    passwordForm.reset();
    passwordStatus.textContent = 'Password changed. Other sessions have been signed out.';
    if (passwordForm.dataset.forced) location.assign(passwordForm.dataset.next);
  } catch (e) { passwordStatus.textContent = e.message; }
  saving = false;
});

eraseButton?.addEventListener('click', async () => {
  if (!(await confirmDialog())) return;
  eraseButton.setAttribute('aria-disabled', 'true');
  dataStatus.textContent = 'Deleting your data…';
  try {
    const report = await api('/api/privacy/me', { method: 'DELETE' });
    dataStatus.textContent = `Deleted: ${report.conversations} conversations, ${report.feedback} feedback entries, ${report.reviews} HR reviews.`;
  } catch (e) { dataStatus.textContent = `Your data was not fully deleted. ${e.message}`; }
  eraseButton.removeAttribute('aria-disabled');
});
