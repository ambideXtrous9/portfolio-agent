/**
 * Unified API & WebSocket Client for ambideXtrous AI Portfolio
 */

// Retrieve or compute active Backend API Base
export function getAPIBase() {
  const isLocal = window.location.hostname === "localhost" ||
                  window.location.hostname === "127.0.0.1" ||
                  window.location.hostname.startsWith("192.168.");

  try {
    const custom = localStorage.getItem("ai_portfolio_backend_url");
    if (custom && custom.trim()) {
      const clean = custom.trim().replace(/\/+$/, "");
      if (!isLocal && (clean.includes("localhost") || clean.includes("127.0.0.1") || clean.startsWith("http://"))) {
        // Discard stale localhost override when on public HTTPS deployment to prevent mixed content
        return "/api";
      }
      return clean.endsWith("/api") ? clean : `${clean}/api`;
    }
  } catch (_) {}

  if (isLocal) {
    if (window.location.port === "8000" || window.location.port === "8050" || window.location.port === "80") {
      return "/api";
    }
    return `http://${window.location.hostname}:8050/api`;
  }

  // Cloud deployment (Vercel) defaults to /api (uses Vercel rewrites proxy)
  return "/api";
}

export function setBackendURL(url) {
  try {
    if (url && url.trim()) {
      const clean = url.trim().replace(/\/+$/, "");
      localStorage.setItem("ai_portfolio_backend_url", clean);
    } else {
      localStorage.removeItem("ai_portfolio_backend_url");
    }
  } catch (_) {}
}

export const API_BASE = getAPIBase();

// ─────────────────────────────────────────────────────────────────────────────
// Authentication & JWT State Management
// ─────────────────────────────────────────────────────────────────────────────
export function getAuthToken() {
  try {
    return localStorage.getItem("portfolio_auth_token") || "";
  } catch (_) {
    return "";
  }
}

/**
 * Decodes a JWT payload without verifying it (client-side scheduling only).
 * Returns null for malformed tokens.
 */
export function getTokenPayload(token) {
  try {
    const part = String(token || "").split(".")[1];
    if (!part) return null;
    const normalized = part.replace(/-/g, "+").replace(/_/g, "/");
    const padded = normalized + "=".repeat((4 - (normalized.length % 4)) % 4);
    const bytes = Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
    return JSON.parse(new TextDecoder().decode(bytes));
  } catch (_) {
    return null;
  }
}

/** Milliseconds until the stored token expires (Infinity when unknown). */
export function getTokenRemainingMs(token = getAuthToken()) {
  const payload = getTokenPayload(token);
  if (!payload || !payload.exp) return Infinity;
  return payload.exp * 1000 - Date.now();
}

export function setAuthToken(token) {
  try {
    if (token) {
      localStorage.setItem("portfolio_auth_token", token);
    } else {
      localStorage.removeItem("portfolio_auth_token");
    }
  } catch (_) {}
}

export function clearAuthToken() {
  try {
    localStorage.removeItem("portfolio_auth_token");
    localStorage.removeItem("portfolio_auth_user");
    localStorage.removeItem("portfolio_last_activity");
  } catch (_) {}
}

export function clearAuthUser() {
  try {
    localStorage.removeItem("portfolio_auth_user");
  } catch (_) {}
}

export function getAuthUser() {
  try {
    const raw = localStorage.getItem("portfolio_auth_user");
    return raw ? JSON.parse(raw) : null;
  } catch (_) {
    return null;
  }
}

export function setAuthUser(user) {
  try {
    if (user) {
      localStorage.setItem("portfolio_auth_user", JSON.stringify(user));
    } else {
      localStorage.removeItem("portfolio_auth_user");
    }
  } catch (_) {}
}

