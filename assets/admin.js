(() => {
  const $ = (selector) => document.querySelector(selector);
  const state = { requests: [], keys: [], usage: [], selected: null, loading: false };
  const list = $('#request-list'), detail = $('#detail-content'), filter = $('#request-filter'), search = $('#request-search');
  const status = $('#global-status');
  const node = (tag, cls, text) => { const element = document.createElement(tag); if (cls) element.className = cls; if (text !== undefined) element.textContent = text; return element; };
  const dateText = (value, full = false) => { const date = new Date(value || ''); return Number.isNaN(date.valueOf()) ? 'Date unavailable' : new Intl.DateTimeFormat(undefined, full ? { dateStyle: 'medium', timeStyle: 'short' } : { dateStyle: 'medium' }).format(date); };
  const setText = (selector, value) => { const target = $(selector); if (target) target.textContent = String(value); };
  function setStatus(message, error = false) { status.textContent = message || ''; status.dataset.state = error ? 'error' : ''; }
  async function fetchJson(url, options = {}) {
    const method = (options.method || 'GET').toUpperCase();
    const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store', ...options, method, headers: { Accept: 'application/json', ...(method !== 'GET' && method !== 'HEAD' ? { 'Content-Type': 'application/json' } : {}), ...(options.headers || {}) } });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.detail || `Request failed (${response.status}).`);
    return payload;
  }
  function renderList() {
    const query = search.value.trim().toLowerCase();
    const rows = state.requests.filter((request) => !query || [request.project, request.email, request.purpose].some((value) => (value || '').toLowerCase().includes(query)));
    setText('#request-count', rows.length);
    list.replaceChildren();
    if (!rows.length) {
      const empty = node('div', 'list-empty', filter.value === 'pending' ? 'No pending requests.' : filter.value === 'archived' ? 'No archived requests.' : 'No requests match this view.');
      list.append(empty);
      if (state.selected && !rows.some((row) => row.id === state.selected)) { state.selected = null; renderDetail(); }
      return;
    }
    if (!rows.some((row) => row.id === state.selected)) state.selected = rows[0].id;
    for (const request of rows) {
      const button = node('button', `request-item${request.id === state.selected ? ' selected' : ''}`);
      button.type = 'button'; button.setAttribute('role', 'listitem'); button.setAttribute('aria-current', request.id === state.selected ? 'true' : 'false');
      const top = node('span', 'request-item-top'); top.append(node('strong', 'request-project', request.project || 'Untitled project'));
      const badge = node('span', `status-badge status-${request.archived_at ? 'archived' : request.status}`, request.archived_at ? 'Archived' : request.status); top.append(badge);
      button.append(top, node('span', 'request-item-email', request.email || ''), node('span', 'request-item-date', dateText(request.created_at)));
      button.addEventListener('click', () => { state.selected = request.id; renderList(); renderDetail(); });
      list.append(button);
    }
    renderDetail();
  }
  function renderDetail() {
    detail.replaceChildren();
    const request = state.requests.find((row) => row.id === state.selected);
    if (!request) {
      const empty = node('div', 'detail-empty'); empty.append(node('span', 'empty-icon', '↗'), node('h2', '', 'Select a request'), node('p', '', 'Request details and review actions will appear here.')); detail.append(empty); return;
    }
    const key = state.keys.find((item) => item.request_id === request.id);
    const heading = node('div', 'detail-heading'), copy = node('div');
    copy.append(node('p', 'eyebrow', request.archived_at ? 'ARCHIVED REQUEST' : 'REQUEST DETAILS'), node('h2', '', request.project || 'Untitled project'), node('p', 'detail-subtitle', `Submitted ${dateText(request.created_at, true)}`));
    const badge = node('span', `status-badge status-${request.archived_at ? 'archived' : request.status}`, request.archived_at ? 'Archived' : request.status); heading.append(copy, badge); detail.append(heading);
    const contact = node('div', 'contact-card');
    const emailLabel = node('span', 'field-label', 'CONTACT EMAIL');
    const email = node('a', 'contact-email', request.email || 'No email'); email.href = `mailto:${request.email || ''}`;
    contact.append(emailLabel, email);
    if (request.url) { try { const url = new URL(request.url); if (['https:', 'http:'].includes(url.protocol) && !url.username && !url.password) { const link = node('a', 'project-url', 'Open project ↗'); link.href = url.href; link.target = '_blank'; link.rel = 'noopener noreferrer'; contact.append(link); } } catch { /* ignore malformed project URLs */ } }
    detail.append(contact);
    const purpose = node('section', 'detail-section'); purpose.append(node('h3', '', 'Use case'), node('p', 'purpose-copy', request.purpose || 'No description provided.')); detail.append(purpose);
    const facts = node('div', 'fact-grid');
    const attribution = node('div', 'fact'); attribution.append(node('span', 'field-label', 'ATTRIBUTION'), node('strong', '', request.credit ? 'Accepted' : 'Not accepted'));
    const response = node('div', 'fact'); response.append(node('span', 'field-label', 'LAST RESPONSE'), node('strong', '', request.response ? 'Sent' : 'None'));
    facts.append(attribution, response); detail.append(facts);
    if (request.response) { const note = node('p', 'response-note'); note.textContent = request.response; detail.append(note); }
    if (request.status === 'approved' && key) {
      const access = node('section', 'credential-card'); access.append(node('span', 'field-label', 'API CREDENTIAL'), node('strong', '', `${key.key_prefix}…`), node('span', 'credential-state', key.active ? 'Active · 10 requests per minute' : 'Revoked'));
      if (key.active && !request.archived_at) { const revoke = node('button', 'button button-danger', 'Revoke key'); revoke.type = 'button'; revoke.addEventListener('click', () => revokeKey(request.id)); access.append(revoke); }
      detail.append(access);
    }
    if (request.status === 'pending' && !request.archived_at) renderDecision(request, detail);
    const management = node('div', 'management-actions');
    if (request.archived_at) {
      const restore = node('button', 'button button-light', 'Restore request'); restore.type = 'button'; restore.addEventListener('click', () => mutateRequest(request.id, 'restore')); management.append(restore);
      if (!key?.active) { const remove = node('button', 'button button-danger', 'Delete permanently'); remove.type = 'button'; remove.addEventListener('click', () => mutateRequest(request.id, 'delete')); management.append(remove); }
      else management.append(node('span', 'helper-text', 'Revoke the active key before deleting this request.'));
    } else {
      const archive = node('button', 'button button-light', 'Archive request'); archive.type = 'button'; archive.addEventListener('click', () => mutateRequest(request.id, 'archive')); management.append(archive);
    }
    detail.append(management);
  }
  function renderDecision(request, target) {
    const box = node('section', 'decision-section'); box.append(node('h3', '', 'Review decision'));
    const retry = request.decision;
    const note = node('p', 'helper-text', retry ? `An email action is pending. Retry “${retry}” to finish the same decision.` : 'Approving sends a one-time API key to the requester.'); box.append(note);
    const textarea = node('textarea', 'response-input'); textarea.maxLength = 3000; textarea.minLength = 10; textarea.placeholder = 'Optional decline message, or write a custom response (minimum 10 characters)'; textarea.value = request.response || ''; textarea.setAttribute('aria-label', 'Decline or custom response'); box.append(textarea);
    const buttons = node('div', 'decision-actions');
    const actions = [['approve', retry === 'approve' ? 'Retry approval' : 'Approve & issue key', 'button-primary'], ['decline', retry === 'decline' ? 'Retry decline' : 'Decline request', 'button-light'], ['custom-response', retry === 'custom' ? 'Retry custom reply' : 'Send custom reply', 'button-light']];
    for (const [action, label, style] of actions) {
      if (retry && retry !== action) continue;
      const button = node('button', `button ${style}`, label); button.type = 'button';
      button.addEventListener('click', async () => {
        const message = textarea.value.trim();
        if (action === 'custom-response' && message.length < 10) { textarea.focus(); textarea.setCustomValidity('Write at least 10 characters.'); textarea.reportValidity(); return; }
        if (action === 'decline' && message.length > 0 && message.length < 10) { textarea.focus(); textarea.setCustomValidity('Write at least 10 characters or leave this blank.'); textarea.reportValidity(); return; }
        textarea.setCustomValidity(''); await decide(request.id, action, message);
      });
      buttons.append(button);
    }
    textarea.addEventListener('input', () => textarea.setCustomValidity(''));
    box.append(buttons); target.append(box);
  }
  async function decide(id, action, message) {
    setStatus('Sending response…');
    try { const payload = action === 'approve' ? {} : { response: message || null }; await fetchJson(`/admin/api/requests/${encodeURIComponent(id)}/${action}`, { method: 'POST', body: JSON.stringify(payload) }); await refreshAll(); setStatus('Email accepted by Resend. Check its delivery status in Resend if it does not arrive.'); }
    catch (error) { setStatus(error.message || 'Could not complete this action.', true); }
  }
  async function mutateRequest(id, action) {
    if (action === 'delete' && !window.confirm('Permanently delete this archived request and its inactive credential data? This cannot be undone.')) return;
    try {
      const method = action === 'delete' ? 'DELETE' : 'POST';
      await fetchJson(`/admin/api/requests/${encodeURIComponent(id)}${action === 'delete' ? '' : `/${action}`}`, { method, ...(method === 'POST' ? { body: '{}' } : {}) });
      await refreshAll(); setStatus(action === 'delete' ? 'Request permanently deleted.' : action === 'restore' ? 'Request restored.' : 'Request archived.');
    } catch (error) { setStatus(error.message || 'Could not update request.', true); }
  }
  async function revokeKey(id) {
    if (!window.confirm('Revoke this API key? Any integration using it will stop working immediately.')) return;
    try { await fetchJson(`/admin/api/requests/${encodeURIComponent(id)}/revoke-key`, { method: 'POST', body: '{}' }); await refreshAll(); setStatus('API key revoked.'); }
    catch (error) { setStatus(error.message || 'Could not revoke this key.', true); }
  }
  async function loadRequests() {
    $('#list-status').textContent = 'Loading requests…';
    try {
      const data = await fetchJson(`/admin/api/requests?status=${encodeURIComponent(filter.value)}&limit=100`);
      state.requests = Array.isArray(data.requests) ? data.requests : []; $('#list-status').textContent = ''; renderList();
      if (filter.value === 'pending') setText('#summary-pending', state.requests.length);
    } catch (error) { $('#list-status').textContent = error.message || 'Could not load requests.'; }
  }
  async function loadKeys() {
    try { const data = await fetchJson('/admin/api/keys'); state.keys = Array.isArray(data.keys) ? data.keys : []; setText('#summary-keys', state.keys.filter((key) => key.active).length); if (state.selected) renderDetail(); }
    catch { setText('#summary-keys', '—'); }
  }
  async function loadUsage() {
    $('#usage-status').textContent = 'Loading activity…';
    try {
      const data = await fetchJson('/admin/api/usage'); state.usage = Array.isArray(data.usage) ? data.usage : [];
      const total = state.usage.reduce((sum, row) => sum + Number(row.requests || 0), 0); setText('#summary-usage', total);
      const body = $('#usage-list'); body.replaceChildren();
      if (!state.usage.length) { $('#usage-status').textContent = 'No API calls recorded yet. Issued keys appear in the request details; usage begins after the first integration request.'; return; }
      $('#usage-status').textContent = '';
      for (const row of state.usage) { const tr = document.createElement('tr'); for (const value of [row.project || 'Integration', `${row.key_prefix || 'Key'}…`, row.endpoint || '', row.requests || 0, row.today || 0]) tr.append(node('td', '', String(value))); body.append(tr); }
    } catch (error) { $('#usage-status').textContent = error.message || 'Could not load API activity.'; }
  }
  async function refreshAll() {
    if (state.loading) return; state.loading = true; $('#refresh-all').disabled = true;
    await Promise.all([loadRequests(), loadKeys(), loadUsage()]);
    state.loading = false; $('#refresh-all').disabled = false;
  }
  $('#refresh-all').addEventListener('click', refreshAll);
  $('#refresh-usage').addEventListener('click', loadUsage);
  filter.addEventListener('change', loadRequests);
  search.addEventListener('input', renderList);
  refreshAll();
})();
