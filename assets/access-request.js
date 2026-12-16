(() => {
  const form = document.getElementById('api-access-form');
  const status = document.getElementById('api-request-status');
  if (!form || !status) return;

  const button = form.querySelector('button[type="submit"]');
  const fields = [...form.querySelectorAll('input, textarea, button')];

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!form.reportValidity()) return;
    const values = new FormData(form);
    const payload = {
      project: String(values.get('project') || '').trim(),
      email: String(values.get('email') || '').trim(),
      url: String(values.get('url') || '').trim() || null,
      purpose: String(values.get('purpose') || '').trim(),
      credit: values.get('credit') === 'on',
    };

    status.textContent = 'Sending your request…';
    status.className = 'status';
    fields.forEach((field) => { field.disabled = true; });
    try {
      const response = await fetch('/api/access-requests', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        credentials: 'same-origin',
      });
      if (response.status === 201) {
        form.reset();
        status.textContent = 'Request received. If it is approved, we’ll contact you at the email you provided.';
        status.classList.add('api-request-status-success');
      } else if (response.status === 429) {
        status.textContent = 'This network has reached today’s request limit. Please try again tomorrow.';
        status.classList.add('api-request-status-error');
      } else if (response.status === 503) {
        status.textContent = 'API access requests are temporarily unavailable. Please try again later.';
        status.classList.add('api-request-status-error');
      } else if (response.status === 422) {
        status.textContent = 'Please check the form fields and try again.';
        status.classList.add('api-request-status-error');
      } else {
        status.textContent = 'We could not send your request. Please try again later.';
        status.classList.add('api-request-status-error');
      }
    } catch {
      status.textContent = 'Connection problem. Please check your connection and try again.';
      status.classList.add('api-request-status-error');
    } finally {
      fields.forEach((field) => { field.disabled = false; });
      button.textContent = 'Send request';
    }
  });
})();