// Detect WebSocket Base URL matching the active backend
export function getWebSocketURL(path) {
  const cleanPath = path.startsWith("/") ? path : `/${path}`;
  const token = getAuthToken();
  const tokenQuery = token ? (cleanPath.includes("?") ? `&token=${encodeURIComponent(token)}` : `?token=${encodeURIComponent(token)}`) : "";

  try {
    const custom = localStorage.getItem("ai_portfolio_backend_url");
    if (custom && custom.trim()) {
      const wsProto = custom.startsWith("https") ? "wss:" : "ws:";
      const host = custom.replace(/^https?:\/\//, "").replace(/\/.*$/, "");
      return `${wsProto}//${host}/ws${cleanPath}${tokenQuery}`;
    }
  } catch (_) {}

  const wsProtocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  
  const isLocal = window.location.hostname === "localhost" ||
                  window.location.hostname === "127.0.0.1" ||
                  window.location.hostname.startsWith("192.168.");

  if (!isLocal || window.location.port === "8000" || window.location.port === "8050" || window.location.port === "80") {
    return `${wsProtocol}//${window.location.host}/ws${cleanPath}${tokenQuery}`;
  } else {
    // External local dev server (port 3000, 5173, etc.) fallback to FastAPI port 8050
    return `${wsProtocol}//${window.location.hostname}:8050/ws${cleanPath}${tokenQuery}`;
  }
}

/**
 * Check backend connectivity
 */
export async function checkBackendHealth() {
  const base = getAPIBase();
  try {
    const res = await fetch(`${base}/system/health`, { method: "GET" });
    if (res.ok) {
      const data = await res.json();
      return { ok: true, data };
    }
    return { ok: false, status: res.status, statusText: res.statusText };
  } catch (err) {
    return { ok: false, error: err.message };
  }
}

/**
 * REST Fetch utility with automatic Authorization Bearer token header
 */
export async function fetchAPI(endpoint, options = {}) {
  const base = getAPIBase();
  const url = `${base}${endpoint}`;
  const token = getAuthToken();

  const isPublicEndpoint = endpoint.includes("/system/health") || 
                          endpoint.includes("/auth/login") || 
                          endpoint.includes("/auth/signup") ||
                          endpoint.includes("/auth/forgot-password") ||
                          endpoint.includes("/auth/reset-password") ||
                          endpoint.includes("/auth/oauth/providers") ||
                          endpoint.includes("/voice") ||
                          endpoint.includes("/portfolio") ||
                          endpoint.includes("/stock") ||
                          endpoint.includes("/cluster");

  if (!token && !isPublicEndpoint) {
    window.dispatchEvent(new CustomEvent("portfolio:unauthorized", { detail: { endpoint } }));
    throw new Error("Authentication required. Please sign in to access this feature.");
  }

  const isAuthAction = endpoint.includes("/auth/login") ||
                       endpoint.includes("/auth/signup") ||
                       endpoint.includes("/auth/forgot-password") ||
                       endpoint.includes("/auth/reset-password");

  const headers = {
    'Accept': 'application/json',
    ...(token ? { 'Authorization': `Bearer ${token}` } : {}),
    ...(options.headers || {})
  };
  try {
    const response = await fetch(url, {
      ...options,
      headers,
      credentials: options.credentials || "include"
    });

    if (!response.ok) {
      let errDetail = response.statusText;
      try {
        const errJson = await response.json();
        errDetail = errJson.detail || errJson.message || JSON.stringify(errJson);
      } catch (_) {}

      // A 401 on a protected endpoint means the token is dead; clear it once.
      // Failed login/signup/password attempts are expected 401s and must never
      // look like a session expiry.
      if (response.status === 401 && token && !isAuthAction) {
        clearAuthToken();
        clearAuthUser();
        try { localStorage.removeItem("portfolio_last_activity"); } catch (_) {}
        window.dispatchEvent(new CustomEvent("portfolio:unauthorized", { detail: { endpoint } }));
      }

      const error = new Error(`API Error (${response.status}): ${errDetail}`);
      error.status = response.status;
      error.endpoint = endpoint;
      throw error;
    }
    const resData = await response.json();
    if (token) {
      try {
        localStorage.setItem("portfolio_last_activity", Date.now().toString());
      } catch (_) {}
    }
    return resData;
  } catch (error) {
    console.error(`Fetch failed for ${url}:`, error);
    throw error;
  }
}

/**
 * Unified resilient Agent streaming client supporting SSE with automatic REST fallback.
 * Works seamlessly on Vercel edge proxies, Cloudflare tunnels, and local dev environments.
 *
 * @param {'tour' | 'harry'} agentType
 * @param {string} query
 * @param {object} callbacks - { onStatus, onToolCall, onToolResult, onToken, onDone, onError }
 */
export function streamAgent(agentType, query, { sessionId, onStatus, onToolCall, onToolResult, onToken, onDone, onError }) {
  const base = getAPIBase();
  const token = getAuthToken();

  // Guard against unauthenticated invocation
  if (!token) {
    window.dispatchEvent(new CustomEvent("portfolio:unauthorized", { detail: { agentType } }));
    if (onError) onError("Authentication required. Please sign in to consult the agent.");
    return { abort: () => {} };
  }

  const sessionParam = sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : "";
  const ssePath = agentType === "tour" ? "/tour/stream" : "/harry/ask/stream";
  const sseUrl = new URL(`${base}${ssePath}`, window.location.href);

  // Same-origin (or same-site localhost): rely on the httpOnly auth cookie
  // instead of putting the JWT in the URL (avoids token leakage into logs/history).
  const sameOrigin = sseUrl.origin === window.location.origin ||
    (window.location.hostname === "localhost" && sseUrl.hostname === "localhost") ||
    (window.location.hostname === "127.0.0.1" && sseUrl.hostname === "127.0.0.1");
  const tokenParam = sameOrigin ? "" : `&token=${encodeURIComponent(token)}`;
  const sseEndpoint = `${sseUrl.href}?query=${encodeURIComponent(query)}${sessionParam}${tokenParam}`;

  console.log(`📡 [streamAgent] Starting SSE stream for ${agentType}${sameOrigin ? " (cookie auth)" : ""}`);

  let es = null;
  let receivedDone = false;
  let aborted = false;
  let hasFallbackRun = false;

  const cleanup = () => {
    if (es) {
      try { es.close(); } catch (_) {}
      es = null;
    }
  };

  const runRestFallback = async (reason) => {
    if (receivedDone || aborted || hasFallbackRun) return;
    hasFallbackRun = true;
    cleanup();
    console.warn(`⚠️ [streamAgent] SSE ${reason} for ${agentType}. Switching to REST fallback...`);

    if (onStatus) {
      onStatus({
        node: "synthesizing",
        message: "⚡ Generating complete agent analysis...",
        elapsed: 0
      });
    }

    try {
      const endpoint = agentType === "tour" ? "/tour/plan" : "/harry/ask";
      const payload = { query: query };
      if (sessionId) payload.session_id = sessionId;
      const res = await fetchAPI(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });

      let content = "";
      if (agentType === "tour") {
        content = res.itinerary_markdown || "";
      } else {
        content = res.article || "";
      }

      receivedDone = true;
      if (onDone) {
        onDone({
          content: content,
          full_text: content,
          elapsed: res.execution_time_seconds || 0,
          raw: res
        });
      }
    } catch (restErr) {
      console.error(`❌ [streamAgent] REST fallback failed:`, restErr);
      if (onError) {
        const msg = restErr?.message || (typeof restErr === "string" ? restErr : JSON.stringify(restErr)) || "Request failed";
        onError(msg);
      }
    }
  };

  try {
    es = new EventSource(sseEndpoint, { withCredentials: true });
  } catch (err) {
    console.warn(`[streamAgent] EventSource constructor failed:`, err);
    runRestFallback("init_failed");
    return { abort: () => { aborted = true; cleanup(); } };
  }

  // Fallback timer: if no event arrives within 25 seconds, switch to REST
  let initialEventTimer = setTimeout(() => {
    if (!receivedDone && !aborted && !hasFallbackRun) {
      console.warn(`[streamAgent] First event timeout for ${agentType}. Switching to REST...`);
      runRestFallback("first_event_timeout");
    }
  }, 25000);

  const clearTimer = () => {
    if (initialEventTimer) {
      clearTimeout(initialEventTimer);
      initialEventTimer = null;
    }
  };

  es.addEventListener("status", (event) => {
    clearTimer();
    try {
      const data = JSON.parse(event.data);
      if (onStatus) onStatus(data);
    } catch (_) {}
  });

  es.addEventListener("tool_call", (event) => {
    clearTimer();
    try {
      const data = JSON.parse(event.data);
      if (onToolCall) onToolCall(data.tool, data.input || data.args);
    } catch (_) {}
  });

  es.addEventListener("tool_result", (event) => {
    clearTimer();
    try {
      const data = JSON.parse(event.data);
      if (onToolResult) onToolResult(data.tool, data.output || data.message);
    } catch (_) {}
  });

  es.addEventListener("token", (event) => {
    clearTimer();
    try {
      const data = JSON.parse(event.data);
      if (onToken) onToken(data.token || data.content || "");
    } catch (_) {
      if (onToken) onToken(event.data);
    }
  });

  es.addEventListener("done", (event) => {
    clearTimer();
    receivedDone = true;
    cleanup();
    try {
      const data = JSON.parse(event.data);
      if (onDone) onDone(data);
    } catch (_) {
      if (onDone) onDone({ content: event.data, full_text: event.data });
    }
  });

  es.addEventListener("error", (event) => {
    clearTimer();
    if (receivedDone || aborted) return;
    runRestFallback("connection_error");
  });

  es.onerror = () => {
    clearTimer();
    if (receivedDone || aborted) return;
    runRestFallback("transport_error");
  };

  return {
    abort: () => {
      aborted = true;
      clearTimer();
      cleanup();
    }
  };
}

