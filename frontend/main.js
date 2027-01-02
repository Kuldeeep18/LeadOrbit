
import { fetchWithAuth, clearTokens, refreshAccessToken } from './api.js';

const THEME_STORAGE_KEY = 'theme';
const LEADORBIT_VERSION = 'v1.0.0-beta';
const LEADORBIT_REPO_URL = 'https://github.com/Kuldeeep18/LeadOrbit';

/** Escape untrusted values for HTML text and quoted attribute contexts.
 * Not a URL, CSS or JavaScript sanitizer; validate those contexts separately.
 */
export function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, char => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[char]));
}

/** Restore focus to a visible control, or a fallback if a render removed it. */
export function restoreFocus(trigger, fallback) {
    const target = [trigger, fallback?.()].find(element =>
        element?.isConnected && !element.disabled && element.getClientRects().length);
    target?.focus();
}

/** Bootstrap already traps focus and handles Escape. Programmatic opens must
 * also choose initial focus after the transition and restore the opener.
 */
export function showAccessibleModal(modal, { trigger = document.activeElement, initialFocus, fallback } = {}) {
    const instance = bootstrap.Modal.getOrCreateInstance(modal);
    if (modal.classList.contains('show')) return instance;
    modal.addEventListener('shown.bs.modal', () => {
        if (initialFocus) modal.querySelector(initialFocus)?.focus();
    }, { once: true });
    modal.addEventListener('hidden.bs.modal', () => restoreFocus(trigger, fallback), { once: true });
    instance.show(trigger);
    return instance;
}


// ==========================================
// THEME MANAGEMENT
// ==========================================

export function decodeJwt(token) {
    try {
        if (typeof token !== 'string') return null;
        const parts = token.split('.');
        if (parts.length !== 3 || !parts[1]) return null;

        const base64 = parts[1].replace(/-/g, '+').replace(/_/g, '/');
        const remainder = base64.length % 4;
        if (remainder === 1) return null;

        const padded = remainder === 0 ? base64 : base64.padEnd(base64.length + (4 - remainder), '=');
        const binary = atob(padded);
        const bytes = Uint8Array.from(binary, (char) => char.charCodeAt(0));
        const json = new TextDecoder().decode(bytes);
        return JSON.parse(json);
    } catch {
        return null;
    }
}

export function getTokenExpiryTime() {
    const token = localStorage.getItem('access_token');
    if (!token) return null;

    const decoded = decodeJwt(token);
    if (!decoded?.exp) return null;

    return decoded.exp * 1000;
}


let sessionWarningTimer = null;
let sessionLogoutTimer = null;


function clearSessionTimers() {
    if (sessionWarningTimer) {
        clearTimeout(sessionWarningTimer);
        sessionWarningTimer = null;
    }

    if (sessionLogoutTimer) {
        clearTimeout(sessionLogoutTimer);
        sessionLogoutTimer = null;
    }
}

function showSessionTimeoutModal() {
    const modalEl = document.getElementById('sessionTimeoutModal');

    if (!modalEl || !window.bootstrap) {
        console.warn('Session timeout modal not found');
        return;
    }

    const modal = bootstrap.Modal.getOrCreateInstance(modalEl);

    const stayLoggedInBtn = document.getElementById('sessionStayLoggedInBtn');

    if (stayLoggedInBtn && !stayLoggedInBtn.dataset.bound) {
        stayLoggedInBtn.dataset.bound = 'true';

        stayLoggedInBtn.addEventListener('click', async () => {
            try {
                await refreshAccessToken();

                document.activeElement?.blur();
                modal.hide();

                scheduleSessionWarning();

                console.log('Session refreshed successfully');
            } catch (error) {
                if (error.name === 'TimeoutError') {
                    modalEl.querySelector('.modal-body').textContent =
                        'Session refresh timed out. Select Stay logged in to try again.';
                    return;
                }
                console.error(error);

                clearTokens();
                window.location.href = '/login.html';
            }
        });
    }

    showAccessibleModal(modalEl, { initialFocus: '#sessionStayLoggedInBtn' });
}


