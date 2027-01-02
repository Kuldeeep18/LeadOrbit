import { API_BASE_OVERRIDE } from './runtime-config.js';

const storedApiBase = localStorage.getItem('api_base_url');
const isLocalhost = ['localhost', '127.0.0.1'].includes(window.location.hostname);
const defaultApiBase = isLocalhost
    ? 'http://127.0.0.1:8000/api/v1'
    : 'https://leadorbit.onrender.com/api/v1';
export const API_BASE = (storedApiBase || API_BASE_OVERRIDE || defaultApiBase).replace(/\/$/, '');

export const setTokens = (access, refresh) => {
    localStorage.setItem('access_token', access);
    localStorage.setItem('refresh_token', refresh);
};

export const getAccessToken = () => localStorage.getItem('access_token');
export const getRefreshToken = () => localStorage.getItem('refresh_token');
export const clearTokens = () => {
    localStorage.removeItem('access_token');
    localStorage.removeItem('refresh_token');
};

let refreshPromise = null;

const redirectToLogin = () => {
    clearTokens();
    window.location.href = '/login.html';
};

export const refreshAccessToken = async () => {
    const refresh = getRefreshToken();
    if (!refresh) {
        throw new Error('Missing refresh token');
    }

    if (!refreshPromise) {
        refreshPromise = fetchWithTimeout(`${API_BASE}/token/refresh/`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ refresh }),
        })
            .then(async (res) => {
                if (!res.ok) {
                    throw new Error('Refresh failed');
                }

                const data = await res.json();
                if (!data.access) {
                    throw new Error('Refresh response missing access token');
                }

                localStorage.setItem('access_token', data.access);
                if (data.refresh) {
                    localStorage.setItem('refresh_token', data.refresh);
                }
                return data.access;
            })
            .finally(() => {
                refreshPromise = null;
            });
    }

    return refreshPromise;
};

const buildRequestHeaders = (options, token = getAccessToken()) => {
    const headers = {
        'Content-Type': 'application/json',
        ...options.headers,
    };

    if (token) {
        headers['Authorization'] = `Bearer ${token}`;
    } else {
        delete headers['Authorization'];
    }

    // Don't set content-type for FormData (like CSV uploads)
    if (options.body instanceof FormData) {
        delete headers['Content-Type'];
    }

    return headers;
};

export const fetchWithTimeout = async (url, options = {}) => {
    const { timeoutMs: rawTimeoutMs, signal: externalSignal, ...fetchOptions } = options;
    const timeoutMs = Number(rawTimeoutMs) > 0 ? Number(rawTimeoutMs) : 20000;
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), timeoutMs);
    const signal = externalSignal
        ? (typeof AbortSignal.any === 'function'
            ? AbortSignal.any([externalSignal, controller.signal])
            : externalSignal)
        : controller.signal;

    try {
        return await fetch(url, {
            ...fetchOptions,
            signal,
        });
    } catch (error) {
        if (error.name === 'AbortError') {
            if (externalSignal?.aborted) {
                throw error;
            }
            const timeout = new Error(`Request timed out. Check if the backend is running at ${API_BASE}.`);
            timeout.name = 'TimeoutError';
            throw timeout;
        }
        if (error instanceof TypeError) {
            throw new Error(`Cannot reach backend API at ${API_BASE}. Check that the backend server is running.`);
        }
        throw error;
    } finally {
        clearTimeout(timeoutId);
    }
};

const sendApiRequest = async (endpoint, options = {}, token = getAccessToken()) => {
    const headers = buildRequestHeaders(options, token);
    return fetchWithTimeout(`${API_BASE}${endpoint}`, {
        ...options,
        headers,
    });
};

export const fetchWithAuth = async (endpoint, options = {}) => {
    const token = getAccessToken();
    let response = await sendApiRequest(endpoint, options, token);

    if (response.status === 401) {
        try {
            const refreshedToken = await refreshAccessToken();
            response = await sendApiRequest(endpoint, options, refreshedToken);
        } catch (error) {
            if (error.name === 'TimeoutError') throw error;
            redirectToLogin();
            throw new Error("Unauthorized");
        }

        if (response.status === 401) {
            redirectToLogin();
            throw new Error("Unauthorized");
        }
    }

    return response;
};


const getApiErrorMessage = async (response, fallback) => {
    try {
        const data = await response.json();

        if (typeof data === 'string') return data;
        if (typeof data.detail === 'string') return data.detail;

        return Object.entries(data)
            .map(([field, messages]) => {
                const message = Array.isArray(messages)
                    ? messages.join(', ')
                    : typeof messages === 'string'
                        ? messages
                        : JSON.stringify(messages);

                return `${field}: ${message}`;
            })
            .join('\n') || fallback;
    } catch {
        return fallback;
    }
};

export const login = async (email, password) => {
    const res = await fetchWithTimeout(`${API_BASE}/token/`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email, password })
    });

    if (!res.ok) {
        throw new Error(await getApiErrorMessage(res, 'Login failed'));
    }

    const data = await res.json();
    setTokens(data.access, data.refresh);
    return data;
};

export const register = async (userData) => {
    const res = await fetchWithTimeout(`${API_BASE}/auth/register/`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(userData)
    });

    if (!res.ok) {
        throw new Error(await getApiErrorMessage(res, 'Registration failed'));
    }

    const data = await res.json();
    setTokens(data.access, data.refresh);
    return data;
};
