/**
 * Master Application Coordinator for ambideXtrous AI Portfolio
 * Handles reactive navigation, dynamic sidebar banner image updates,
 * URL query param synchronization, authentication state (abc:123), and controller initialization.
 */

import {
  fetchAPI,
  checkBackendHealth,
  setBackendURL,
  getAuthToken,
  setAuthToken,
  clearAuthToken,
  clearAuthUser,
  getAuthUser,
  setAuthUser,
  apiLogin,
  apiSignup,
  apiLogout,
  apiGetMe,
  apiForgotPassword,
  apiResetPassword,
  apiGetOAuthProviders,
  apiBootstrapOAuthSession,
  getOAuthLoginURL,
  apiGetChatHistory,
  apiClearChatHistory,
  refreshAuthIfNeeded,
} from "./api.js";
import { initTourAgent } from "./tour.js";
import { initHarryScholar } from "./harry.js";
import { initStockScreener } from "./stock.js";
import { initYoloLogo, initImageClassifier } from "./vision.js";
import { initClusterSandbox } from "./cluster.js";
import { initVoiceAgent } from "./voice.js";

// Dynamic sidebar images matching section themes
const SIDEBAR_IMAGES = {
  boom: "assets/images/boom.png",
  stock: "https://cdn-icons-gif.flaticon.com/17507/17507028.gif",
  harry: "https://64.media.tumblr.com/e5e401e35d609e217c19a24204360b8d/tumblr_mg3h0yvGFD1rgpyeqo1_500.gif",
  tour: "assets/images/mcp_airbnb.png",
  voice: "assets/images/studio_mic.png",
  yolo: "https://images.squarespace-cdn.com/content/v1/5a42a3000abd044bd3244bf2/1551247107452-HYAEHY39IKJ2LJTGNLQR/YOLO-Lettering-Sticker-Joan-Quiros.gif",
  classifier: "https://mlnotebook.github.io/img/CNN/poolfig.gif",
  cluster: "https://cdn.dribbble.com/userupload/20456242/file/original-f31f3824dec1d33b1abf5895ce03de45.gif",
};

// Protected tabs requiring explicit user authentication
const PROTECTED_TABS = [
  "tab-stock",
  "tab-harry",
  "tab-tour",
  "tab-voice",
  "tab-yolo",
  "tab-classifier",
];