function injectSessionTimeoutModal() {
    if (document.getElementById('sessionTimeoutModal')) {
        return;
    }

    const modalHTML = `
        <div class="modal fade" id="sessionTimeoutModal" tabindex="-1" aria-labelledby="sessionTimeoutModalLabel" aria-hidden="true">
            <div class="modal-dialog modal-dialog-centered">
                <div class="modal-content">
                    <div class="modal-header">
                        <h5 class="modal-title" id="sessionTimeoutModalLabel">
                            Session Expiring Soon
                        </h5>
                    </div>

                    <div class="modal-body">
                        Your session will expire in approximately 2 minutes.

                        Would you like to stay logged in?
                    </div>

                    <div class="modal-footer">
                        <button type="button"
                                class="btn btn-secondary"
                                id="sessionLogoutBtn">
                            Log Out
                        </button>

                        <button type="button"
                                class="btn btn-primary"
                                id="sessionStayLoggedInBtn">
                            Stay Logged In
                        </button>
                    </div>
                </div>
            </div>
        </div>
    `;

    document.body.insertAdjacentHTML('beforeend', modalHTML);
}

function scheduleSessionWarning() {
    const expiryTime = getTokenExpiryTime();

    if (!expiryTime) return;

    clearSessionTimers();

    const now = Date.now();
    const warningTime = expiryTime - (2 * 60 * 1000);

    const warningDelay = warningTime - now;
    const logoutDelay = expiryTime - now;

    // setTimeout overflows past ~24.8 days and would fire (log out) immediately.
    const MAX_TIMER_DELAY = 2147483647;
    if (logoutDelay > MAX_TIMER_DELAY) return;

    console.log('Session warning in:', warningDelay);
    console.log('Auto logout in:', logoutDelay);

    sessionWarningTimer = setTimeout(() => {
    showSessionTimeoutModal();
    }, Math.max(0, warningDelay));

    sessionLogoutTimer = setTimeout(() => {
    clearSessionTimers();
    clearTokens();
    window.location.href = '/login.html';
    }, Math.max(0, logoutDelay));
}



export function getTheme() {
    const savedTheme = localStorage.getItem(THEME_STORAGE_KEY);
    if (savedTheme === 'dark' || savedTheme === 'light') {
        return savedTheme;
    }
    return 'dark';
}

export function applyTheme(theme) {
    const value = theme === 'dark' ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', value);
    document.documentElement.setAttribute('data-bs-theme', value);
    document.documentElement.style.colorScheme = value;
}

export function setTheme(theme) {
    const value = theme === 'dark' ? 'dark' : 'light';
    localStorage.setItem(THEME_STORAGE_KEY, value);
    document.documentElement.classList.add('theme-transition');
    applyTheme(value);
    window.setTimeout(() => {
        document.documentElement.classList.remove('theme-transition');
    }, 300);
    
    // Dispatch event for other components to react
    window.dispatchEvent(new CustomEvent('themeChanged', { detail: { theme: value } }));
}

export function toggleTheme() {
    const newTheme = getTheme() === 'dark' ? 'light' : 'dark';
    setTheme(newTheme);
    
    // Update toggle if it exists
    const themeToggle = document.getElementById('theme-toggle');
    if (themeToggle) {
        themeToggle.checked = newTheme === 'dark';
    }
    return newTheme;
}

function initThemeToggle() {
    const themeToggle = document.getElementById('theme-toggle');
    if (!themeToggle) {
        console.debug('Theme toggle not found on this page');
        return;
    }

    // Set initial state from saved or system preference
    const currentTheme = getTheme();
    themeToggle.checked = currentTheme === 'dark';
    applyTheme(currentTheme);
    
    // Remove existing listeners by cloning (prevents duplicates)
    const newToggle = themeToggle.cloneNode(true);
    themeToggle.parentNode.replaceChild(newToggle, themeToggle);
    
    // Add change listener
    newToggle.addEventListener('change', () => {
        const newTheme = newToggle.checked ? 'dark' : 'light';
        setTheme(newTheme);
    });
}

