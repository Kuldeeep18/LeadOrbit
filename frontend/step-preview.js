import { fetchWithAuth } from './api.js';

const byId = id => document.getElementById(id);
let context = null;
let preview = null;
let busy = false;
let initialized = false;

function setStatus(message, error = false) {
    const status = byId('step-preview-status');
    status.textContent = message;
    status.className = error ? 'small text-danger' : 'small text-muted';
}

function invalidatePreview() {
    preview = null;
    byId('step-preview-send').disabled = true;
    byId('step-preview-result').hidden = true;
    byId('step-preview-frame').srcdoc = '';
}

function readSampleLead() {
    const raw = byId('preview-custom-variables').value.trim();
    const custom = raw ? JSON.parse(raw) : {};
    if (!custom || typeof custom !== 'object' || Array.isArray(custom)) {
        throw new Error('Custom merge tags must be a JSON object.');
    }
    return {
        first_name: byId('preview-first-name').value,
        last_name: byId('preview-last-name').value,
        company: byId('preview-company').value,
        email: byId('preview-email').value,
        custom_variables: custom,
    };
}

function setBusy(value) {
    busy = value;
    byId('step-preview-inputs').disabled = value;
    byId('step-preview-close').disabled = value;
    byId('step-preview-send').disabled = value || !preview?.can_send || context?.senderChanged;
}

function showPreview(data) {
    byId('step-preview-recipient').textContent = data.recipient;
    byId('step-preview-sender').textContent = data.sender || 'No eligible sender selected';
    byId('step-preview-subject').textContent = data.subject;
    byId('step-preview-text').textContent = data.text;
    // Never put template HTML in the application DOM. The server removes
    // active elements/remote attributes and this sandbox denies scripts,
    // navigation, forms, and all external resources as defense in depth.
    const csp = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'";
    byId('step-preview-frame').srcdoc =
        '<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="' +
        csp + '"></head><body>' + data.preview_html + '</body></html>';
    byId('step-preview-result').hidden = false;
}

async function requestAction(action, payload) {
    const response = await fetchWithAuth('/campaigns/' + encodeURIComponent(context.campaignId) + '/' + action + '/', {
        method: 'POST',
        body: JSON.stringify(payload),
        timeoutMs: 30000,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
        const error = new Error(typeof data.detail === 'string' ? data.detail :
            'Unable to ' + (action === 'test-send' ? 'send the test email' : 'render the preview') + '. Check the sample fields and try again.');
        error.status = response.status;
        throw error;
    }
    return data;
}

async function renderPreview() {
    if (busy || !context?.stepId) return;
    invalidatePreview();
    setBusy(true);
    setStatus('Rendering sample email…');
    try {
        const payload = { step_id: context.stepId, sample_lead: readSampleLead() };
        const data = await requestAction('preview-step', payload);
        preview = { ...data, payload };
        showPreview(data);
        setStatus(context.senderChanged ? 'Save the current sender selection before sending a test.' :
            data.send_unavailable_reason || 'Preview ready. Only your verified mailbox will receive a test.');
    } catch (error) {
        setStatus(error.message || 'Unable to render preview.', true);
    } finally {
        setBusy(false);
    }
}

async function sendTest() {
    if (busy || !preview?.can_send || context?.senderChanged) return;
    const payload = { ...preview.payload, preview_digest: preview.preview_digest };
    setBusy(true);
    setStatus('Sending test email…');
    try {
        const data = await requestAction('test-send', payload);
        setStatus(data.detail);
    } catch (error) {
        setStatus(error.message || 'Unable to confirm test email delivery.', true);
        if (error.status === 409 || error.status === 403 || error.status === 404) invalidatePreview();
    } finally {
        setBusy(false);
    }
}

function initialize() {
    if (initialized) return;
    initialized = true;
    const dialog = byId('step-preview-dialog');
    byId('step-preview-close').addEventListener('click', () => dialog.close());
    dialog.addEventListener('cancel', event => {
        if (busy) event.preventDefault();
    });
    byId('step-preview-form').addEventListener('submit', event => {
        event.preventDefault();
        renderPreview();
    });
    byId('step-preview-form').addEventListener('input', () => {
        invalidatePreview();
        setStatus('Sample changed. Render the preview again before sending.');
    });
    byId('step-preview-send').addEventListener('click', sendTest);
    dialog.addEventListener('close', invalidatePreview);
}

export function openStepPreview(selection) {
    initialize();
    context = selection;
    invalidatePreview();
    byId('step-preview-form').reset();
    byId('step-preview-dialog').showModal();
    if (!selection.campaignId || !selection.stepId) {
        byId('step-preview-form').hidden = true;
        setStatus('Save the sequence first (Ctrl+S / Cmd+S or Next). Preview uses only the saved email step.');
        return;
    }
    byId('step-preview-form').hidden = false;
    renderPreview();
}