document.addEventListener("DOMContentLoaded", () => {
  console.log("⚡ ambideXtrous AI Portfolio Initialized");

  const sidebarImg = document.getElementById("sidebar-banner-img");
  const navButtons = document.querySelectorAll(".st-nav-btn");
  const tabViews = document.querySelectorAll(".st-tab-view");
  const authContainer = document.querySelector(".st-sidebar-auth");

  // Session expires only after 7 days without any activity. Tokens rotate
  // automatically while the tab is in use, so normal sessions never drop.
  const INACTIVITY_TIMEOUT_MS = 7 * 24 * 60 * 60 * 1000;

  function recordUserActivity() {
    if (!getAuthToken()) return;
    try {
      localStorage.setItem("portfolio_last_activity", Date.now().toString());
    } catch (_) {}
  }

  // Throttle user interaction tracking (max once every 15s)
  let lastRecordedActivity = 0;
  function handleUserInteraction() {
    const now = Date.now();
    if (now - lastRecordedActivity > 15000) {
      lastRecordedActivity = now;
      recordUserActivity();
    }
  }

  ["click", "keydown", "mousemove", "scroll", "touchstart"].forEach((evt) => {
    window.addEventListener(evt, handleUserInteraction, { passive: true });
  });

  // Authentication State
  let token = getAuthToken();
  let currentUser = getAuthUser();
  let isLoggedIn = false;
  let redirectAfterLogin = null;

  const lastActivityStr = localStorage.getItem("portfolio_last_activity");
  const lastActivity = lastActivityStr ? parseInt(lastActivityStr, 10) : 0;
  const now = Date.now();

  const initialUrlParams = new URLSearchParams(window.location.search);
  const oauthStatusParam = initialUrlParams.get("oauth");
  const oauthReasonParam = initialUrlParams.get("reason");
  const initialPageParam = initialUrlParams.get("page");
  if (oauthStatusParam) {
    const cleanUrl = new URL(window.location.href);
    cleanUrl.searchParams.delete("oauth");
    cleanUrl.searchParams.delete("reason");
    window.history.replaceState({}, "", cleanUrl);
  }

  const OAUTH_ERROR_MESSAGES = {
    access_denied: "Sign-in was canceled. Please try again when ready.",
    invalid_state: "Sign-in session expired or could not be verified. Please try again.",
    email_not_verified: "Your provider account must have a primary verified email address.",
    not_configured: "This login provider is not configured on this server yet.",
    account_disabled: "This account is deactivated. Please contact support.",
    provider_error: "Could not complete sign-in with the provider. Please try again.",
  };

  // Validate existing session token on load with the inactivity deadline
  if (oauthStatusParam === "success") {
    // Wait for cookie-based OAuth bootstrap before running initial protected-tab navigation.
    isLoggedIn = false;
    updateAuthUI();
  } else if (token) {
    if (lastActivity && (now - lastActivity > INACTIVITY_TIMEOUT_MS)) {
      console.warn("⏱️ Stored session expired after prolonged inactivity. Clearing credentials.");
      clearAuthToken();
      clearAuthUser();
      try { localStorage.removeItem("portfolio_last_activity"); } catch (_) {}
      token = null;
      currentUser = null;
      isLoggedIn = false;
      showToast("Session expired after prolonged inactivity. Please sign in again.", "info");
      updateAuthUI();
    } else {
      isLoggedIn = true;
      recordUserActivity();
      updateAuthUI();

      apiGetMe()
        .then((user) => {
          currentUser = user;
          setAuthUser(user);
          isLoggedIn = true;
          updateAuthUI();
          return refreshAuthIfNeeded();
        })
        .catch((err) => {
          if (err?.status === 401) {
            // fetchAPI already cleared local credentials and opened the
            // sign-in prompt through portfolio:unauthorized.
            navigateToTab("tab-home", "boom");
            return;
          }
          // A cold start, proxy hiccup or backend 5xx must never destroy a
          // still-valid local session. Keep the cached profile and retry later.
          console.warn("Could not verify session right now; keeping cached session.", err);
        });
    }
  } else {
    isLoggedIn = false;
    currentUser = null;
    updateAuthUI();
  }

  // Sliding session: rotate the access token before it expires so an active
  // tab is never signed out by a 401 in the middle of a task.
  setInterval(() => {
    if (getAuthToken()) refreshAuthIfNeeded();
  }, 30 * 60 * 1000);

  // Inactivity watchdog: periodically checks the inactivity deadline
  setInterval(() => {
    const activeToken = getAuthToken();
    if (!activeToken) return;
    const actStr = localStorage.getItem("portfolio_last_activity");
    const act = actStr ? parseInt(actStr, 10) : 0;
    if (!act) {
      recordUserActivity();
      return;
    }
    if (Date.now() - act > INACTIVITY_TIMEOUT_MS) {
      console.warn("⏱️ Inactivity watchdog: idle past deadline. Triggering auto-logout.");
      handleLogout(null, "Session expired after prolonged inactivity.");
    }
  }, 30000);

  // Auto-logout if the user re-focuses the tab after the inactivity deadline
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      const activeToken = getAuthToken();
      if (!activeToken) return;
      const actStr = localStorage.getItem("portfolio_last_activity");
      const act = actStr ? parseInt(actStr, 10) : 0;
      if (!act) {
        recordUserActivity();
        return;
      }
      if (Date.now() - act > INACTIVITY_TIMEOUT_MS) {
        console.warn("⏱️ Tab visibility check: idle past deadline. Triggering auto-logout.");
        handleLogout(null, "Session expired after prolonged inactivity.");
      } else {
        recordUserActivity();
        refreshAuthIfNeeded();
      }
    }
  });

  // Listen for broadcast logout events across tabs/windows
  window.addEventListener("portfolio:auth-logout", () => {
    token = null;
    currentUser = null;
    isLoggedIn = false;
    updateAuthUI();
  });

  // Listen for unauthorized 401 events: prompt user to sign in
  let lastUnauthorizedNotice = 0;
  window.addEventListener("portfolio:unauthorized", (e) => {
    clearAuthToken();
    clearAuthUser();
    try { localStorage.removeItem("portfolio_last_activity"); } catch (_) {}
    token = null;
    currentUser = null;
    isLoggedIn = false;
    updateAuthUI();

    // Several parallel requests can 401 together after a deploy; show one
    // prompt instead of stacking identical toasts.
    const noticeNow = Date.now();
    if (noticeNow - lastUnauthorizedNotice < 4000) return;
    lastUnauthorizedNotice = noticeNow;

    activateView("tab-home", "boom");
    closeAllModals();
    openModal("auth-modal");
    setAuthModalView("login");
    const feature = e?.detail?.feature || "this AI feature";
    showToast(`Authentication required. Please sign in to access ${feature}.`, "error");
  });

  // Navigation click handler
  navButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      const targetTab = btn.getAttribute("data-tab");
      const imgKey = btn.getAttribute("data-img") || "boom";

      if (PROTECTED_TABS.includes(targetTab) && !isLoggedIn) {
        redirectAfterLogin = targetTab;
        openModal("auth-modal");
        setAuthModalView("login");
        showToast("Please sign in or register to access this AI feature.", "info");
        return;
      }

      navigateToTab(targetTab, imgKey);
    });
  });

  function navigateToTab(targetTab, imgKey = "boom") {
    if (PROTECTED_TABS.includes(targetTab) && !isLoggedIn) {
      redirectAfterLogin = targetTab;
      openModal("auth-modal");
      setAuthModalView("login");
      showToast("Please sign in or register to access this AI feature.", "info");
      return;
    }
    activateView(targetTab, imgKey);
  }

  function activateView(tabId, imgKey) {
    // 1. Update active button
    navButtons.forEach((b) => {
      if (b.getAttribute("data-tab") === tabId) {
        b.classList.add("active");
      } else {
        b.classList.remove("active");
      }
    });

    // 2. Switch tab view
    tabViews.forEach((v) => v.classList.remove("active"));
    const activeView = document.getElementById(tabId);
    if (activeView) {
      activeView.classList.add("active");
      window.scrollTo({ top: 0, behavior: "smooth" });
      setTimeout(() => {
        window.dispatchEvent(new Event("resize"));
      }, 50);

      // Wide layout toggle for conversational agent workspaces to utilize full area
      const blockContainer = document.querySelector(".st-block-container");
      if (blockContainer) {
        if (tabId === "tab-tour" || tabId === "tab-harry") {
          blockContainer.classList.add("st-wide-layout");
        } else {
          blockContainer.classList.remove("st-wide-layout");
        }
      }

      // Trigger dynamic stock catalog load if navigating to Stock Screener
      if (tabId === "tab-stock") {
        window.dispatchEvent(new CustomEvent("portfolio:load_stock_catalog"));
      }
      // Trigger cluster sandbox plot check and resize
      if (tabId === "tab-cluster") {
        window.dispatchEvent(new CustomEvent("portfolio:activate_cluster"));
      }
    }

    // 3. Update dynamic circular sidebar image
    if (sidebarImg && SIDEBAR_IMAGES[imgKey]) {
      sidebarImg.src = SIDEBAR_IMAGES[imgKey];
    }

    // 4. Update URL query params
    const pageName = tabId.replace("tab-", "");
    const url = new URL(window.location);
    url.searchParams.set("page", pageName);
    window.history.replaceState({}, "", url);
  }

  function escapeHtml(str) {
    if (!str) return "";
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#039;");
  }

  // ───────────────────────────────────────────────────────────────────────────
  // Floating Toast Notification System
  // ───────────────────────────────────────────────────────────────────────────
  function showToast(message, type = "info") {
    const container = document.getElementById("toast-container");
    if (!container) return;
    const toast = document.createElement("div");
    toast.className = `toast-item toast-${type}`;
    const icon = type === "success" ? "✅" : (type === "error" ? "❌" : "ℹ️");
    toast.innerHTML = `
      <span class="toast-icon">${icon}</span>
      <span class="toast-msg">${escapeHtml(message)}</span>
      <button type="button" class="toast-close" title="Dismiss">&times;</button>
    `;
    container.appendChild(toast);
    requestAnimationFrame(() => toast.classList.add("is-visible"));
    const dismiss = () => {
      toast.classList.remove("is-visible");
      setTimeout(() => toast.remove(), 250);
    };
    toast.querySelector(".toast-close")?.addEventListener("click", dismiss);
    setTimeout(dismiss, 4500);
  }

  window.addEventListener("portfolio:toast", (e) => {
    if (e.detail?.message) {
      showToast(e.detail.message, e.detail.type || "info");
    }
  });

  // ───────────────────────────────────────────────────────────────────────────
  // Modal Backdrop Handlers
  // ───────────────────────────────────────────────────────────────────────────
  function openModal(modalId) {
    const m = document.getElementById(modalId);
    if (m) m.classList.add("is-open");
  }

  function closeAllModals() {
    document.querySelectorAll(".modal-backdrop").forEach((m) => m.classList.remove("is-open"));
    document.querySelectorAll(".st-modal-overlay").forEach((m) => m.classList.remove("open"));
  }

  document.querySelectorAll("[data-modal-close]").forEach((btn) => {
    btn.addEventListener("click", closeAllModals);
  });

  document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) closeAllModals();
    });
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeAllModals();
    }
  });

  // ───────────────────────────────────────────────────────────────────────────
  // Authentication Modals (Sign In, Register, Forgot Password, Reset Password)
  // Inspired by /home/sushovan/sushovan/STUDY/Langchain-Langgraph-Notebooks
  // ───────────────────────────────────────────────────────────────────────────
  const tabModalLogin = document.getElementById("modal-tab-login");
  const tabModalSignup = document.getElementById("modal-tab-signup");
  const tabModalForgot = document.getElementById("modal-tab-forgot");
  const formModalLogin = document.getElementById("modal-form-login");
  const formModalSignup = document.getElementById("modal-form-signup");
  const formModalForgot = document.getElementById("modal-form-forgot");
  const formModalReset = document.getElementById("modal-form-reset");
  const modalOAuthSection = document.getElementById("modal-oauth-section");

  function setAuthModalView(view) {
    [formModalLogin, formModalSignup, formModalForgot].forEach((f) => {
      if (f) f.style.display = "none";
    });
    [tabModalLogin, tabModalSignup, tabModalForgot].forEach((t) => {
      if (t) t.classList.remove("is-active");
    });

    if (modalOAuthSection) {
      modalOAuthSection.style.display = (view === "login" || view === "signup") ? "block" : "none";
    }

    if (view === "login") {
      if (formModalLogin) formModalLogin.style.display = "block";
      if (tabModalLogin) tabModalLogin.classList.add("is-active");
    } else if (view === "signup") {
      if (formModalSignup) formModalSignup.style.display = "block";
      if (tabModalSignup) tabModalSignup.classList.add("is-active");
    } else if (view === "forgot") {
      if (formModalForgot) formModalForgot.style.display = "block";
      if (tabModalForgot) tabModalForgot.classList.add("is-active");
    }
  }

  if (tabModalLogin) tabModalLogin.addEventListener("click", () => setAuthModalView("login"));
  if (tabModalSignup) tabModalSignup.addEventListener("click", () => setAuthModalView("signup"));
  if (tabModalForgot) tabModalForgot.addEventListener("click", () => setAuthModalView("forgot"));

  document.getElementById("btn-modal-forgot-link")?.addEventListener("click", () => {
    const loginEmail = document.getElementById("modal-login-email")?.value?.trim();
    const forgotEmailInput = document.getElementById("modal-forgot-email");
    if (forgotEmailInput && loginEmail) forgotEmailInput.value = loginEmail;
    setAuthModalView("forgot");
  });

  document.getElementById("btn-inpage-forgot-password")?.addEventListener("click", () => {
    const inpageEmail = document.getElementById("auth-username")?.value?.trim();
    const forgotEmailInput = document.getElementById("modal-forgot-email");
    if (forgotEmailInput && inpageEmail) forgotEmailInput.value = inpageEmail;
    openModal("auth-modal");
    setAuthModalView("forgot");
  });

  document.getElementById("btn-already-have-reset-token")?.addEventListener("click", () => {
    closeAllModals();
    openModal("reset-modal");
  });

  document.getElementById("btn-reset-back-to-login")?.addEventListener("click", () => {
    closeAllModals();
    openModal("auth-modal");
    setAuthModalView("login");
  });

  // Modal Sign In form submit
  if (formModalLogin) {
    formModalLogin.addEventListener("submit", async (e) => {
      e.preventDefault();
      const emailOrUsername = document.getElementById("modal-login-email")?.value?.trim();
      const password = document.getElementById("modal-login-password")?.value?.trim();
      const submitBtn = document.getElementById("modal-login-submit");
      if (!emailOrUsername || !password) return;

      if (submitBtn) submitBtn.disabled = true;
      try {
        const res = await apiLogin(emailOrUsername, password);
        token = res.access_token;
        currentUser = res.user;
        isLoggedIn = true;
        recordUserActivity();
        updateAuthUI();
        closeAllModals();
        showToast(`Welcome back, ${currentUser.full_name || currentUser.email}!`, "success");
        if (redirectAfterLogin) {
          const dest = redirectAfterLogin;
          redirectAfterLogin = null;
          navigateToTab(dest, dest.replace("tab-", ""));
        }
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }

  // Modal Sign Up form submit
  if (formModalSignup) {
    formModalSignup.addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = document.getElementById("modal-signup-name")?.value?.trim();
      const email = document.getElementById("modal-signup-email")?.value?.trim();
      const password = document.getElementById("modal-signup-password")?.value?.trim();
      const retypePassword = document.getElementById("modal-signup-retype-password")?.value?.trim();
      const submitBtn = document.getElementById("modal-signup-submit");
      if (!email || !password) return;

      if (password !== retypePassword) {
        showToast("Passwords do not match. Please retype your password.", "error");
        return;
      }

      if (submitBtn) submitBtn.disabled = true;
      try {
        const res = await apiSignup(email, name || "Explorer", password);
        token = res.access_token;
        currentUser = res.user;
        isLoggedIn = true;
        recordUserActivity();
        updateAuthUI();
        closeAllModals();
        showToast("Account created and signed in! Welcome!", "success");
        if (redirectAfterLogin) {
          const dest = redirectAfterLogin;
          redirectAfterLogin = null;
          navigateToTab(dest, dest.replace("tab-", ""));
        }
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }

  let latestGeneratedResetToken = "";

  function applyGeneratedResetToken(resetToken, targetEmail, emailSent = false) {
    latestGeneratedResetToken = resetToken || "";
    const tokenInput = document.getElementById("modal-reset-token");
    const bannerEl = document.getElementById("modal-reset-token-banner");
    const bannerNoteEl = document.getElementById("modal-reset-token-banner-note");
    const subEl = document.getElementById("modal-reset-subtitle");

    const setFieldVal = () => {
      if (tokenInput && latestGeneratedResetToken) {
        tokenInput.value = latestGeneratedResetToken;
        tokenInput.setAttribute("value", latestGeneratedResetToken);
      }
    };
    setFieldVal();
    setTimeout(setFieldVal, 60);
    setTimeout(setFieldVal, 250);

    if (bannerEl) {
      bannerEl.style.display = latestGeneratedResetToken ? "block" : "none";
    }
    if (bannerNoteEl) {
      bannerNoteEl.textContent = emailSent
        ? `Token auto-applied below and sent to ${targetEmail}. Simply enter your new password below.`
        : `Instant in-app token verification is active for ${targetEmail} — no email copy-paste required. Simply enter your new password below.`;
    }
    if (subEl && targetEmail) {
      subEl.textContent = `15-minute cryptographic token generated for ${targetEmail}. Enter your new password below.`;
    }
  }

  document.getElementById("btn-copy-reset-token")?.addEventListener("click", async () => {
    const tokenInput = document.getElementById("modal-reset-token");
    const tok = tokenInput?.value?.trim() || latestGeneratedResetToken;
    if (!tok) return;
    try {
      await navigator.clipboard.writeText(tok);
      showToast("Reset token copied to clipboard.", "success");
    } catch (_) {
      if (tokenInput) {
        tokenInput.select();
        showToast("Token selected — press Ctrl+C to copy.", "info");
      }
    }
  });

  // Modal Forgot Password form submit
  if (formModalForgot) {
    formModalForgot.addEventListener("submit", async (e) => {
      e.preventDefault();
      const email = document.getElementById("modal-forgot-email")?.value?.trim();
      const submitBtn = document.getElementById("modal-forgot-submit");
      if (!email) return;

      if (submitBtn) submitBtn.disabled = true;
      try {
        const res = await apiForgotPassword(email);
        const resetToken = res.reset_token;
        if (!resetToken) {
          showToast(res.message || "Could not generate reset token for this email.", "error");
          return;
        }
        closeAllModals();
        openModal("reset-modal");
        applyGeneratedResetToken(resetToken, res.email || email, Boolean(res.email_sent));
        const newPassInput = document.getElementById("modal-reset-new-password");
        const confirmPassInput = document.getElementById("modal-reset-confirm-password");
        if (newPassInput) {
          newPassInput.value = "";
          setTimeout(() => newPassInput.focus(), 80);
        }
        if (confirmPassInput) confirmPassInput.value = "";
        showToast(res.message || "Reset token generated and auto-applied. Enter your new password.", "success");
      } catch (err) {
        const cleanMsg = (err.message || "Failed to generate reset token.").replace(/^API Error \(\d+\):\s*/i, "");
        showToast(cleanMsg, "error");
      } finally {
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }

  // Modal Reset Password form submit (Step 2)
  if (formModalReset) {
    formModalReset.addEventListener("submit", async (e) => {
      e.preventDefault();
      const tokenInput = document.getElementById("modal-reset-token");
      const newPassInput = document.getElementById("modal-reset-new-password");
      const confirmPassInput = document.getElementById("modal-reset-confirm-password");
      const rToken = tokenInput?.value?.trim() || latestGeneratedResetToken;
      const newPassword = newPassInput?.value?.trim();
      const confirmPassword = confirmPassInput?.value?.trim();
      const submitBtn = document.getElementById("modal-reset-submit");
      if (!rToken) {
        showToast("Please generate a reset token first or paste an existing token.", "error");
        return;
      }
      if (!newPassword) return;

      if (newPassword.length < 8) {
        showToast("New password must be at least 8 characters long.", "error");
        return;
      }
      if (confirmPassInput && confirmPassword !== newPassword) {
        showToast("Passwords do not match. Please retype your new password.", "error");
        return;
      }

      if (submitBtn) submitBtn.disabled = true;
      try {
        const res = await apiResetPassword(rToken, newPassword);
        const forgotEmail = document.getElementById("modal-forgot-email")?.value?.trim();
        latestGeneratedResetToken = "";
        if (tokenInput) {
          tokenInput.value = "";
          tokenInput.removeAttribute("value");
        }
        const bannerEl = document.getElementById("modal-reset-token-banner");
        if (bannerEl) bannerEl.style.display = "none";
        if (newPassInput) newPassInput.value = "";
        if (confirmPassInput) confirmPassInput.value = "";
        closeAllModals();
        openModal("auth-modal");
        setAuthModalView("login");
        const loginEmailInput = document.getElementById("modal-login-email");
        const loginPassInput = document.getElementById("modal-login-password");
        if (loginEmailInput && forgotEmail) loginEmailInput.value = forgotEmail;
        if (loginPassInput) {
          loginPassInput.value = "";
          setTimeout(() => loginPassInput.focus(), 50);
        }
        showToast(res.message || "Password updated successfully! Please sign in.", "success");
      } catch (err) {
        const cleanMsg = (err.message || "Password reset failed.").replace(/^API Error \(\d+\):\s*/i, "");
        showToast(cleanMsg, "error");
      } finally {
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }

  // ───────────────────────────────────────────────────────────────────────────
  // Recent Chats Sidebar & PostgreSQL Checkpoint Manager
  // Inspired by /home/sushovan/sushovan/STUDY/Langchain-Langgraph-Notebooks
  // ───────────────────────────────────────────────────────────────────────────
  let recentSessions = [];
  let pendingDeleteThreadId = null;
  let pendingDeleteAgent = null;

  function loadRecentSessions() {
    try {
      const stored = localStorage.getItem("portfolio_chat_sessions_v2");
      recentSessions = stored ? JSON.parse(stored) : [];
    } catch (_) {
      recentSessions = [];
    }
  }

  function saveRecentSessions() {
    try {
      localStorage.setItem("portfolio_chat_sessions_v2", JSON.stringify(recentSessions));
    } catch (_) {}
    renderAgentChatHistory();
  }

  function renderAgentChatHistory() {
    const currentHpThread = localStorage.getItem("portfolio_hp_thread_id");
    const currentTourThread = localStorage.getItem("portfolio_tour_thread_id");

    const renderAgentList = (containerId, agentKey, currentThread, reloadEvent) => {
      const list = document.getElementById(containerId);
      if (!list) return;

      const sessions = recentSessions.filter((s) => (s.agent || "harry") === agentKey);
      if (sessions.length === 0) {
        list.innerHTML = `<div class="st-history-empty">No recent chats yet.</div>`;
        return;
      }

      list.innerHTML = sessions.map((s) => {
        const isActive = s.threadId === currentThread;
        return `
          <div class="history-item ${isActive ? 'is-active' : ''}" data-thread-id="${escapeHtml(s.threadId)}" data-agent="${escapeHtml(s.agent || agentKey)}">
            <div class="history-item-title" title="${escapeHtml(s.title)}">
              ${escapeHtml(s.title)}
            </div>
            <button type="button" class="history-item-delete" data-delete-thread="${escapeHtml(s.threadId)}" title="Delete conversation">&times;</button>
          </div>
        `;
      }).join("");

      // Bind click handlers to switch sessions
      list.querySelectorAll(".history-item").forEach((item) => {
        item.addEventListener("click", () => {
          const threadId = item.getAttribute("data-thread-id");
          if (!threadId) return;
          window.dispatchEvent(new CustomEvent(reloadEvent, { detail: { threadId } }));
          setTimeout(renderAgentChatHistory, 50);
        });
      });

      // Bind delete button handlers to open delete confirmation modal
      list.querySelectorAll("[data-delete-thread]").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          const threadId = btn.getAttribute("data-delete-thread");
          const session = recentSessions.find((s) => s.threadId === threadId);
          if (!session) return;

          pendingDeleteThreadId = threadId;
          pendingDeleteAgent = session.agent || agentKey;

          const titleEl = document.getElementById("delete-chat-title");
          if (titleEl) {
            titleEl.textContent = `"${session.title}" (#${session.threadId})`;
          }
          openModal("delete-chat-modal");
        });
      });
    };

    renderAgentList("harry-history-list", "harry", currentHpThread, "portfolio:reload_harry_history");
    renderAgentList("tour-history-list", "tour", currentTourThread, "portfolio:reload_tour_history");
  }

  // Delete chat confirmation modal button
  document.getElementById("delete-chat-confirm-btn")?.addEventListener("click", async () => {
    if (!pendingDeleteThreadId) return;

    const threadId = pendingDeleteThreadId;
    const agent = pendingDeleteAgent;
    pendingDeleteThreadId = null;
    pendingDeleteAgent = null;

    closeAllModals();

    try {
      await apiClearChatHistory(threadId);
      recentSessions = recentSessions.filter((s) => s.threadId !== threadId);
      saveRecentSessions();

      // If active thread was deleted, reset chat window
      if (agent === "harry") {
        window.dispatchEvent(new CustomEvent("portfolio:reset_harry_chat"));
      } else if (agent === "tour") {
        window.dispatchEvent(new CustomEvent("portfolio:reset_tour_chat"));
      }

      showToast("Conversation & PostgreSQL checkpoints deleted.", "info");
    } catch (err) {
      // The unauthorized handler already opened the sign-in prompt.
      if (err?.status !== 401) {
        showToast("Error clearing chat history: " + err.message, "error");
      }
    }
  });

  // Dedicated Chat History Sidebar "➕ New" Buttons
  document.getElementById("harry-btn-new-chat-sidebar")?.addEventListener("click", () => {
    window.dispatchEvent(new CustomEvent("portfolio:reset_harry_chat"));
    showToast("New Harry Potter Lore conversation started.", "info");
    renderAgentChatHistory();
  });

  document.getElementById("tour-btn-new-chat-sidebar")?.addEventListener("click", () => {
    window.dispatchEvent(new CustomEvent("portfolio:reset_tour_chat"));
    showToast("New Tour Planner conversation started.", "info");
    renderAgentChatHistory();
  });

  // Listen to chat updates from harry.js and tour.js
  window.addEventListener("portfolio:chat_updated", (e) => {
    const detail = e.detail;
    if (!detail || !detail.threadId) return;

    const existingIdx = recentSessions.findIndex((s) => s.threadId === detail.threadId);
    if (existingIdx >= 0) {
      recentSessions[existingIdx].title = detail.title;
      recentSessions[existingIdx].updatedAt = new Date().toISOString();
      const updated = recentSessions.splice(existingIdx, 1)[0];
      recentSessions.unshift(updated);
    } else {
      recentSessions.unshift({
        id: "sess_" + Date.now(),
        threadId: detail.threadId,
        agent: detail.agent || "harry",
        agentName: detail.agentName || (detail.agent === "tour" ? "Tour" : "Harry"),
        title: detail.title || "New Conversation",
        createdAt: new Date().toISOString(),
      });
    }

    if (recentSessions.length > 20) {
      recentSessions = recentSessions.slice(0, 20);
    }
    saveRecentSessions();
  });

  loadRecentSessions();
  renderAgentChatHistory();
  window.addEventListener("portfolio:thread_switched", renderAgentChatHistory);

  function safeAvatarUrl(raw) {
    if (typeof raw !== "string") return "";
    const cleaned = raw.trim();
    if (!cleaned || cleaned.length > 1024 || /[\s\u0000-\u001f\u007f]/.test(cleaned)) return "";
    try {
      const parsed = new URL(cleaned);
      if (parsed.protocol !== "https:" || !parsed.hostname || parsed.username || parsed.password) {
        return "";
      }
      return cleaned;
    } catch (_) {
      return "";
    }
  }

  function applyAvatar(el, avatarUrl, initials) {
    if (!el) return;
    const safeUrl = safeAvatarUrl(avatarUrl);
    el.textContent = "";
    if (!safeUrl) {
      el.textContent = initials;
      return;
    }
    const img = document.createElement("img");
    img.src = safeUrl;
    img.alt = "";
    img.referrerPolicy = "no-referrer";
    img.className = "st-user-avatar-img";
    img.addEventListener("error", () => {
      el.textContent = initials;
    }, { once: true });
    el.appendChild(img);
  }

  // OAuth Provider Discovery & Button Wiring (non-blocking)
  let oauthProviders = null;
  let oauthProvidersPromise = null;

  function applyOAuthProviderState(state) {
    oauthProviders = state;
    document.querySelectorAll("[data-oauth-provider]").forEach((btn) => {
      const provider = btn.getAttribute("data-oauth-provider");
      const label = provider === "github" ? "GitHub" : "Google";
      const enabled = Boolean(state && state[provider]);
      btn.setAttribute("data-configured", enabled ? "true" : "false");
      btn.classList.toggle("is-unconfigured", !enabled);
      btn.title = enabled
        ? `Continue with ${label}`
        : `${label} login is not configured on this server yet`;
    });
  }

  function ensureOAuthProviders() {
    if (!oauthProvidersPromise) {
      oauthProvidersPromise = apiGetOAuthProviders()
        .then((state) => {
          applyOAuthProviderState(state);
          return state;
        })
        .catch(() => {
          // Allow retry on transient cold-start/network errors instead of latching false.
          oauthProvidersPromise = null;
          return null;
        });
    }
    return oauthProvidersPromise;
  }

  ensureOAuthProviders();

  function getOAuthNextPage() {
    if (redirectAfterLogin) {
      return redirectAfterLogin.replace("tab-", "");
    }
    const current = new URLSearchParams(window.location.search).get("page");
    if (current && current !== "login") {
      return current.toLowerCase();
    }
    return "home";
  }

  document.querySelectorAll("[data-oauth-provider]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const provider = btn.getAttribute("data-oauth-provider");
      const label = provider === "github" ? "GitHub" : "Google";
      const state = oauthProviders || (await ensureOAuthProviders());
      if (!state) {
        showToast(`Could not check ${label} login availability right now. Please try again.`, "error");
        return;
      }
      if (!state[provider]) {
        showToast(`${label} login is not configured on this server yet. Use email & password or set the OAuth environment variables.`, "info");
        return;
      }
      window.location.href = getOAuthLoginURL(provider, getOAuthNextPage());
    });
  });

  // ───────────────────────────────────────────────────────────────────────────
  // Reactive Authentication State UI Updater
  // ───────────────────────────────────────────────────────────────────────────
  function updateAuthUI() {
    const topUserArea = document.getElementById("top-user-area");
    const loggedInContainer = document.getElementById("auth-logged-in-container");
    const demoBanner = document.getElementById("auth-demo-banner");
    const loginContainer = document.getElementById("auth-login-container");
    const signupContainer = document.getElementById("auth-signup-container");
    const tabOAuthSection = document.getElementById("tab-oauth-section");
    const userNameEl = document.getElementById("logged-in-name");
    const userEmailEl = document.getElementById("logged-in-email");
    const userRoleEl = document.getElementById("logged-in-role");
    const userAvatarEl = document.getElementById("logged-in-avatar");

    if (isLoggedIn && currentUser) {
      window.dispatchEvent(new CustomEvent("portfolio:load_stock_catalog"));
      const userLabel = currentUser.full_name || currentUser.email || "User";
      const initials = (currentUser.full_name || currentUser.username || currentUser.email || "U")
        .trim()
        .split(/\s+/)
        .map((p) => p[0])
        .slice(0, 2)
        .join("")
        .toUpperCase();
      const role = currentUser.role || "user";
      const isAdmin = role === "admin" || currentUser.is_superuser;

      // 1. Update Top Global Header
      if (topUserArea) {
        topUserArea.innerHTML = `
          <div class="st-user-pill" id="top-user-pill-btn" title="Click to view profile & account details" style="cursor: pointer;">
            <span class="st-user-avatar" id="top-user-avatar"></span>
            <span>${escapeHtml(userLabel)}</span>
            <span class="st-role-badge ${isAdmin ? 'st-role-admin' : 'st-role-user'}">${escapeHtml(role)}</span>
          </div>
          <button class="st-session-btn" id="top-btn-logout" type="button" title="Sign Out">Sign Out</button>
        `;
        applyAvatar(document.getElementById("top-user-avatar"), currentUser.avatar_url, initials);
        document.getElementById("top-btn-logout")?.addEventListener("click", (e) => {
          e.stopPropagation();
          e.preventDefault();
          handleLogout(e);
        });
        document.getElementById("top-user-pill-btn")?.addEventListener("click", (e) => {
          e.stopPropagation();
          openModal("auth-modal");
          setAuthModalView("login");
        });
      }

      // 2. Update Left Sidebar Auth Section
      if (authContainer) {
        authContainer.innerHTML = `
          <div class="st-sidebar-user-card" id="sidebar-user-card-btn" style="cursor: pointer;">
            <div class="st-sidebar-user-header">
              <div class="st-user-avatar" id="sidebar-user-avatar"></div>
              <div class="st-sidebar-user-details">
                <div class="st-sidebar-user-name" title="${escapeHtml(userLabel)}">${escapeHtml(userLabel)}</div>
                <div class="st-sidebar-user-email" title="${escapeHtml(currentUser.email)}">${escapeHtml(currentUser.email)}</div>
              </div>
              <span class="st-role-badge ${isAdmin ? 'st-role-admin' : 'st-role-user'}">${escapeHtml(role)}</span>
            </div>
            <button class="st-auth-btn" id="btn-logout" type="button" style="width: 100%; justify-content: center; font-size: 0.82rem; margin-top: 4px;">Log Out</button>
          </div>
        `;
        applyAvatar(document.getElementById("sidebar-user-avatar"), currentUser.avatar_url, initials);
        document.getElementById("btn-logout")?.addEventListener("click", (e) => {
          e.stopPropagation();
          e.preventDefault();
          handleLogout(e);
        });
        document.getElementById("sidebar-user-card-btn")?.addEventListener("click", (e) => {
          if (e.target && (e.target.id === "btn-logout" || e.target.closest("#btn-logout"))) {
            return;
          }
          openModal("auth-modal");
          setAuthModalView("login");
        });
      }

      // 3. Update Login Tab
      if (loggedInContainer) loggedInContainer.style.display = "block";
      if (demoBanner) demoBanner.style.display = "none";
      if (tabOAuthSection) tabOAuthSection.style.display = "none";
      if (loginContainer) loginContainer.style.display = "none";
      if (signupContainer) signupContainer.style.display = "none";
      if (userNameEl) userNameEl.textContent = userLabel;
      if (userEmailEl) userEmailEl.textContent = currentUser.email;
      applyAvatar(userAvatarEl, currentUser.avatar_url, initials);
      if (userRoleEl) {
        userRoleEl.textContent = role.toUpperCase();
        userRoleEl.className = `st-role-badge ${isAdmin ? 'st-role-admin' : 'st-role-user'}`;
      }

    } else {
      // 1. Update Top Global Header
      if (topUserArea) {
        topUserArea.innerHTML = `
          <button class="st-session-btn" id="top-btn-login">Sign In</button>
          <button class="st-session-btn" id="top-btn-signup" style="background: var(--st-primary); color: white; border-color: var(--st-primary); font-weight: 600;">Register</button>
        `;
        document.getElementById("top-btn-login")?.addEventListener("click", () => {
          openModal("auth-modal");
          setAuthModalView("login");
        });
        document.getElementById("top-btn-signup")?.addEventListener("click", () => {
          openModal("auth-modal");
          setAuthModalView("signup");
        });
      }

      // 2. Update Left Sidebar Auth Section
      if (authContainer) {
        authContainer.innerHTML = `
          <button class="st-auth-btn" id="btn-login" style="flex: 1;">Login</button>
          <button class="st-auth-btn" id="btn-signup" style="flex: 1; background: var(--st-primary); color: white; border-color: var(--st-primary); font-weight: 600;">Signup</button>
        `;
        document.getElementById("btn-login")?.addEventListener("click", () => {
          openModal("auth-modal");
          setAuthModalView("login");
        });
        document.getElementById("btn-signup")?.addEventListener("click", () => {
          openModal("auth-modal");
          setAuthModalView("signup");
        });
      }

      // 3. Update Login Tab
      if (loggedInContainer) loggedInContainer.style.display = "none";
      if (demoBanner) demoBanner.style.display = "none";
      if (tabOAuthSection) tabOAuthSection.style.display = "block";
      if (loginContainer) loginContainer.style.display = "block";
      if (signupContainer) signupContainer.style.display = "none";
    }
  }

  // Bind static Login Tab buttons once (prevents duplicate listener stacking)
  document.getElementById("btn-profile-logout")?.addEventListener("click", (e) => {
    e.stopPropagation();
    e.preventDefault();
    closeAllModals();
    handleLogout(e);
  });

  document.getElementById("btn-go-agents")?.addEventListener("click", () => {
    navigateToTab("tab-harry", "harry");
  });

  function setInPageAuthView(mode) {
    const loginContainer = document.getElementById("auth-login-container");
    const signupContainer = document.getElementById("auth-signup-container");
    const btnShowLogin = document.getElementById("tab-btn-show-login");
    const btnShowSignup = document.getElementById("tab-btn-show-signup");
    if (mode === "signup") {
      if (loginContainer) loginContainer.style.display = "none";
      if (signupContainer) signupContainer.style.display = "block";
      btnShowLogin?.classList.remove("active");
      btnShowSignup?.classList.add("active");
    } else {
      if (loginContainer) loginContainer.style.display = "block";
      if (signupContainer) signupContainer.style.display = "none";
      btnShowLogin?.classList.add("active");
      btnShowSignup?.classList.remove("active");
    }
  }

  document.getElementById("tab-btn-show-login")?.addEventListener("click", () => setInPageAuthView("login"));
  document.getElementById("tab-btn-show-signup")?.addEventListener("click", () => setInPageAuthView("signup"));
  document.getElementById("btn-switch-to-signup")?.addEventListener("click", () => setInPageAuthView("signup"));
  document.getElementById("btn-switch-to-login")?.addEventListener("click", () => setInPageAuthView("login"));

  async function handleLogout(e, reason = "Logged out.") {
    if (e) {
      if (typeof e.preventDefault === "function") e.preventDefault();
      if (typeof e.stopPropagation === "function") e.stopPropagation();
    }
    // 1. Immediately wipe local auth state
    clearAuthToken();
    clearAuthUser();
    try {
      localStorage.removeItem("portfolio_last_activity");
    } catch (_) {}
    token = null;
    currentUser = null;
    isLoggedIn = false;
    closeAllModals();
    updateAuthUI();
    showToast(reason, "info");
    navigateToTab("tab-home", "boom");

    // 2. Revoke backend JWT token in background
    try {
      await apiLogout();
    } catch (_) {}
  }

  // Handle in-page tab-login form submission
  const loginForm = document.getElementById("auth-login-form");
  const authFeedback = document.getElementById("auth-msg-feedback");
  if (loginForm) {
    loginForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const u = document.getElementById("auth-username")?.value?.trim();
      const p = document.getElementById("auth-password")?.value?.trim();
      const submitBtn = document.getElementById("auth-login-submit-btn");

      if (!u || !p) return;
      if (submitBtn) submitBtn.disabled = true;

      try {
        const res = await apiLogin(u, p);
        token = res.access_token;
        currentUser = res.user;
        isLoggedIn = true;
        recordUserActivity();
        updateAuthUI();
        showToast(`Welcome back, ${res.user.full_name || res.user.email}!`, "success");
        setTimeout(() => {
          const dest = redirectAfterLogin || "tab-harry";
          redirectAfterLogin = null;
          navigateToTab(dest, dest.replace("tab-", ""));
        }, 600);
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }

  // Handle in-page tab-login signup form submission
  const signupForm = document.getElementById("auth-signup-form");
  if (signupForm) {
    signupForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const fullname = document.getElementById("signup-fullname")?.value?.trim();
      const email = document.getElementById("signup-email")?.value?.trim();
      const password = document.getElementById("signup-password")?.value?.trim();
      const retypePassword = document.getElementById("signup-retype-password")?.value?.trim();
      const submitBtn = document.getElementById("auth-signup-submit-btn");

      if (!email || !password) return;

      if (password !== retypePassword) {
        showToast("Passwords do not match. Please retype your password.", "error");
        return;
      }
      if (submitBtn) submitBtn.disabled = true;

      try {
        const res = await apiSignup(email, fullname || "AI Explorer", password);
        token = res.access_token;
        currentUser = res.user;
        isLoggedIn = true;
        recordUserActivity();
        updateAuthUI();
        showToast(`Account registered and authenticated! Welcome!`, "success");
        setTimeout(() => {
          const dest = redirectAfterLogin || "tab-harry";
          redirectAfterLogin = null;
          navigateToTab(dest, dest.replace("tab-", ""));
        }, 600);
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }

  // Handle URL query parameter (?page=...) and OAuth redirect handoff cleanly
  const tabMap = {
    Home: { id: "tab-home", img: "boom" },
    home: { id: "tab-home", img: "boom" },
    stockscreener: { id: "tab-stock", img: "stock" },
    stock: { id: "tab-stock", img: "stock" },
    newsqa: { id: "tab-harry", img: "harry" },
    harry: { id: "tab-harry", img: "harry" },
    tourAgent: { id: "tab-tour", img: "tour" },
    tour: { id: "tab-tour", img: "tour" },
    voiceAgent: { id: "tab-voice", img: "voice" },
    voice: { id: "tab-voice", img: "voice" },
    yolologo: { id: "tab-yolo", img: "yolo" },
    yolo: { id: "tab-yolo", img: "yolo" },
    image_classifer: { id: "tab-classifier", img: "classifier" },
    classifier: { id: "tab-classifier", img: "classifier" },
    clusterplay: { id: "tab-cluster", img: "cluster" },
    cluster: { id: "tab-cluster", img: "cluster" },
    Social: { id: "tab-social", img: "boom" },
    social: { id: "tab-social", img: "boom" },
    login: { id: "tab-login", img: "boom" },
  };

  function applyInitialPageNavigation(targetPage) {
    if (targetPage && tabMap[targetPage]) {
      navigateToTab(tabMap[targetPage].id, tabMap[targetPage].img);
    }
  }

  if (oauthStatusParam === "success") {
    apiBootstrapOAuthSession()
      .then((res) => {
        token = res.access_token;
        currentUser = res.user;
        isLoggedIn = true;
        recordUserActivity();
        updateAuthUI();
        closeAllModals();
        showToast(`Welcome, ${currentUser.full_name || currentUser.email}!`, "success");
        const dest = initialPageParam && initialPageParam !== "login" ? initialPageParam : "home";
        applyInitialPageNavigation(dest);
      })
      .catch((err) => {
        console.error("OAuth session bootstrap failed:", err);
        isLoggedIn = false;
        updateAuthUI();
        openModal("auth-modal");
        setAuthModalView("login");
        showToast("Could not finish sign-in. Please allow cookies and try again.", "error");
      });
  } else if (oauthStatusParam === "error") {
    const safeMsg = Object.hasOwn(OAUTH_ERROR_MESSAGES, oauthReasonParam || "")
      ? OAUTH_ERROR_MESSAGES[oauthReasonParam]
      : OAUTH_ERROR_MESSAGES.provider_error;
    openModal("auth-modal");
    setAuthModalView("login");
    showToast(safeMsg, "error");
  } else {
    applyInitialPageNavigation(initialPageParam);
  }

  // Internal tab link handler
  document.querySelectorAll("[data-tab-link]").forEach((link) => {
    link.addEventListener("click", (e) => {
      e.preventDefault();
      const target = link.getAttribute("data-tab-link");
      const imgKey = target.replace("tab-", "");
      navigateToTab(target, imgKey);
    });
  });

  // Initialize sub-controllers
  initTourAgent();
  initVoiceAgent();
  initHarryScholar();
  initStockScreener();
  initYoloLogo();
  initImageClassifier();
  initClusterSandbox();
  initArchModal();
  initSidebarCollapse();
  loadGitHubStats();
});

function initSidebarCollapse() {
  const sidebar = document.querySelector(".st-sidebar");
  const main = document.querySelector(".st-main");
  const collapseBtn = document.getElementById("sidebar-collapse-btn");
  const expandBtn = document.getElementById("sidebar-expand-btn");
  const overlay = document.getElementById("sidebar-overlay");

  if (!sidebar) return;

  function setSidebarState(collapsed) {
    if (collapsed) {
      sidebar.classList.add("collapsed");
      if (main) main.classList.add("sidebar-collapsed");
      if (expandBtn) expandBtn.classList.add("visible");
      localStorage.setItem("st_sidebar_collapsed", "true");
    } else {
      sidebar.classList.remove("collapsed");
      if (main) main.classList.remove("sidebar-collapsed");
      if (expandBtn) expandBtn.classList.remove("visible");
      localStorage.setItem("st_sidebar_collapsed", "false");
    }
  }

  // Restore saved state from localStorage (or auto-collapse on narrow mobile screens)
  const savedState = localStorage.getItem("st_sidebar_collapsed");
  if (savedState === "true") {
    setSidebarState(true);
  } else if (savedState === null && window.innerWidth < 768) {
    setSidebarState(true);
  } else {
    setSidebarState(false);
  }

  if (collapseBtn) {
    collapseBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      setSidebarState(true);
    });
  }

  if (expandBtn) {
    expandBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      setSidebarState(false);
    });
  }

  if (overlay) {
    overlay.addEventListener("click", () => {
      setSidebarState(true);
    });
  }

  // On mobile screens, auto-close the drawer when navigating
  const navButtons = document.querySelectorAll(".st-nav-btn");
  navButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      if (window.innerWidth < 768) {
        setSidebarState(true);
      }
    });
  });

  // Support hotkey: Ctrl + B or Cmd + B to toggle sidebar
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "b") {
      e.preventDefault();
      const isCollapsed = sidebar.classList.contains("collapsed");
      setSidebarState(!isCollapsed);
    }
  });
}