// Sync theme across multiple tabs
window.addEventListener('storage', (event) => {
    if (event.key === THEME_STORAGE_KEY && event.newValue) {
        const newTheme = event.newValue === 'dark' ? 'dark' : 'light';
        applyTheme(newTheme);
        
        // Update toggle if it exists
        const themeToggle = document.getElementById('theme-toggle');
        if (themeToggle) {
            themeToggle.checked = newTheme === 'dark';
        }
    }
});

// ==========================================
// PASSWORD VISIBILITY TOGGLE
// ==========================================

function initPasswordVisibilityToggle() {
    const toggles = [
        { inputId: 'floatingPassword', toggleId: 'floatingPasswordToggle' },
        { inputId: 'password', toggleId: 'passwordToggle' }
    ];

    toggles.forEach(({ inputId, toggleId }) => {
        const input = document.getElementById(inputId);
        const toggle = document.getElementById(toggleId);

        if (!input || !toggle) {
            return;
        }

        const updateToggleState = () => {
            const isPasswordVisible = input.type === 'text';

            toggle.innerHTML = isPasswordVisible
                ? '<i class="bi bi-eye-slash" aria-hidden="true"></i>'
                : '<i class="bi bi-eye" aria-hidden="true"></i>';

            toggle.setAttribute(
                'aria-label',
                isPasswordVisible ? 'Hide password' : 'Show password'
            );

            toggle.setAttribute('aria-pressed', String(isPasswordVisible));
        };

        updateToggleState();

        toggle.addEventListener('click', () => {
            input.type = input.type === 'password' ? 'text' : 'password';
            updateToggleState();
        });
    });
}

// ==========================================
// FOOTER ATTRIBUTION
// ==========================================

function buildProjectFooterMarkup() {
    return `
        <div class="project-attribution-footer" id="project-attribution-footer">
            <span class="project-attribution-version">${LEADORBIT_VERSION}</span>
            <span class="project-attribution-separator">•</span>
            <a class="project-attribution-link" href="${LEADORBIT_REPO_URL}" target="_blank" rel="noreferrer noopener">
                <i class="bi bi-github me-1" aria-hidden="true"></i>GitHub repository
            </a>
            <span class="project-attribution-separator">•</span>
            <span class="project-attribution-note">Made with ❤️ for GSSoC 2026</span>
        </div>
    `;
}

function injectProjectFooter() {
    const footerMarkup = buildProjectFooterMarkup();

    const sidebarFooter = document.querySelector('.sidebar-footer');
    if (sidebarFooter && !sidebarFooter.querySelector('#project-attribution-footer')) {
        sidebarFooter.insertAdjacentHTML('afterbegin', footerMarkup);
    }

    if (/\/campaign-builder(\.html)?\/?$/i.test(window.location.pathname)) {
        const editorPanel = document.getElementById('editor-panel');
        if (editorPanel && !editorPanel.querySelector('#project-attribution-footer')) {
            editorPanel.insertAdjacentHTML('beforeend', footerMarkup);
        }
    }
}

// Apply theme on load
applyTheme(getTheme());

// ==========================================
// ACTIVE NAVIGATION LINK
// ==========================================
function setActiveNavLink() {
    const pathname = window.location.pathname;
    const navLinks = document.querySelectorAll('.nav-link');

    if (navLinks.length === 0) return;

    navLinks.forEach(link => {
        link.classList.remove('active');
        link.removeAttribute('aria-current');
    });

    let activeHref = '/dashboard.html';

    if (/\/campaign-builder(\.html)?\/?$/i.test(pathname)) {
        activeHref = '/campaigns.html';
    } else if (/\/dashboard(\.html)?\/?$/i.test(pathname)) {
        activeHref = '/dashboard.html';
    } else if (/\/leads(\.html)?\/?$/i.test(pathname)) {
        activeHref = '/leads.html';
    } else if (/\/campaigns(\.html)?\/?$/i.test(pathname)) {
        activeHref = '/campaigns.html';
    } else if (/\/analytics(\.html)?\/?$/i.test(pathname)) {
        activeHref = '/analytics.html';
    } else if (/\/settings(\.html)?\/?$/i.test(pathname)) {
        activeHref = '/settings.html';
    }

    const activeLink = document.querySelector(`a.nav-link[href="${activeHref}"]`);
    if (activeLink) {
        activeLink.classList.add('active');
        activeLink.setAttribute('aria-current', 'page');
    }
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', setActiveNavLink);
} else {
    setActiveNavLink();
}

