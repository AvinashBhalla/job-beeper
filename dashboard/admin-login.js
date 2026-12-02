(function () {
  'use strict';

  const form = document.getElementById('adminLoginForm');
  const emailInput = document.getElementById('adminEmail');
  const passwordInput = document.getElementById('adminPassword');
  const button = document.getElementById('adminLoginButton');
  const status = document.getElementById('adminLoginStatus');

  function readCsrfCookie() {
    const item = document.cookie.split(';').map(value => value.trim())
      .find(value => value.startsWith('job_beeper_csrf='));
    if (!item) return '';
    const value = item.slice('job_beeper_csrf='.length);
    try { return decodeURIComponent(value); } catch (_error) { return value; }
  }

  form?.addEventListener('submit', async event => {
    event.preventDefault();
    if (button) button.disabled = true;
    if (status) status.textContent = '';
    try {
      const csrfToken = readCsrfCookie();
      const response = await fetch('/api/admin/auth/login', {
        method: 'POST',
        credentials: 'same-origin',
        headers: Object.assign(
          { 'Content-Type': 'application/json' },
          csrfToken ? { 'X-CSRF-Token': csrfToken } : {},
        ),
        body: JSON.stringify({
          email: emailInput.value.trim(),
          password: passwordInput.value,
        }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        const detail = typeof payload.detail === 'string' ? payload.detail : '';
        throw new Error(detail || (response.status === 429
          ? 'Too many sign-in attempts. Try again later.'
          : 'Invalid email or password.'));
      }
      passwordInput.value = '';
      window.location.replace('/admin');
    } catch (error) {
      if (status) status.textContent = error.message || 'Administrator sign-in is unavailable. Try again.';
      passwordInput.value = '';
      passwordInput.focus();
    } finally {
      if (button) button.disabled = false;
    }
  });
})();