/**
 * WebSocket Streaming Client with structured agent event handling
 */
export function streamWS(endpoint, payload, { onStatus, onToolCall, onToolResult, onToken, onDone, onError }) {
  const wsUrl = getWebSocketURL(endpoint);
  console.log(`🔌 Connecting WebSocket to: ${wsUrl}`);
  
  let socket;
  try {
    socket = new WebSocket(wsUrl);
  } catch (err) {
    if (onError) onError(`Failed to initialize WebSocket to ${wsUrl}: ${err.message}`);
    return null;
  }

  socket.onopen = () => {
    console.log(`🟢 WebSocket connected to ${endpoint}`);
    socket.send(JSON.stringify(payload));
  };

  socket.onmessage = (event) => {
    try {
      const data = JSON.parse(event.data);
      switch (data.type) {
        case 'status':
          if (onStatus) onStatus(data.content || data);
          break;
        case 'tool_call':
          if (onToolCall) onToolCall(data.tool, data.input || data.args);
          break;
        case 'tool_result':
          if (onToolResult) onToolResult(data.tool, data.output || data.message);
          break;
        case 'token':
          if (onToken) onToken(data.content || data.token || "");
          break;
        case 'done':
          if (onDone) onDone(data.content || data);
          socket.close();
          break;
        case 'error':
          if (onError) onError(data.content || data.message || "WebSocket error");
          socket.close();
          break;
        default:
          if (onToken && data.content) onToken(data.content);
      }
    } catch (e) {
      console.warn("WebSocket non-json message:", event.data);
      if (onToken) onToken(event.data);
    }
  };

  socket.onerror = (err) => {
    console.error(`❌ WebSocket error on ${endpoint}:`, err);
    if (onError) onError(`WebSocket connection failed to ${wsUrl}. Check that backend is running and supports WebSockets.`);
  };

  socket.onclose = () => {
    console.log(`🔌 WebSocket connection closed for ${endpoint}`);
  };

  return socket;
}