// ==========================================
// APP SHELL INITIALIZATION
// ==========================================

let appShellInitialized = false;

async function initAppShell() {
    if (appShellInitialized) {
        return;
    }
    appShellInitialized = true;

    initThemeToggle();
    initPasswordVisibilityToggle();
    injectSessionTimeoutModal();

    document.addEventListener('click', (event) => {
    if (event.target.id === 'sessionLogoutBtn') {
        clearSessionTimers();
        clearTokens();

    const modalEl = document.getElementById('sessionTimeoutModal');
    if (modalEl && window.bootstrap) {
        bootstrap.Modal.getOrCreateInstance(modalEl).hide();
    }

    window.location.href = '/login.html';

    }
    });

    if (/\/(login|register)(\.html)?\/?$/i.test(window.location.pathname)) {
        return;
    }

    injectProjectFooter();

    try {
        const res = await fetchWithAuth('/auth/me/');
        if (!res.ok) throw new Error();

        const userData = await res.json();

        const userDisplays = document.querySelectorAll('.user-display-name');
        userDisplays.forEach(el => el.textContent = userData.email);

        const orgDisplays = document.querySelectorAll('.org-display-name');
        orgDisplays.forEach(el => {
            if (userData.organization) el.textContent = userData.organization.name;
        });

        const profileEmail = document.getElementById('profile-email');
        const profileRole = document.getElementById('profile-role');
        if (profileEmail) profileEmail.value = userData.email || '';
        if (profileRole) profileRole.value = userData.role || 'MEMBER';

        const geminiKeyInput = document.getElementById('gemini-api-key');
        const aiPersonalizationToggle = document.getElementById('enable-ai-personalization');
        const orgNameInput = document.getElementById('org-name');
        const orgIdInput = document.getElementById('org-id');

        if (userData.organization) {
            if (orgNameInput) orgNameInput.value = userData.organization.name || '';
            if (orgIdInput) orgIdInput.value = userData.organization.id || '';
            // The API never returns the secret itself, only has_gemini_api_key, so
            // never fill the key field. Show the saved state instead; settings.html
            // owns the status text and Clear Key button.
            if (geminiKeyInput) {
                geminiKeyInput.value = '';
                if (userData.organization.has_gemini_api_key) {
                    geminiKeyInput.placeholder = 'Saved — enter a new key to replace it';
                }
            }
            if (aiPersonalizationToggle) {
                aiPersonalizationToggle.checked = userData.organization.enable_ai_personalization !== false;
            }
        }

        console.log("Scheduling session warning...");
        scheduleSessionWarning();

    } catch (e) {
        console.error('Error loading user profile:', e);
    }

    const logoutBtn = document.getElementById('logout-btn');
    if (logoutBtn) {
        logoutBtn.addEventListener('click', (e) => {
            e.preventDefault();
            clearSessionTimers();
            clearTokens();
            window.location.href = '/login.html';
    });
    }
    
    // Responsive sidebar toggle
    const hamburgerBtn = document.getElementById('hamburger-btn');
    const sidebar = document.querySelector('.sidebar');
    const overlay = document.getElementById('sidebar-overlay');

    if (hamburgerBtn && sidebar && overlay) {
        const setSidebarOpen = (isOpen) => {
            sidebar.classList.toggle('sidebar-open', isOpen);
            overlay.classList.toggle('active', isOpen);
            hamburgerBtn.setAttribute('aria-expanded', String(isOpen));
        };

        if (!sidebar.id) sidebar.id = 'app-sidebar';
        hamburgerBtn.setAttribute('aria-controls', sidebar.id);
        hamburgerBtn.setAttribute('aria-expanded', 'false');

        hamburgerBtn.addEventListener('click', () => {
            setSidebarOpen(!sidebar.classList.contains('sidebar-open'));
        });

        overlay.addEventListener('click', () => {
            setSidebarOpen(false);
        });

        document.addEventListener('keydown', (event) => {
            if (event.key !== 'Escape' || !sidebar.classList.contains('sidebar-open')) return;
            // A modal owns its own Escape. Bootstrap drops .show before the event
            // reaches document, so look at where the event came from instead.
            const origin = event.target instanceof Element
                ? event.target.closest('.modal, dialog, [role="dialog"]')
                : null;
            if (origin || document.querySelector('dialog[open]')) return;
            setSidebarOpen(false);
            hamburgerBtn.focus();
        });
    }
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initAppShell, { once: true });
} else {
    initAppShell();
}

