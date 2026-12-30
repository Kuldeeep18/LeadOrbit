import { API_BASE, fetchWithTimeout } from './api.js';

const form = document.getElementById('accept-invite-form');
const status = document.getElementById('invite-status');
const password = document.getElementById('invite-password');
const confirmation = document.getElementById('invite-password-confirm');
const button = document.getElementById('accept-button');

// Keep the signed credential out of query strings, requests for other assets,
// persisted browser storage, and the address bar after reading it.
const token = new URLSearchParams(window.location.hash.slice(1)).get('token');
history.replaceState(null, '', window.location.pathname + window.location.search);

if (!token) {
    status.textContent = 'Invitation link missing. Ask your organization admin for a new invitation.';
} else {
    form.hidden = false;
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (password.value !== confirmation.value) {
            status.textContent = 'Passwords do not match.';
            return;
        }
        button.disabled = true;
        status.textContent = 'Accepting invitation…';
        try {
            const response = await fetchWithTimeout(API_BASE + '/auth/accept-invite/', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ token, password: password.value }),
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                const message = typeof data.detail === 'string' ? data.detail
                    : Array.isArray(data.password) ? data.password.join(' ') : null;
                throw new Error(message || 'Could not accept your invitation. Try again.');
            }
            form.reset();
            form.hidden = true;
            status.textContent = data.detail || 'Invitation accepted. You can now sign in.';
        } catch (error) {
            status.textContent = error.message || 'Could not accept your invitation.';
        } finally {
            button.disabled = false;
        }
    });
}
