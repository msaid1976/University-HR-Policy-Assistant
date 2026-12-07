// User administration: accounts, roles, attributes, activation and password resets.
const createForm = document.getElementById('createForm');
const createStatus = document.getElementById('createStatus');
const listStatus = document.getElementById('listStatus');
const rows = document.getElementById('userRows');
const passwordDialog = document.getElementById('passwordDialog');
const editDialog = document.getElementById('editDialog');
const editForm = document.getElementById('editForm');
const editError = document.getElementById('editError');
const ROLES = [['employee', 'Employee'], ['hr_reviewer', 'HR reviewer'], ['hr_admin', 'HR administrator']];
const ATTRIBUTES = ['country', 'department', 'grade', 'employment_type'];
let editing = null;

const json = (method, body) => ({ method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

function showPassword(out) {
  document.getElementById('passwordFor').textContent = out.user.email;
  document.getElementById('passwordValue').textContent = out.temporary_password;
  passwordDialog.showModal();
}
// The password does not stay in the page once the dialog is closed.
passwordDialog.addEventListener('close', () => { document.getElementById('passwordValue').textContent = ''; });

async function change(user, changes, done) {
  try {
    await api(`/api/admin/users/${user.user_id}`, json('PATCH', changes));
    await load();
    listStatus.textContent = done;
  } catch (e) {
    await load();
    listStatus.textContent = e.message;
  }
  listStatus.focus();
}

function userRow(user) {
  const row = el('tr');
  const name = el('th');
  name.scope = 'row';
  name.append(el('span', 'thread-title', user.display_name), el('span', 'muted', user.email));

  const role = el('select');
  role.setAttribute('aria-label', `Role of ${user.email}`);
  ROLES.forEach(([value, label]) => {
    const option = el('option', '', label);
    option.value = value;
    option.selected = value === user.role;
    role.appendChild(option);
  });
  role.addEventListener('change', async () => {
    const label = role.options[role.selectedIndex].textContent;
    document.getElementById('confirmText').textContent = `Make ${user.email} “${label}”? Their current sessions end.`;
    if (await confirmDialog()) await change(user, { role: role.value }, `${user.email} is now ${label}.`);
    else role.value = user.role;
  });
  const roleCell = el('td');
  roleCell.appendChild(role);

  const status = el('td');
  status.appendChild(el('span', user.active ? 'badge ok' : 'badge warn', user.active ? 'active' : 'deactivated'));
  if (user.must_change_password) status.appendChild(el('span', 'muted', ' temporary password'));

  const actions = el('div', 'actions');
  const edit = button('Edit', 'btn btn-small', () => {
    editing = user;
    editError.textContent = '';
    document.getElementById('editName').value = user.display_name;
    document.getElementById('editCountry').value = user.country;
    document.getElementById('editDepartment').value = user.department;
    document.getElementById('editGrade').value = user.grade;
    document.getElementById('editType').value = user.employment_type;
    editDialog.showModal();
  });
  edit.setAttribute('aria-label', `Edit ${user.email}`);
  const reset = button('Reset password', 'btn btn-small', async () => {
    document.getElementById('confirmText').textContent = `Reset the password of ${user.email}? Their current sessions end.`;
    if (!(await confirmDialog())) return;
    try {
      showPassword(await api(`/api/admin/users/${user.user_id}/reset-password`, { method: 'POST' }));
      await load();
    } catch (e) { listStatus.textContent = e.message; }
  });
  reset.setAttribute('aria-label', `Reset password of ${user.email}`);
  const toggle = button(user.active ? 'Deactivate' : 'Activate', 'btn btn-small', async () => {
    document.getElementById('confirmText').textContent = `${user.active ? 'Deactivate' : 'Activate'} ${user.email}?`;
    if (await confirmDialog()) await change(user, { active: !user.active }, `${user.email} updated.`);
  });
  toggle.setAttribute('aria-label', `${user.active ? 'Deactivate' : 'Activate'} ${user.email}`);
  actions.append(edit, reset, toggle);
  const actionCell = el('td');
  actionCell.appendChild(actions);

  const attributes = ATTRIBUTES.map((key) => `${key.replace('_', ' ')}: ${user[key]}`).join(', ');
  row.append(name, roleCell, el('td', '', attributes), status, actionCell);
  return row;
}

async function load() {
  try {
    const users = await api('/api/admin/users');
    rows.replaceChildren(...users.map(userRow));
    listStatus.textContent = users.length === 1 ? '1 account.' : `${users.length} accounts.`;
  } catch (e) { listStatus.textContent = `Users could not be loaded. ${e.message}`; }
}

createForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const body = Object.fromEntries(new FormData(createForm));
  createStatus.textContent = 'Creating the account…';
  try {
    const out = await api('/api/admin/users', json('POST', body));
    createStatus.textContent = `Account created for ${out.user.email}.`;
    createForm.reset();
    showPassword(out);
    await load();
  } catch (e) { createStatus.textContent = e.message; }
});

editForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (!editing) return;
  const target = editing;
  try {
    await api(`/api/admin/users/${target.user_id}`, json('PATCH', Object.fromEntries(new FormData(editForm))));
    editDialog.close();
    await load();
    listStatus.textContent = `${target.email} updated.`;
  } catch (e) { editError.textContent = e.message; }
});

load();