// ==========================================
// BACK TO TOP BUTTON
// ==========================================

function backToTopButton () {
    const scrollContainer = document.querySelector(".main-area");
    if (!scrollContainer || document.getElementById("back-to-top")) return;

    const button = document.createElement('button');
    button.type = 'button';
    button.id = 'back-to-top';
    button.className = 'back-to-top-button';
    button.setAttribute('aria-label', 'Back to top');
    button.title = 'Back to top';
    button.innerHTML = '<i class="bi bi-arrow-up" aria-hidden="true"></i>';
    document.body.appendChild(button);

    const updateVisibility = () => {
        button.classList.toggle('is-visible', scrollContainer.scrollTop > 400);
    };

    scrollContainer.addEventListener('scroll', updateVisibility, { passive: true });
    button.addEventListener('click', () => {
        scrollContainer.scrollTo({ top: 0, behavior: 'smooth' });
    });
    updateVisibility();
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', backToTopButton, { once: true });
} else {
    backToTopButton();
}

// ==========================================
// KEYBOARD SHORTCUTS
// ==========================================

const MAX_SHORTCUT_MODAL_RETRIES = 5;
let shortcutModalRetries = 0;

function injectShortcutsModal() {
    if (!document.getElementById('shortcutsHelpModal')) {
        const modalHTML = `
            <div class="modal fade" id="shortcutsHelpModal" tabindex="-1" aria-labelledby="shortcutsHelpModalLabel" aria-hidden="true">
                <div class="modal-dialog modal-dialog-centered">
                    <div class="modal-content">
                        <div class="modal-header">
                            <h5 class="modal-title" id="shortcutsHelpModalLabel">⌨️ Keyboard Shortcuts</h5>
                            <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Close"></button>
                        </div>
                        <div class="modal-body">
                            <table class="table table-borderless align-middle mb-0">
                                <thead>
                                    <tr class="border-bottom">
                                        <th>Shortcut</th>
                                        <th>Action</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    <tr><td><kbd>Alt + D</kbd></td><td>Navigate to Dashboard</td></tr>
                                    <tr><td><kbd>Alt + L</kbd></td><td>Navigate to Leads</td></tr>
                                    <tr><td><kbd>Alt + C</kbd></td><td>Navigate to Campaigns</td></tr>
                                    <tr><td><kbd>Alt + A</kbd></td><td>Navigate to Analytics</td></tr>
                                    <tr><td><kbd>Alt + S</kbd></td><td>Navigate to Settings</td></tr>
                                    <tr><td><kbd>Alt + N</kbd></td><td>New Campaign Builder</td></tr>
                                    <tr><td><kbd>Alt + T</kbd></td><td>Toggle Dark/Light Theme</td></tr>
                                    <tr><td><kbd>Ctrl/Cmd + S</kbd></td><td>Save campaign (Campaign Builder)</td></tr>
                                    <tr><td><kbd>?</kbd></td><td>Show this help menu</td></tr>
                                    <tr><td><kbd>/</kbd></td><td>Focus search bar</td></tr>
                                </tbody>
                            </table>
                        </div>
                    </div>
                </div>
            </div>
        `;
        document.body.insertAdjacentHTML('beforeend', modalHTML);
    }

    const sidebarFooter = document.querySelector('.sidebar-footer') || 
                          document.querySelector('aside .small') || 
                          document.querySelector('aside');
                          
    if (sidebarFooter) {
        shortcutModalRetries = 0;
        if (!document.getElementById('shortcut-trigger-btn')) {
            const linkHTML = `
                <div class="mt-2 pt-2 border-top border-secondary border-opacity-25" id="shortcut-link-wrapper">
                    <a href="#" id="shortcut-trigger-btn" class="text-white opacity-50 text-decoration-none small" title="Show Keyboard Shortcuts">
                        <i class="bi bi-keyboard me-1"></i> Shortcuts <kbd>?</kbd>
                    </a>
                </div>
            `;
            sidebarFooter.insertAdjacentHTML('afterbegin', linkHTML);

            document.getElementById('shortcut-trigger-btn').addEventListener('click', (e) => {
                e.preventDefault();
                const modalEl = document.getElementById('shortcutsHelpModal');
                if (modalEl && window.bootstrap) {
                    showAccessibleModal(modalEl, { initialFocus: '.btn-close' });
                }
            });
        }
    } else if (shortcutModalRetries < MAX_SHORTCUT_MODAL_RETRIES) {
        shortcutModalRetries += 1;
        setTimeout(injectShortcutsModal, 100);
    }
}