async function loadGitHubStats() {
  const reposEl = document.getElementById("gh-stats-repos");
  const followersEl = document.getElementById("gh-stats-followers");
  try {
    const data = await fetchAPI("/portfolio/github");
    if (data && data.public_repos > 0) {
      if (reposEl) reposEl.innerHTML = `<strong>Public Repos:</strong> ${Number(data.public_repos)}`;
      if (followersEl) followersEl.innerHTML = `<strong>Followers:</strong> ${Number(data.followers)} • <strong>Following:</strong> ${Number(data.following)}`;
      return;
    }
  } catch (_) {}
  try {
    const res = await fetch("https://api.github.com/users/ambideXtrous9");
    if (res.ok) {
      const data = await res.json();
      if (reposEl) reposEl.innerHTML = `<strong>Public Repos:</strong> ${Number(data.public_repos)}`;
      if (followersEl) followersEl.innerHTML = `<strong>Followers:</strong> ${Number(data.followers)} • <strong>Following:</strong> ${Number(data.following)}`;
      return;
    }
  } catch (_) {}
  if (reposEl) reposEl.innerHTML = "<strong>Public Repos:</strong> — (GitHub API unavailable)";
  if (followersEl) followersEl.innerHTML = "<strong>Followers:</strong> —";
}

// ── Agentic Architecture Visualizer Pop-up Controller ─────────────────────────
const ARCH_DATA = {
  harry: {
    title: "Harry Potter X Indian Mythology Lore Scholar",
    badge: "Pinecone RAG + Groq Llama-3.3-70B",
    protocol: "FastAPI Server-Sent Events (SSE) & Native Full-Duplex WebSocket",
    svg: `<svg viewBox="0 0 860 220" width="100%" height="100%" xmlns="http://www.w3.org/2000/svg" style="display: block; max-height: 240px;">
      <defs>
        <linearGradient id="gradHPUser" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#FDFCFB"/><stop offset="100%" stop-color="#F6F3EE"/></linearGradient>
        <linearGradient id="gradHPRoute" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#FDF6F4"/><stop offset="100%" stop-color="#F8ECE7"/></linearGradient>
        <linearGradient id="gradHPPine" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#F3F6F4"/><stop offset="100%" stop-color="#E4ECE6"/></linearGradient>
        <linearGradient id="gradHPEpic" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#FDFCFB"/><stop offset="100%" stop-color="#F6F3EE"/></linearGradient>
        <linearGradient id="gradHPGroq" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#FDF6F4"/><stop offset="100%" stop-color="#F8ECE7"/></linearGradient>
        <linearGradient id="gradHPOut" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#F0FDF4"/><stop offset="100%" stop-color="#DCFCE7"/></linearGradient>
        <marker id="arrowHP" viewBox="0 0 10 10" refX="6" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 8 5 L 0 9 z" fill="#C8684D"/></marker>
        <marker id="arrowHPGreen" viewBox="0 0 10 10" refX="6" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 8 5 L 0 9 z" fill="#4F7560"/></marker>
        <filter id="shadowHP" x="-5%" y="-5%" width="115%" height="115%"><feDropShadow dx="0" dy="2" stdDeviation="3" flood-opacity="0.08"/></filter>
      </defs>
      <path d="M 135 110 L 175 110" stroke="#C8684D" stroke-width="2" marker-end="url(#arrowHP)"/>
      <path d="M 295 95 C 320 95, 320 50, 345 50" stroke="#C8684D" stroke-width="2" fill="none" marker-end="url(#arrowHP)"/>
      <path d="M 295 125 C 320 125, 320 170, 345 170" stroke="#C8684D" stroke-width="2" fill="none" marker-end="url(#arrowHP)"/>
      <path d="M 505 50 C 530 50, 530 95, 555 95" stroke="#C8684D" stroke-width="2" fill="none" marker-end="url(#arrowHP)"/>
      <path d="M 505 170 C 530 170, 530 125, 555 125" stroke="#C8684D" stroke-width="2" fill="none" marker-end="url(#arrowHP)"/>
      <path d="M 695 110 L 735 110" stroke="#4F7560" stroke-width="2" marker-end="url(#arrowHPGreen)"/>
      <g filter="url(#shadowHP)">
        <rect x="15" y="75" width="120" height="70" rx="10" fill="url(#gradHPUser)" stroke="#C8684D" stroke-width="1.5"/>
        <text x="75" y="102" font-size="12" font-weight="700" fill="#23201B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">User Query</text>
        <text x="75" y="119" font-size="9.5" fill="#C8684D" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Lore / Comparison</text>
        <text x="75" y="133" font-size="9" fill="#6B7280" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Natural Language</text>
      </g>
      <g filter="url(#shadowHP)">
        <rect x="175" y="75" width="120" height="70" rx="10" fill="url(#gradHPRoute)" stroke="#8E8270" stroke-width="1.5"/>
        <text x="235" y="102" font-size="12" font-weight="700" fill="#23201B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Intent &amp; Router</text>
        <text x="235" y="119" font-size="9.5" fill="#B2543B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Named Entities</text>
        <text x="235" y="133" font-size="9" fill="#6B7280" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Dual-Domain Split</text>
      </g>
      <g filter="url(#shadowHP)">
        <rect x="345" y="15" width="160" height="70" rx="10" fill="url(#gradHPPine)" stroke="#4F7560" stroke-width="1.5"/>
        <text x="425" y="42" font-size="12" font-weight="700" fill="#2D4739" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Pinecone Vector DB</text>
        <text x="425" y="59" font-size="9.5" fill="#4F7560" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Index: hpvdb-openai</text>
        <text x="425" y="73" font-size="9" fill="#6B7280" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Top-K MCP Similarity</text>
      </g>
      <g filter="url(#shadowHP)">
        <rect x="345" y="135" width="160" height="70" rx="10" fill="url(#gradHPEpic)" stroke="#F59E0B" stroke-width="1.5"/>
        <text x="425" y="162" font-size="12" font-weight="700" fill="#78350F" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Indian Epics KB</text>
        <text x="425" y="179" font-size="9.5" fill="#D97706" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Ramayana / Mahabharata</text>
        <text x="425" y="193" font-size="9" fill="#6B7280" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Astras, Karma &amp; Dharma</text>
      </g>
      <g filter="url(#shadowHP)">
        <rect x="555" y="75" width="140" height="70" rx="10" fill="url(#gradHPGroq)" stroke="#EF4444" stroke-width="1.5"/>
        <text x="625" y="102" font-size="12" font-weight="700" fill="#7F1D1D" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Groq LLM Engine</text>
        <text x="625" y="119" font-size="9.5" fill="#DC2626" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Llama-3.3-70B Versatile</text>
        <text x="625" y="133" font-size="9" fill="#6B7280" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Foil &amp; Mythos Synthesis</text>
      </g>
      <g filter="url(#shadowHP)">
        <rect x="735" y="75" width="110" height="70" rx="10" fill="url(#gradHPOut)" stroke="#4F7560" stroke-width="1.5"/>
        <text x="790" y="102" font-size="12" font-weight="700" fill="#2D4739" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Stream Egress</text>
        <text x="790" y="119" font-size="9.5" fill="#4F7560" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">SSE / WebSocket</text>
        <text x="790" y="133" font-size="9" fill="#6B7280" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Live Markdown</text>
      </g>
    </svg>`,
    steps: [
      {
        title: "1. Natural Query Ingestion",
        desc: "Captures user inquiries contrasting Western wizarding canon with Indian Vedic mythology (e.g. Ron vs Lakshmana, Horcrux vs Samsara, Brahmastra vs Avada Kedavra).",
      },
      {
        title: "2. Pinecone Vector Retrieval",
        desc: "Performs real-time cosine vector retrieval against the <code>hpvdb-openai</code> Pinecone index via MCP tools, isolating canonical book quotes.",
      },
      {
        title: "3. Dual-Domain Vedic Lore Base",
        desc: "Cross-references Ramayana, Mahabharata, Upanishadic philosophy, celestial Astras, and moral Dharma treatises for theological parity.",
      },
      {
        title: "4. Groq Llama-3.3-70B Synthesis",
        desc: "High-throughput reasoning engine conducts deep narrative foil comparisons, virtue ethics alignment, and structural critique.",
      },
      {
        title: "5. PostgreSQL State Checkpointing & History",
        desc: "Persists multi-agent graph state with <code>AsyncPostgresSaver</code> and records conversational threads with <code>PostgresChatMessageHistory</code> for durable cross-session continuity.",
      },
      {
        title: "6. Real-Time Token Streaming",
        desc: "Streams formatted markdown directly into the chat interface with character tags, philosophical footnotes, and interactive query suggestions.",
      },
    ],
  },
  tour: {
    title: "7-Agent Fail-Closed Tour Swarm Architecture",
    badge: "LangGraph + Real-Data Critic + Neon AsyncPostgresSaver",
    protocol: "POST /api/tour/stream (SSE) + Inline Clarify + Grounded Synthesis",
    svg: `<svg viewBox="0 0 920 285" width="100%" height="100%" xmlns="http://www.w3.org/2000/svg" style="display: block; max-height: 285px;">
      <defs>
        <linearGradient id="gradTRPrompt" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#FDFCFB"/><stop offset="100%" stop-color="#F6F3EE"/></linearGradient>
        <linearGradient id="gradTRTriage" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#FDF6F4"/><stop offset="100%" stop-color="#F8ECE7"/></linearGradient>
        <linearGradient id="gradTRBnb" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#FFF1F0"/><stop offset="100%" stop-color="#FDE4E1"/></linearGradient>
        <linearGradient id="gradTRMeteo" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#F3F6F4"/><stop offset="100%" stop-color="#E4ECE6"/></linearGradient>
        <linearGradient id="gradTRWeb" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#FCF7EE"/><stop offset="100%" stop-color="#F7ECDA"/></linearGradient>
        <linearGradient id="gradTRCritic" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#EEF4F0"/><stop offset="100%" stop-color="#DCE8DF"/></linearGradient>
        <marker id="arrowTR" viewBox="0 0 10 10" refX="6" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 8 5 L 0 9 z" fill="#C8684D"/></marker>
        <marker id="arrowTRGreen" viewBox="0 0 10 10" refX="6" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 8 5 L 0 9 z" fill="#4F7560"/></marker>
        <marker id="arrowTRMuted" viewBox="0 0 10 10" refX="6" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse"><path d="M 0 1 L 8 5 L 0 9 z" fill="#8E8270"/></marker>
        <filter id="shadowTR" x="-5%" y="-5%" width="115%" height="115%"><feDropShadow dx="0" dy="2" stdDeviation="3" flood-opacity="0.08"/></filter>
      </defs>
      <!-- Forward edges -->
      <path d="M 118 112 L 146 112" stroke="#C8684D" stroke-width="1.8" marker-end="url(#arrowTR)"/>
      <!-- Triage -> Inline Clarify -->
      <path d="M 206 146 L 206 198" stroke="#C8684D" stroke-width="1.6" stroke-dasharray="4,3" marker-end="url(#arrowTR)"/>
      <!-- Triage -> 4 Parallel Specialists -->
      <path d="M 266 96 C 284 96, 284 36, 304 36" stroke="#C8684D" stroke-width="1.7" fill="none" marker-end="url(#arrowTR)"/>
      <path d="M 266 108 C 284 108, 284 86, 304 86" stroke="#C8684D" stroke-width="1.7" fill="none" marker-end="url(#arrowTR)"/>
      <path d="M 266 118 C 284 118, 284 136, 304 136" stroke="#C8684D" stroke-width="1.7" fill="none" marker-end="url(#arrowTR)"/>
      <path d="M 266 130 C 284 130, 284 186, 304 186" stroke="#C8684D" stroke-width="1.7" fill="none" marker-end="url(#arrowTR)"/>
      <!-- 4 Specialists -> Fail-Closed Planner -->
      <path d="M 468 36 C 488 36, 488 96, 508 96" stroke="#C8684D" stroke-width="1.7" fill="none" marker-end="url(#arrowTR)"/>
      <path d="M 468 86 C 488 86, 488 106, 508 106" stroke="#C8684D" stroke-width="1.7" fill="none" marker-end="url(#arrowTR)"/>
      <path d="M 468 136 C 488 136, 488 118, 508 118" stroke="#C8684D" stroke-width="1.7" fill="none" marker-end="url(#arrowTR)"/>
      <path d="M 468 186 C 488 186, 488 128, 508 128" stroke="#C8684D" stroke-width="1.7" fill="none" marker-end="url(#arrowTR)"/>
      <!-- Planner -> Critic -> Dashboard -->
      <path d="M 632 112 L 656 112" stroke="#4F7560" stroke-width="1.8" marker-end="url(#arrowTRGreen)"/>
      <path d="M 780 112 L 804 112" stroke="#4F7560" stroke-width="1.8" marker-end="url(#arrowTRGreen)"/>
      <!-- Fail-closed branches -> Failure Card -->
      <path d="M 570 146 L 570 218 L 652 218" stroke="#C8684D" stroke-width="1.5" stroke-dasharray="4,3" fill="none" marker-end="url(#arrowTR)"/>
      <path d="M 718 146 L 718 196" stroke="#C8684D" stroke-width="1.5" stroke-dasharray="4,3" fill="none" marker-end="url(#arrowTR)"/>
      <!-- Checkpoint persistence line -->
      <path d="M 858 146 L 858 262 L 206 262 L 206 250" stroke="#8E8270" stroke-width="1.4" stroke-dasharray="4,3" fill="none" marker-end="url(#arrowTRMuted)"/>
      <text x="530" y="274" font-size="9" font-weight="600" fill="#6F6556" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Neon AsyncPostgresSaver Snapshot Checkpointer · Per-thread IDOR (404) · Refine Reuses Evidence</text>

      <!-- Nodes -->
      <g filter="url(#shadowTR)">
        <rect x="12" y="78" width="106" height="68" rx="10" fill="url(#gradTRPrompt)" stroke="#C8684D" stroke-width="1.5"/>
        <text x="65" y="102" font-size="11" font-weight="700" fill="#23201B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">User Query</text>
        <text x="65" y="118" font-size="8.8" fill="#B2543B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">POST /tour/stream</text>
        <text x="65" y="131" font-size="8.3" fill="#6F6556" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">SSE + REST fallback</text>
      </g>
      <g filter="url(#shadowTR)">
        <rect x="148" y="78" width="118" height="68" rx="10" fill="url(#gradTRTriage)" stroke="#8E8270" stroke-width="1.5"/>
        <text x="207" y="101" font-size="11" font-weight="700" fill="#23201B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">1. Triage Agent</text>
        <text x="207" y="117" font-size="8.6" fill="#B2543B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Groq + Regex Fallback</text>
        <text x="207" y="130" font-size="8.2" fill="#6F6556" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">new_trip / refine</text>
      </g>
      <g filter="url(#shadowTR)">
        <rect x="136" y="200" width="140" height="46" rx="9" fill="#FAF8F5" stroke="#C8684D" stroke-width="1.4" stroke-dasharray="4,2"/>
        <text x="206" y="219" font-size="10" font-weight="700" fill="#23201B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Inline Clarify Card</text>
        <text x="206" y="233" font-size="8.1" fill="#6F6556" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Pick or Skip &amp; defaults</text>
      </g>

      <!-- 4 Parallel Specialists -->
      <g filter="url(#shadowTR)">
        <rect x="306" y="14" width="162" height="42" rx="8" fill="url(#gradTRMeteo)" stroke="#4F7560" stroke-width="1.4"/>
        <text x="387" y="31" font-size="10" font-weight="700" fill="#2D4739" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">2. Weather &amp; Climate</text>
        <text x="387" y="45" font-size="7.4" fill="#4F7560" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">WeatherAPI → Open-Meteo → Nominatim</text>
      </g>
      <g filter="url(#shadowTR)">
        <rect x="306" y="64" width="162" height="42" rx="8" fill="url(#gradTRBnb)" stroke="#C8684D" stroke-width="1.4"/>
        <text x="387" y="81" font-size="10" font-weight="700" fill="#7D2A23" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">3. Stays (Airbnb + Hotels)</text>
        <text x="387" y="95" font-size="8.2" fill="#9A342B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">MCP / Dual Tavily → Wikivoyage</text>
      </g>
      <g filter="url(#shadowTR)">
        <rect x="306" y="114" width="162" height="42" rx="8" fill="url(#gradTRWeb)" stroke="#C27B23" stroke-width="1.4"/>
        <text x="387" y="131" font-size="10" font-weight="700" fill="#78350F" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">4. Experiences &amp; Dining</text>
        <text x="387" y="145" font-size="8.2" fill="#9A6017" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Dual Tavily → Wikivoyage / Wiki</text>
      </g>
      <g filter="url(#shadowTR)">
        <rect x="306" y="164" width="162" height="42" rx="8" fill="url(#gradTRPrompt)" stroke="#8E8270" stroke-width="1.4"/>
        <text x="387" y="181" font-size="10" font-weight="700" fill="#23201B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">5. Transit &amp; Cost Guide</text>
        <text x="387" y="195" font-size="8.2" fill="#6F6556" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Sourced Daily Costs + Frankfurter FX</text>
      </g>

      <g filter="url(#shadowTR)">
        <rect x="510" y="78" width="122" height="68" rx="10" fill="url(#gradTRTriage)" stroke="#C8684D" stroke-width="1.5"/>
        <text x="571" y="101" font-size="10.8" font-weight="700" fill="#23201B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">6. Planner</text>
        <text x="571" y="116" font-size="8.5" fill="#B2543B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Fail-Closed Synthesis</text>
        <text x="571" y="129" font-size="8" fill="#6F6556" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">&lt;untrusted_evidence&gt;</text>
      </g>
      <g filter="url(#shadowTR)">
        <rect x="658" y="78" width="122" height="68" rx="10" fill="url(#gradTRCritic)" stroke="#4F7560" stroke-width="1.5"/>
        <text x="719" y="101" font-size="10.8" font-weight="700" fill="#2D4739" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">7. Critic Audit</text>
        <text x="719" y="116" font-size="8.5" fill="#4F7560" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">URL &amp; Price Binding</text>
        <text x="719" y="129" font-size="8" fill="#6F6556" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Rain Swap + Grounding</text>
      </g>
      <g filter="url(#shadowTR)">
        <rect x="654" y="198" width="128" height="44" rx="9" fill="#FDF2F0" stroke="#C8684D" stroke-width="1.4"/>
        <text x="718" y="216" font-size="9.8" font-weight="700" fill="#7D2A23" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Honest Failure Card</text>
        <text x="718" y="230" font-size="8" fill="#9A342B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Raw sources + Retry</text>
      </g>
      <g filter="url(#shadowTR)">
        <rect x="806" y="78" width="102" height="68" rx="10" fill="url(#gradTRPrompt)" stroke="#23201B" stroke-width="1.5"/>
        <text x="857" y="101" font-size="10.5" font-weight="700" fill="#23201B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Trip UI</text>
        <text x="857" y="116" font-size="8.3" fill="#4F7560" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Stays + Day Tabs</text>
        <text x="857" y="129" font-size="8" fill="#6F6556" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Trace + .md Export</text>
      </g>
    </svg>`,
    steps: [
      {
        title: "1. Concierge Triage & Inline Clarification",
        desc: "Extracts structured trip constraints via Groq (with regex fallback). When destination or key preferences are unclear, pauses cleanly with an inline clarification card and a <em>Skip &amp; use smart defaults</em> option; on follow-up edits, refreshes only impacted specialists (or all 4 on destination switch).",
      },
      {
        title: "2. Weather & Climate Specialist",
        desc: "Disambiguates tricky destinations (e.g., Goa → Panaji, Manali → Himachal, Bali → Denpasar) via canonical map, Open-Meteo (<code>count=10</code>), and Nominatim fallback; prefers WeatherAPI when configured and honestly discloses past dates or trips beyond the 14-day forecast window.",
      },
      {
        title: "3. Stays Specialist (Multi-Base Airbnb + Hotels)",
        desc: "Detects multi-city/regional overnight hubs (e.g., Zurich → Interlaken → Lucerne or North Goa → South Goa) and runs concurrent domain-targeted <strong>Airbnb</strong> and <strong>Hotel / OTA</strong> searches per hub (or Airbnb MCP locally when <code>npx</code> is available), falling back to Wikivoyage guide-only notes.",
      },
      {
        title: "4. Experiences & Dining Specialist",
        desc: "Runs concurrent Tavily attraction and dining searches with dietary/interest steering (spam domains excluded), falling back to Wikivoyage/Wikipedia extracts when search is unavailable.",
      },
      {
        title: "5. Transit Legs & Sourced Cost Guide",
        desc: "Fetches inter-base transfer routes (train/bus/travel time between overnight hubs) plus verbatim daily cost mentions and concurrent Frankfurter ECB FX conversion under a 4s cap — never LLM-invented budget numbers.",
      },
      {
        title: "6. Fail-Closed Synthesis Planner",
        desc: "Runs inside a single wall-clock budget (42s Vercel / 50s local) with fetched snippets isolated in <code>&lt;untrusted_web_evidence&gt;</code> tags against prompt injection. Refuses to synthesize when both stays and experiences lack real evidence.",
      },
      {
        title: "7. Deterministic Critic & Neon Checkpointer",
        desc: "Enforces HTTPS URL allowlisting, per-source stay URL rebinding, strict per-day base stay assignment (never puts City A's hotel on City B's night), multi-block night budget sums, verbatim <code>(amount, currency)</code>/rating matching, clean indoor rain swaps, and Markdown/DOMPurify hardening — persisting thread snapshots in <code>AsyncPostgresSaver</code> with uniform <code>404</code> ownership checks.",
      },
    ],
  },
  voice: {
    title: "Real-time Voice AI Agent Architecture",
    badge: "LiveKit WebRTC + Silero VAD + Groq + Cartesia",
    protocol: "WebRTC PeerConnection (Opus 48kHz) + Ultra-low Latency Media Plane",
    svg: `<svg viewBox="0 0 860 220" width="100%" height="100%" xmlns="http://www.w3.org/2000/svg" style="display: block; max-height: 240px;">
      <defs>
        <linearGradient id="gradVCMic" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#FDFCFB"/><stop offset="100%" stop-color="#F6F3EE"/></linearGradient>
        <linearGradient id="gradVCSfu" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#FDF6F4"/><stop offset="100%" stop-color="#F8ECE7"/></linearGradient>
        <linearGradient id="gradVCVad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#FDFCFB"/><stop offset="100%" stop-color="#F6F3EE"/></linearGradient>
        <linearGradient id="gradVCStt" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#F3F6F4"/><stop offset="100%" stop-color="#E4ECE6"/></linearGradient>
        <linearGradient id="gradVCLlm" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#FDF6F4"/><stop offset="100%" stop-color="#F8ECE7"/></linearGradient>
        <linearGradient id="gradVCTts" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#FDF4FF"/><stop offset="100%" stop-color="#FAE8FF"/></linearGradient>
        <marker id="arrowVC" viewBox="0 0 10 10" refX="6" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 8 5 L 0 9 z" fill="#C8684D"/></marker>
        <marker id="arrowVCReturn" viewBox="0 0 10 10" refX="6" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 8 5 L 0 9 z" fill="#8E8270"/></marker>
        <filter id="shadowVC" x="-5%" y="-5%" width="115%" height="115%"><feDropShadow dx="0" dy="2" stdDeviation="3" flood-opacity="0.08"/></filter>
      </defs>
      <path d="M 125 90 L 155 90" stroke="#C8684D" stroke-width="2" marker-end="url(#arrowVC)"/>
      <path d="M 275 90 L 305 90" stroke="#C8684D" stroke-width="2" marker-end="url(#arrowVC)"/>
      <path d="M 425 90 L 455 90" stroke="#C8684D" stroke-width="2" marker-end="url(#arrowVC)"/>
      <path d="M 575 90 L 605 90" stroke="#C8684D" stroke-width="2" marker-end="url(#arrowVC)"/>
      <path d="M 725 90 L 755 90" stroke="#C8684D" stroke-width="2" marker-end="url(#arrowVC)"/>
      <path d="M 805 125 C 805 190, 215 190, 215 130" stroke="#8E8270" stroke-width="2" stroke-dasharray="4,4" fill="none" marker-end="url(#arrowVCReturn)"/>
      <text x="510" y="180" font-size="10" font-weight="600" fill="#B2543B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">⚡ Full-Duplex WebRTC Audio Return Stream (&lt;100ms TTFB)</text>
      <g filter="url(#shadowVC)">
        <rect x="15" y="55" width="110" height="70" rx="10" fill="url(#gradVCMic)" stroke="#C8684D" stroke-width="1.5"/>
        <text x="70" y="82" font-size="12" font-weight="700" fill="#23201B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Browser Mic</text>
        <text x="70" y="99" font-size="9.5" fill="#2563EB" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Opus 48kHz Audio</text>
        <text x="70" y="113" font-size="9" fill="#6B7280" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">WebRTC Client</text>
      </g>
      <g filter="url(#shadowVC)">
        <rect x="155" y="55" width="120" height="70" rx="10" fill="url(#gradVCSfu)" stroke="#8E8270" stroke-width="1.5"/>
        <text x="215" y="82" font-size="12" font-weight="700" fill="#23201B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">LiveKit SFU</text>
        <text x="215" y="99" font-size="9.5" fill="#B2543B" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Cloud Media Mesh</text>
        <text x="215" y="113" font-size="9" fill="#6B7280" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">&lt;15ms Latency</text>
      </g>
      <g filter="url(#shadowVC)">
        <rect x="305" y="55" width="120" height="70" rx="10" fill="url(#gradVCVad)" stroke="#F59E0B" stroke-width="1.5"/>
        <text x="365" y="82" font-size="12" font-weight="700" fill="#78350F" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Silero VAD</text>
        <text x="365" y="99" font-size="9.5" fill="#D97706" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">30ms Voice Activity</text>
        <text x="365" y="113" font-size="9" fill="#6B7280" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">BVC Gate + Interrupts</text>
      </g>
      <g filter="url(#shadowVC)">
        <rect x="455" y="55" width="120" height="70" rx="10" fill="url(#gradVCStt)" stroke="#4F7560" stroke-width="1.5"/>
        <text x="515" y="82" font-size="12" font-weight="700" fill="#2D4739" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Deepgram STT</text>
        <text x="515" y="99" font-size="9.5" fill="#4F7560" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Nova-2 Streaming</text>
        <text x="515" y="113" font-size="9" fill="#6B7280" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Instant Words</text>
      </g>
      <g filter="url(#shadowVC)">
        <rect x="605" y="55" width="120" height="70" rx="10" fill="url(#gradVCLlm)" stroke="#EF4444" stroke-width="1.5"/>
        <text x="665" y="82" font-size="12" font-weight="700" fill="#7F1D1D" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Groq LLM</text>
        <text x="665" y="99" font-size="9.5" fill="#DC2626" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Llama-3.3-70B</text>
        <text x="665" y="113" font-size="9" fill="#6B7280" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">&gt;300 Tok/s + Tools</text>
      </g>
      <g filter="url(#shadowVC)">
        <rect x="755" y="55" width="95" height="70" rx="10" fill="url(#gradVCTts)" stroke="#C026D3" stroke-width="1.5"/>
        <text x="802" y="82" font-size="12" font-weight="700" fill="#701A75" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Cartesia TTS</text>
        <text x="802" y="99" font-size="9.5" fill="#A21CAF" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Sonic-3 (~90ms)</text>
        <text x="802" y="113" font-size="9" fill="#6B7280" text-anchor="middle" font-family="'Plus Jakarta Sans', sans-serif">Audio &amp; 3D Orb</text>
      </g>
    </svg>`,
    steps: [
      {
        title: "1. WebRTC Audio Ingress",
        desc: "Captures microphone input using 48kHz Opus audio frames with WebRTC PeerConnection for jitter-free real-time streaming.",
      },
      {
        title: "2. LiveKit Cloud SFU Gateway",
        desc: "Distributed selective forwarding unit routes audio channels with sub-15ms packet propagation and automatic reconnect.",
      },
      {
        title: "3. Silero VAD & Interruption Handling",
        desc: "30ms frame voice activity detection and acoustic noise gate detect human speech and enable natural user interruptions.",
      },
      {
        title: "4. Streaming STT & Groq LLM Brain",
        desc: "Deepgram Nova-2 STT feeds Groq Llama-3.3-70B (>300 tokens/sec) for conversational latency under 300ms.",
      },
      {
        title: "5. Cartesia Sonic TTS & 3D Frequency Orb",
        desc: "Streams emotive synthetic voice in ~90ms TTFB while driving the real-time procedural WebGL/Canvas audio visualizer orb.",
      },
    ],
  },
};

