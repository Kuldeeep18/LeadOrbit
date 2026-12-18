import { fetchWithAuth, clearTokens } from './api.js';

const TEAM_URL = '/auth/team-members/';
const ROLES = [['ADMIN', 'Admin'], ['MANAGER', 'Manager'], ['MEMBER', 'Member']];

async function teamRequest(path, options) {
    const response = await fetchWithAuth(path, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
        const message = typeof data.detail === 'string' ? data.detail
            : Object.values(data).find(value => Array.isArray(value))?.[0];
        const error = new Error(message || 'Could not complete the team request.');
        error.status = response.status;
        throw error;
    }
    return data;
}

function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
}

export function initTeamMembers(user, confirmAction) {
    if (user.role !== 'ADMIN' || !user.is_active || !user.is_email_verified) return;

    const section = document.getElementById('team-members-section');
    const controls = document.getElementById('team-controls');
    const status = document.getElementById('team-status');
    const list = document.getElementById('team-members-list');
    const form = document.getElementById('team-invite-form');
    const emailInput = document.getElementById('team-invite-email');
    const roleInput = document.getElementById('team-invite-role');
    let busy = false;

    function showStatus(message, error = false) {
        status.textContent = message;
        status.className = error ? 'small text-danger' : 'small text-muted';
    }

    async function run(operation) {
        if (busy) return;
        busy = true;
        controls.disabled = true;
        showStatus('Working…');
        try {
            await operation();
        } catch (error) {
            if (error.status === 403) {
                // Do not retain information after permission has been revoked.
                list.replaceChildren();
                section.hidden = true;
                section.classList.add('d-none');
                return;
            }
            showStatus(error.message || 'Could not complete the team request.', true);
        } finally {
            busy = false;
            controls.disabled = false;
        }
    }

    async function refreshMembers() {
        const members = await teamRequest(TEAM_URL);
        list.replaceChildren();
        const activeAdmins = members.filter(member =>
            member.role === 'ADMIN' && member.is_active && member.is_email_verified
        ).length;
        for (const member of members) {
            const row = document.createElement('tr');
            const isSelf = member.id === user.id;
            const lastAdmin = member.role === 'ADMIN' && member.is_active &&
                member.is_email_verified && activeAdmins === 1;
            row.append(element('td', member.email + (isSelf ? ' (you)' : ''), 'text-break'));

            const roleCell = document.createElement('td');
            const select = element('select', '', 'form-select form-select-sm');
            select.setAttribute('aria-label', 'Role for ' + member.email);
            for (const [value, label] of ROLES) {
                const option = element('option', label);
                option.value = value;
                select.append(option);
            }
            select.value = member.role;
            select.disabled = lastAdmin || !member.is_active;
            roleCell.append(select);
            row.append(roleCell);

            const memberStatus = !member.is_active ? 'Inactive'
                : member.is_email_verified ? 'Active' : 'Email unverified';
            row.append(element('td', memberStatus));

            const actions = document.createElement('td');
            const save = element('button', 'Save role', 'btn btn-sm btn-outline-primary me-2');
            save.type = 'button';
            save.disabled = true;
            select.addEventListener('change', () => {
                save.disabled = select.value === member.role || select.disabled;
            });
            save.addEventListener('click', () => run(async () => {
                const updated = await teamRequest(TEAM_URL + member.id + '/', {
                    method: 'PATCH', body: JSON.stringify({ role: select.value }),
                });
                if (isSelf && updated.role !== 'ADMIN') {
                    window.location.reload();
                    return;
                }
                await refreshMembers();
                showStatus('Member role updated.');
            }));

            const deactivate = element('button', 'Deactivate', 'btn btn-sm btn-outline-danger');
            deactivate.type = 'button';
            deactivate.disabled = lastAdmin || !member.is_active;
            deactivate.addEventListener('click', () => {
                confirmAction(
                    'Deactivate team member',
                    'Deactivate ' + member.email + '? This will prevent the account from signing in.',
                    'Deactivate',
                    () => run(async () => {
                        await teamRequest(TEAM_URL + member.id + '/deactivate/', { method: 'POST' });
                        if (isSelf) {
                            clearTokens();
                            window.location.href = 'login.html';
                            return;
                        }
                        await refreshMembers();
                        showStatus('Member deactivated.');
                    }),
                );
            });
            actions.append(save, deactivate);
            if (lastAdmin) actions.append(element('div', 'Last active admin', 'small text-muted mt-1'));
            row.append(actions);
            list.append(row);
        }
    }

    form.addEventListener('submit', event => {
        event.preventDefault();
        run(async () => {
            const result = await teamRequest(TEAM_URL + 'invite/', {
                method: 'POST',
                body: JSON.stringify({ email: emailInput.value.trim(), role: roleInput.value }),
            });
            form.reset();
            showStatus(result.detail);
        });
    });
    document.getElementById('team-refresh').addEventListener('click', () => run(async () => {
        await refreshMembers();
        showStatus('Team members are up to date.');
    }));

    section.hidden = false;
    section.classList.remove('d-none');
    run(async () => {
        await refreshMembers();
        showStatus('');
    });
}
