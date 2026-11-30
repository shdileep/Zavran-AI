/**
 * Zavran AI — Cross-Device Persistence & Clerk Auth Client
 * Replaces browser-only localStorage persistence with server-side Supabase PostgreSQL
 * authenticated via Clerk session JWTs and signed HttpOnly session cookies.
 */
(function (global) {
  "use strict";

  const CLERK_PK = "pk_test_ZW5hYmxpbmctbGFicmFkb3ItOTYwMC5jbGVyay5hY2NvdW50cy5kZXYk";
  const LEGACY_STATIC_KEYS = [
    "zaveran_users",
    "zaveran_auth_user",
    "zaveran_last_completed_interview",
    "clerk_token",
  ];
  const LEGACY_PREFIXES = [
    "zaveran_profile_",
    "zaveran_dossier_",
    "zaveran_interviews_",
    "zaveran_report_",
  ];

  let _clerkInitPromise = null;
  let _inMemoryToken = null;
  let _inMemoryUser = null;

  async function getClerkInstance(timeoutMs = 6000) {
    if (global.Clerk && global.Clerk.loaded) return global.Clerk;
    if (_clerkInitPromise) return _clerkInitPromise;

    _clerkInitPromise = new Promise((resolve) => {
      const startTime = Date.now();
      const check = async () => {
        if (global.Clerk) {
          try {
            if (!global.Clerk.loaded) {
              await global.Clerk.load({ publishableKey: CLERK_PK });
            }
            return resolve(global.Clerk);
          } catch (err) {
            console.warn("Clerk load notice:", err);
            return resolve(global.Clerk);
          }
        }
        if (Date.now() - startTime > timeoutMs) {
          _clerkInitPromise = null;
          return resolve(null);
        }
        setTimeout(check, 60);
      };
      check();
    });
    return _clerkInitPromise;
  }

  async function getAuthToken(forceRefresh = false) {
    try {
      const clerk = await getClerkInstance(2500);
      if (clerk && clerk.session && typeof clerk.session.getToken === "function") {
        const jwtToken = await clerk.session.getToken(forceRefresh ? { skipCache: true } : undefined);
        if (jwtToken) {
          _inMemoryToken = jwtToken;
          return jwtToken;
        }
      }
    } catch (e) {
      console.warn("Clerk session token notice:", e);
    }

    if (_inMemoryToken) return _inMemoryToken;
    return null;
  }

  function escapeHtml(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;")
      .replace(/\//g, "&#x2F;");
  }

  function setSessionState(user, token) {
    _inMemoryUser = user || null;
    if (token) {
      _inMemoryToken = token;
    }
    try {
      global.sessionStorage.removeItem("zavran_session_token");
    } catch (e) {}
    if (user) {
      try {
        global.sessionStorage.setItem("zavran_active_user", JSON.stringify({
          id: user.clerk_user_id || user.id,
          name: user.name,
          email: user.email,
          avatarUrl: user.avatar_url || user.avatarUrl || "",
          authProvider: user.auth_provider || user.authProvider || "clerk",
        }));
      } catch (e) {}
    }
  }

  function clearSessionState() {
    _inMemoryToken = null;
    _inMemoryUser = null;
    try {
      global.sessionStorage.clear();
    } catch (e) {}
    try {
      global.localStorage.removeItem("zaveran_auth_user");
      global.localStorage.removeItem("zaveran_active_tab");
      global.localStorage.removeItem("clerk_token");
      global.localStorage.removeItem("zaveran_companies");
      global.localStorage.removeItem("zaveran_company_auth");
    } catch (e) {}
  }

  async function apiFetch(url, options = {}, config = {}) {
    const retries = typeof config.retries === "number" ? config.retries : 2;
    const retryDelayMs = typeof config.retryDelayMs === "number" ? config.retryDelayMs : 450;

    let lastError = null;
    for (let attempt = 0; attempt <= retries; attempt++) {
      const forceRefresh = attempt > 0;
      const token = await getAuthToken(forceRefresh);
      const headers = new Headers(options.headers || {});
      if (token && !headers.has("Authorization")) {
        headers.set("Authorization", `Bearer ${token}`);
      }
      if (options.body && !(options.body instanceof FormData) && !headers.has("Content-Type")) {
        headers.set("Content-Type", "application/json");
      }

      try {
        const resp = await fetch(url, {
          ...options,
          headers,
          credentials: "same-origin",
        });

        // Retry once on 401 if Clerk token refreshed
        if (resp.status === 401 && attempt === 0) {
          const refreshed = await getAuthToken(true);
          if (refreshed && refreshed !== token) {
            continue;
          }
        }

        if (resp.status >= 500 && attempt < retries) {
          await new Promise((r) => setTimeout(r, retryDelayMs * Math.pow(2, attempt)));
          continue;
        }
        return resp;
      } catch (err) {
        lastError = err;
        if (attempt < retries) {
          await new Promise((r) => setTimeout(r, retryDelayMs * Math.pow(2, attempt)));
          continue;
        }
      }
    }
    throw lastError || new Error("Network request failed");
  }

  function collectLegacyLocalStoragePayload(userId, email) {
    const payload = {
      profile: null,
      dossier: [],
      interviews: [],
      reports: {},
      _keysToRemove: [],
    };
    try {
      const ls = global.localStorage;
      if (!ls) return payload;

      const candidateKeys = [];
      for (let i = 0; i < ls.length; i++) {
        const k = ls.key(i);
        if (!k) continue;
        if (LEGACY_STATIC_KEYS.includes(k) || LEGACY_PREFIXES.some((p) => k.startsWith(p))) {
          candidateKeys.push(k);
        }
      }

      const idVariants = new Set([userId, email, email ? email.toLowerCase().trim() : ""].filter(Boolean));

      candidateKeys.forEach((key) => {
        try {
          const raw = ls.getItem(key);
          if (!raw) return;
          if (key.startsWith("zaveran_profile_")) {
            const suffix = decodeURIComponent(key.slice("zaveran_profile_".length));
            if (idVariants.has(suffix) || suffix === "anon") {
              const parsed = JSON.parse(raw);
              if (parsed && typeof parsed === "object" && (!parsed.email || !email || parsed.email.toLowerCase() === email.toLowerCase())) {
                payload.profile = parsed;
              }
            }
            payload._keysToRemove.push(key);
          } else if (key.startsWith("zaveran_dossier_")) {
            const suffix = decodeURIComponent(key.slice("zaveran_dossier_".length));
            if (idVariants.has(suffix) || suffix === "anon") {
              const parsed = JSON.parse(raw);
              if (Array.isArray(parsed)) payload.dossier.push(...parsed);
            }
            payload._keysToRemove.push(key);
          } else if (key.startsWith("zaveran_interviews_")) {
            const suffix = decodeURIComponent(key.slice("zaveran_interviews_".length));
            if (idVariants.has(suffix) || suffix === "anon") {
              const parsed = JSON.parse(raw);
              if (Array.isArray(parsed)) payload.interviews.push(...parsed);
            }
            payload._keysToRemove.push(key);
          } else if (key.startsWith("zaveran_report_")) {
            const code = decodeURIComponent(key.slice("zaveran_report_".length));
            const parsed = JSON.parse(raw);
            if (code && parsed && typeof parsed === "object") {
              payload.reports[code] = parsed;
            }
            payload._keysToRemove.push(key);
          } else if (LEGACY_STATIC_KEYS.includes(key)) {
            payload._keysToRemove.push(key);
          }
        } catch (e) {
          payload._keysToRemove.push(key);
        }
      });
    } catch (e) {}
    return payload;
  }

  async function migrateLegacyBrowserStorage(userId, email) {
    const legacy = collectLegacyLocalStoragePayload(userId, email);
    const hasData =
      Boolean(legacy.profile) ||
      legacy.dossier.length > 0 ||
      legacy.interviews.length > 0 ||
      Object.keys(legacy.reports).length > 0;

    if (hasData) {
      try {
        const resp = await apiFetch("/api/user/migrate-legacy", {
          method: "POST",
          body: JSON.stringify({
            profile: legacy.profile,
            dossier: legacy.dossier,
            interviews: legacy.interviews,
            reports: legacy.reports,
          }),
        });
        if (!resp.ok) {
          return { migrated: false };
        }
      } catch (e) {
        console.warn("Legacy migration deferred due to network:", e);
        return { migrated: false };
      }
    }

    // Purge legacy browser-only keys so permanent records live exclusively in the database
    try {
      legacy._keysToRemove.forEach((k) => {
        try {
          global.localStorage.removeItem(k);
        } catch (e) {}
      });
    } catch (e) {}

    return { migrated: true };
  }

  global.ZavranClient = {
    CLERK_PK,
    escapeHtml,
    getClerkInstance,
    getAuthToken,
    setSessionState,
    clearSessionState,
    apiFetch,
    migrateLegacyBrowserStorage,
  };
})(window);