// ─────────────────────────────────────────────────────────────────────────────
// Authentication API Operations
// ─────────────────────────────────────────────────────────────────────────────
export async function apiSignup(email, fullName, password) {
  const data = await fetchAPI("/auth/signup", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, full_name: fullName, password }),
  });
  if (data.access_token) {
    setAuthToken(data.access_token);
    setAuthUser(data.user);
    try {
      localStorage.setItem("portfolio_last_activity", Date.now().toString());
    } catch (_) {}
  }
  return data;
}

export async function apiLogin(email, password) {
  const data = await fetchAPI("/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, password }),
  });
  if (data.access_token) {
    setAuthToken(data.access_token);
    setAuthUser(data.user);
    try {
      localStorage.setItem("portfolio_last_activity", Date.now().toString());
    } catch (_) {}
  }
  return data;
}

export async function apiLogout() {
  // Capture the token before wiping local state so the backend can revoke it.
  const token = getAuthToken();

  // 1. Immediately wipe local state synchronously
  clearAuthToken();
  clearAuthUser();
  try {
    localStorage.removeItem("portfolio_last_activity");
  } catch (_) {}

  // 2. Broadcast logout event to active components
  try {
    window.dispatchEvent(new CustomEvent("portfolio:auth-logout"));
  } catch (_) {}

  // 3. Fire-and-forget backend revocation without blocking UI
  try {
    const base = getAPIBase();
    fetch(`${base}/auth/logout`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...(token ? { "Authorization": `Bearer ${token}` } : {}),
      },
      credentials: "include",
      keepalive: true,
    }).catch(() => {});
  } catch (_) {}
}