function initArchModal() {
  const modal = document.getElementById("archModal");
  const closeBtn = document.getElementById("archModalClose");
  const titleEl = document.getElementById("archModalTitle");
  const badgeEl = document.getElementById("archModalBadge");
  const bodyEl = document.getElementById("archModalBody");
  const triggerBtns = document.querySelectorAll(".st-arch-trigger-btn");

  if (!modal || !bodyEl) return;

  function closeModal() {
    modal.classList.remove("active");
    modal.setAttribute("aria-hidden", "true");
  }

  function openModal(archKey) {
    const data = ARCH_DATA[archKey];
    if (!data) return;

    if (titleEl) titleEl.textContent = data.title;
    if (badgeEl) {
      badgeEl.textContent = data.badge;
      badgeEl.style.display = data.badge ? "inline-block" : "none";
    }

    bodyEl.innerHTML = `
      <div class="st-arch-flow-wrapper">
        ${data.svg}
      </div>
      <div style="margin-top: 1.25rem;">
        <h4 style="margin: 0 0 0.5rem 0; font-size: 1rem; color: #0F172A; font-weight: 700;">Pipeline Breakdown &amp; Execution Steps</h4>
        <div class="st-arch-grid">
          ${data.steps
            .map(
              (s) => `
            <div class="st-arch-step-card">
              <h4>${s.title}</h4>
              <p>${s.desc}</p>
            </div>
          `
            )
            .join("")}
        </div>
      </div>
      <div style="margin-top: 1.25rem; padding: 0.9rem 1.2rem; background: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 8px; font-size: 0.85rem; color: #475569; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 0.75rem;">
        <div><strong>Deployment Runtime:</strong> Vercel Edge &amp; Serverless Python Microservice</div>
        <div><strong>Protocol:</strong> ${data.protocol}</div>
      </div>
    `;

    modal.classList.add("active");
    modal.setAttribute("aria-hidden", "false");
  }

  triggerBtns.forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      const archKey = btn.getAttribute("data-arch");
      openModal(archKey);
    });
  });

  if (closeBtn) {
    closeBtn.addEventListener("click", closeModal);
  }

  modal.addEventListener("click", (e) => {
    if (e.target === modal) {
      closeModal();
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && modal.classList.contains("active")) {
      closeModal();
    }
  });
}