function initKeyboardShortcuts() {
    if (/\/(login|register)(\.html)?\/?$/i.test(window.location.pathname)) {
        return;
    }

    injectShortcutsModal();

    document.addEventListener('keydown', (event) => {
        if (document.querySelector('.modal.show, dialog[open]')) return;
        const activeEl = document.activeElement;
        if (activeEl && (
            activeEl.tagName === 'INPUT' || 
            activeEl.tagName === 'TEXTAREA' ||
            activeEl.tagName === 'SELECT' ||
            activeEl.isContentEditable
        )) {
            return;
        }

        // Show help modal
        if (event.key === '?') {
            event.preventDefault();
            const modalEl = document.getElementById('shortcutsHelpModal');
            if (modalEl && window.bootstrap) {
                showAccessibleModal(modalEl, { initialFocus: '.btn-close' });
            }
            return;
        }
        
        // Focus search
        if (event.key === '/') {
            const searchInput = document.querySelector('input[type="search"]') || 
                                document.querySelector('input[placeholder*="Search"]') ||
                                document.querySelector('.search-box input');
            if (searchInput) {
                event.preventDefault();
                searchInput.focus();
                searchInput.select();
            }
            return;
        }
        
        // Toggle theme with Alt+T so Ctrl/Cmd+T keeps opening a browser tab
        // Match on the physical key: on macOS, Option+T reports key '†'.
        if (event.altKey && !event.ctrlKey && !event.metaKey && event.code === 'KeyT') {
            event.preventDefault();
            toggleTheme();
            return;
        }

        // Alt shortcuts for navigation
        // Match on the physical key so macOS Option+ and AltGr layouts still work.
        if (event.altKey && !event.ctrlKey && !event.metaKey) {
            let targetPage = '';
            switch (event.code) {
                case 'KeyD': targetPage = 'dashboard.html'; break;
                case 'KeyL': targetPage = 'leads.html'; break;
                case 'KeyC': targetPage = 'campaigns.html'; break;
                case 'KeyA': targetPage = 'analytics.html'; break;
                case 'KeyS': targetPage = 'settings.html'; break;
                case 'KeyN': targetPage = 'campaign-builder.html'; break;
                default: return;
            }
            event.preventDefault();
            window.location.href = targetPage;
        }
    });
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initKeyboardShortcuts);
} else {
    initKeyboardShortcuts();
}

// Initialize Bootstrap tooltips, including dynamically rendered elements.
function initTooltips() {
    if (!window.bootstrap?.Tooltip) return;

    document.querySelectorAll('[data-bs-toggle="tooltip"]').forEach(element => {
        bootstrap.Tooltip.getOrCreateInstance(element);
    });
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initTooltips);
} else {
    initTooltips();
}

const tooltipObserver = new MutationObserver(() => initTooltips());
tooltipObserver.observe(document.documentElement, {
    childList: true,
    subtree: true
});