/** Rotates the current access token and stores the fresh one. */
export async function apiRefreshToken() {
  const data = await fetchAPI("/auth/refresh", { method: "POST" });
  if (data.access_token) {
    setAuthToken(data.access_token);
    if (data.user) setAuthUser(data.user);
  }
  return data;
}

/**
 * Refreshes the token only when it is close to expiry (default: 24h left).
 * Safe to call on load, on focus, and from a periodic timer.
 */
export async function refreshAuthIfNeeded(thresholdMs = 24 * 60 * 60 * 1000) {
  const token = getAuthToken();
  if (!token) return false;
  if (getTokenRemainingMs(token) > thresholdMs) return true;
  try {
    await apiRefreshToken();
    return true;
  } catch (err) {
    // Network hiccups should not sign the user out; a real 401 already did.
    console.warn("Token refresh deferred:", err?.message || err);
    return false;
  }
}

export async function apiGetMe() {
  return await fetchAPI("/auth/me", { method: "GET" });
}

export async function apiForgotPassword(email) {
  return await fetchAPI("/auth/forgot-password", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email: email.trim().toLowerCase() }),
  });
}

export async function apiResetPassword(token, newPassword) {
  return await fetchAPI("/auth/reset-password", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token: token.trim(), new_password: newPassword }),
  });
}

// ─────────────────────────────────────────────────────────────────────────────
// OAuth 2.0 Social Login (Google & GitHub)
// ─────────────────────────────────────────────────────────────────────────────
export function getOAuthLoginURL(provider, nextPage = "home") {
  const base = getAPIBase();
  const cleanProvider = encodeURIComponent(String(provider || "").trim().toLowerCase());
  const cleanNext = encodeURIComponent(String(nextPage || "home").trim().toLowerCase());
  return `${base}/auth/oauth/${cleanProvider}/login?next=${cleanNext}`;
}

export async function apiGetOAuthProviders() {
  const data = await fetchAPI("/auth/oauth/providers", { method: "GET" });
  return {
    google: Boolean(data?.google),
    github: Boolean(data?.github),
  };
}

/**
 * Bootstraps localStorage JWT + user profile from the httpOnly access_token cookie
 * set by /api/auth/oauth/{provider}/callback without triggering missing-token errors.
 */
export async function apiBootstrapOAuthSession() {
  const base = getAPIBase();
  const response = await fetch(`${base}/auth/refresh`, {
    method: "POST",
    headers: { Accept: "application/json" },
    credentials: "include",
  });
  if (!response.ok) {
    let errDetail = response.statusText;
    try {
      const errJson = await response.json();
      errDetail = errJson.detail || errJson.message || errDetail;
    } catch (_) {}
    const error = new Error(`OAuth session bootstrap failed (${response.status}): ${errDetail}`);
    error.status = response.status;
    throw error;
  }
  const data = await response.json();
  if (data.access_token) {
    setAuthToken(data.access_token);
    if (data.user) setAuthUser(data.user);
    try {
      localStorage.setItem("portfolio_last_activity", Date.now().toString());
    } catch (_) {}
  }
  return data;
}

// ─────────────────────────────────────────────────────────────────────────────
// Chat History & PostgreSQL Checkpoint Operations
// ─────────────────────────────────────────────────────────────────────────────
export async function apiGetChatHistory(threadId) {
  return await fetchAPI(`/chat/threads/${encodeURIComponent(threadId)}/history`, { method: "GET" });
}

export async function apiClearChatHistory(threadId) {
  return await fetchAPI(`/chat/threads/${encodeURIComponent(threadId)}`, { method: "DELETE" });
}


