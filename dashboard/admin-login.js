(function () {
  'use strict';

  const form = document.getElementById('adminLoginForm');
  const emailInput = document.getElementById('adminEmail');
  const passwordInput = document.getElementById('adminPassword');
  const button = document.getElementById('adminLoginButton');
  const status = document.getElementById('adminLoginStatus');
  const twoFactorForm = document.getElementById('adminTwoFactorForm');
  const twoFactorStatus = document.getElementById('adminTwoFactorStatus');
  const twoFactorButton = document.getElementById('adminTwoFactorButton');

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
      if (payload.two_factor_required) {
        form.hidden = true;
        twoFactorForm.hidden = false;
        document.getElementById('adminTwoFactorCode')?.focus();
        return;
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

  twoFactorForm?.addEventListener('submit', async event => {
    event.preventDefault();
    if (twoFactorButton) twoFactorButton.disabled = true;
    if (twoFactorStatus) twoFactorStatus.textContent = 'Verifying…';
    try {
      const code = document.getElementById('adminTwoFactorCode').value.trim();
      const endpoint = document.getElementById('adminTwoFactorMethod').value === 'backup'
        ? 'verify-backup-code' : 'verify-totp';
      const verify = await fetch(`/api/auth/better/two-factor/${endpoint}`, {
        method: 'POST', credentials: 'same-origin',
        headers: Object.assign(
          { 'Content-Type': 'application/json' },
          readCsrfCookie() ? { 'X-CSRF-Token': readCsrfCookie() } : {},
        ),
        body: JSON.stringify({ code, trustDevice: false }),
      });
      const result = await verify.json().catch(() => ({}));
      if (!verify.ok) throw new Error(result.message || result.detail || 'That code could not be verified.');
      const current = await fetch('/api/auth/me', { credentials: 'same-origin', cache: 'no-store' });
      const session = await current.json().catch(() => ({}));
      if (!current.ok || session.user?.role !== 'admin') {
        const csrf = readCsrfCookie();
        await fetch('/api/auth/logout', {
          method: 'POST', credentials: 'same-origin',
          headers: Object.assign({ 'Content-Type': 'application/json' }, csrf ? { 'X-CSRF-Token': csrf } : {}),
          body: '{}',
        }).catch(() => {});
        throw new Error('Invalid administrator credentials.');
      }
      window.location.replace('/admin');
    } catch (error) {
      if (twoFactorStatus) twoFactorStatus.textContent = error.message || 'Verification failed. Try again.';
      document.getElementById('adminTwoFactorCode')?.select();
    } finally {
      if (twoFactorButton) twoFactorButton.disabled = false;
    }
  });

  document.getElementById('adminBackToPassword')?.addEventListener('click', () => {
    twoFactorForm.hidden = true;
    form.hidden = false;
    document.getElementById('adminTwoFactorCode').value = '';
    if (twoFactorStatus) twoFactorStatus.textContent = '';
  });
})();
