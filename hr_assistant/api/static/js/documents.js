// Policy documents: list stored versions and upload new ones.
const uploadForm = document.getElementById('uploadForm');
const uploadButton = document.getElementById('uploadBtn');
const uploadStatus = document.getElementById('uploadStatus');
const listStatus = document.getElementById('listStatus');
const rows = document.getElementById('documentRows');
const LANGUAGES = { en: 'English', ms: 'Bahasa Melayu' };
const BADGES = { published: 'badge ok', pending: 'badge warn' };
const replaces = document.getElementById('replaces');
const ATTRIBUTES = ['country', 'department', 'grade', 'employment_type'];
let uploading = false;

function audienceText(audience) {
  const limits = ATTRIBUTES.filter((key) => (audience[key] || ['*']).join() !== '*')
    .map((key) => `${key.replace('_', ' ')}: ${audience[key].join(', ')}`);
  return limits.length ? limits.join('; ') : 'Everyone';
}

async function withdraw(d) {
  document.getElementById('confirmText').textContent =
    `Withdraw “${d.title}” version ${d.version}? Chat stops using it at once. An older version does not come back by itself.`;
  if (!(await confirmDialog())) return;
  try {
    await api(`/api/admin/documents/${encodeURIComponent(d.doc_id)}/versions/${d.version}/withdraw`, { method: 'POST' });
    await load();
    listStatus.textContent = `Version ${d.version} of “${d.title}” withdrawn.`;
  } catch (e) { listStatus.textContent = `Not withdrawn. ${e.message}`; }
}

// One entry per document, for "this file replaces …".
function offerReplacements(documents) {
  const chosen = replaces.value;
  const seen = new Map();
  documents.filter((d) => d.status !== 'archived').forEach((d) => { if (!seen.has(d.doc_id)) seen.set(d.doc_id, d.title); });
  const options = [...seen].map(([id, title]) => {
    const option = el('option', '', title);
    option.value = id;
    return option;
  });
  replaces.replaceChildren(replaces.options[0], ...options);
  replaces.value = seen.has(chosen) ? chosen : '';
}

function documentRow(d) {
  const row = el('tr');
  const title = el('th', '', d.title);
  title.scope = 'row';
  const status = el('td');
  status.appendChild(el('span', BADGES[d.status] || 'badge', d.status));
  if (d.held_reason) status.appendChild(el('span', 'held', ` Held: ${d.held_reason}`));
  row.append(
    title,
    el('td', '', String(d.version)),
    status,
    el('td', '', d.effective_from ? formatDate(d.effective_from) : '–'),
    el('td', '', d.effective_to ? formatDate(d.effective_to) : '–'),
    el('td', '', audienceText(d.audience || {})),
    el('td', '', LANGUAGES[d.language] || d.language || '–'),
  );
  const actions = el('td');
  if (d.status !== 'archived') {
    const node = button('Withdraw', 'btn btn-small', () => withdraw(d));
    node.setAttribute('aria-label', `Withdraw ${d.title} version ${d.version}`);
    actions.appendChild(node);
  }
  row.appendChild(actions);
  return row;
}

async function load() {
  listStatus.textContent = 'Loading documents…';
  try {
    const documents = await api('/api/admin/documents');
    rows.replaceChildren(...documents.map(documentRow));
    offerReplacements(documents);
    listStatus.textContent = documents.length === 1 ? '1 version.' : `${documents.length || 'No'} versions.`;
  } catch (e) { listStatus.textContent = `Documents could not be loaded. ${e.message}`; }
}

uploadForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (uploading) return;
  const body = new FormData(uploadForm);
  // Empty fields are not sent: the server applies its defaults.
  [...body.keys()].forEach((key) => { if (key !== 'file' && !String(body.get(key)).trim()) body.delete(key); });
  uploading = true;
  uploadButton.setAttribute('aria-disabled', 'true');
  uploadStatus.textContent = 'Uploading and checking the document…';
  try {
    let out;
    try {
      out = await api('/api/admin/documents', { method: 'POST', body });
    } catch (e) {
      if (e.code !== 'possible_duplicate') throw e;
      document.getElementById('confirmText').textContent = `${e.message} Upload it as a separate document?`;
      if (!(await confirmDialog())) {
        uploadStatus.textContent = 'Not uploaded. Choose the document under “Replaces”.';
        replaces.focus();
        return;
      }
      body.set('confirm_new', 'true');
      out = await api('/api/admin/documents', { method: 'POST', body });
    }
    const held = out.held_reason ? ` Held by the ingestion scan: ${out.held_reason}.` : '';
    uploadStatus.textContent = out.review_id
      ? `Stored version ${out.version} (${out.chunks} chunks). It is published once it is approved in the review queue.${held}`
      : `Version ${out.version} is already ${out.status}.`;
    uploadForm.reset();
    await load();
  } catch (e) {
    uploadStatus.textContent = `The upload failed. ${e.message}`;
  } finally {
    uploading = false;
    uploadButton.removeAttribute('aria-disabled');
  }
});

document.getElementById('refresh').addEventListener('click', load);
load();
