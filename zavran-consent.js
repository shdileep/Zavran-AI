(function () {
  const COOKIE_NAME = 'zaveran_cookie_consent';
  const CONSENT_VERSION = '2026-11';
  const MAX_AGE_SECONDS = 31536000; // 1 year

  function readConsentCookie() {
    try {
      const match = document.cookie
        .split('; ')
        .find((row) => row.startsWith(COOKIE_NAME + '='));
      if (!match) return null;
      const raw = decodeURIComponent(match.split('=').slice(1).join('='));
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object') return null;
      return {
        essential: true,
        preferences: Boolean(parsed.preferences),
        analytics: Boolean(parsed.analytics),
        version: parsed.version || CONSENT_VERSION,
        updatedAt: parsed.updatedAt || null,
      };
    } catch (e) {
      return null;
    }
  }

  function writeConsentCookie(consent) {
    const payload = {
      essential: true,
      preferences: Boolean(consent.preferences),
      analytics: Boolean(consent.analytics),
      version: CONSENT_VERSION,
      updatedAt: new Date().toISOString(),
    };
    const isHttps = window.location.protocol === 'https:';
    const parts = [
      `${COOKIE_NAME}=${encodeURIComponent(JSON.stringify(payload))}`,
      `Max-Age=${MAX_AGE_SECONDS}`,
      'Path=/',
      'SameSite=Lax',
    ];
    if (isHttps) parts.push('Secure');
    document.cookie = parts.join('; ');
    try {
      window.dispatchEvent(new CustomEvent('zavran:consent-updated', { detail: payload }));
    } catch (e) {}
    return payload;
  }

  function injectStyles() {
    if (document.getElementById('zavran-consent-styles')) return;
    const style = document.createElement('style');
    style.id = 'zavran-consent-styles';
    style.textContent = `
      #zavran-cookie-banner {
        position: fixed;
        bottom: 20px;
        right: 20px;
        left: 20px;
        max-width: 440px;
        margin-left: auto;
        z-index: 9998;
        background: #FFFFFF;
        color: #111827;
        border: 1px solid #E5E7EB;
        border-radius: 18px;
        box-shadow: 0 20px 50px -12px rgba(15, 23, 42, 0.16);
        padding: 18px 20px;
        font-family: 'Plus Jakarta Sans', 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
        animation: zavranConsentIn 0.28s cubic-bezier(0.16, 1, 0.3, 1);
      }
      @keyframes zavranConsentIn {
        from { opacity: 0; transform: translateY(12px); }
        to { opacity: 1; transform: translateY(0); }
      }
      #zavran-cookie-modal-backdrop {
        position: fixed;
        inset: 0;
        z-index: 9999;
        background: rgba(15, 23, 42, 0.45);
        backdrop-filter: blur(4px);
        display: flex;
        align-items: center;
        justify-content: center;
        padding: 16px;
        font-family: 'Plus Jakarta Sans', 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
      }
      #zavran-cookie-modal {
        width: 100%;
        max-width: 480px;
        background: #FFFFFF;
        border: 1px solid #E5E7EB;
        border-radius: 22px;
        box-shadow: 0 24px 64px -16px rgba(15, 23, 42, 0.25);
        overflow: hidden;
      }
      .zc-btn-primary {
        background: #000000;
        color: #FFFFFF;
        border: 1px solid #000000;
        border-radius: 9999px;
        padding: 8px 16px;
        font-size: 12px;
        font-weight: 600;
        cursor: pointer;
        transition: background 0.15s ease;
      }
      .zc-btn-primary:hover { background: #222222; }
      .zc-btn-secondary {
        background: #FFFFFF;
        color: #111827;
        border: 1px solid #D1D5DB;
        border-radius: 9999px;
        padding: 8px 14px;
        font-size: 12px;
        font-weight: 600;
        cursor: pointer;
        transition: background 0.15s ease;
      }
      .zc-btn-secondary:hover { background: #F9FAFB; }
      .zc-btn-ghost {
        background: transparent;
        color: #4B5563;
        border: none;
        padding: 8px 10px;
        font-size: 12px;
        font-weight: 600;
        cursor: pointer;
        text-decoration: underline;
        text-underline-offset: 3px;
      }
      .zc-btn-ghost:hover { color: #000000; }
      .zc-toggle {
        position: relative;
        display: inline-flex;
        width: 38px;
        height: 22px;
        flex-shrink: 0;
        cursor: pointer;
      }
      .zc-toggle input { opacity: 0; width: 0; height: 0; }
      .zc-slider {
        position: absolute;
        inset: 0;
        background: #D1D5DB;
        border-radius: 9999px;
        transition: background 0.2s ease;
      }
      .zc-slider:before {
        content: "";
        position: absolute;
        height: 16px;
        width: 16px;
        left: 3px;
        bottom: 3px;
        background: #FFFFFF;
        border-radius: 9999px;
        transition: transform 0.2s ease;
      }
      .zc-toggle input:checked + .zc-slider { background: #000000; }
      .zc-toggle input:checked + .zc-slider:before { transform: translateX(16px); }
      .zc-toggle input:disabled + .zc-slider { background: #111827; opacity: 0.65; cursor: not-allowed; }
    `;
    document.head.appendChild(style);
  }

  function removeBanner() {
    const el = document.getElementById('zavran-cookie-banner');
    if (el) el.remove();
  }

  function closeModal() {
    const el = document.getElementById('zavran-cookie-modal-backdrop');
    if (el) el.remove();
  }

  function openPreferences() {
    injectStyles();
    closeModal();
    const current = readConsentCookie() || { essential: true, preferences: true, analytics: false };

    const backdrop = document.createElement('div');
    backdrop.id = 'zavran-cookie-modal-backdrop';
    backdrop.innerHTML = `
      <div id="zavran-cookie-modal" role="dialog" aria-modal="true" aria-labelledby="zc-modal-title">
        <div style="padding: 18px 22px; border-bottom: 1px solid #F3F4F6; display: flex; align-items: center; justify-content: space-between;">
          <div>
            <h2 id="zc-modal-title" style="margin: 0; font-size: 16px; font-weight: 700; color: #000000;">Privacy &amp; Cookie Preferences</h2>
            <p style="margin: 3px 0 0; font-size: 12px; color: #6B7280;">Manage how Zavran AI uses first-party cookies.</p>
          </div>
          <button type="button" id="zc-close-modal" aria-label="Close" style="background: transparent; border: none; font-size: 20px; line-height: 1; color: #6B7280; cursor: pointer; padding: 4px;">&times;</button>
        </div>

        <div style="padding: 18px 22px; display: flex; flex-direction: column; gap: 14px;">
          <div style="padding: 12px 14px; border: 1px solid #EBE8E4; border-radius: 14px; background: #FDFCFC; display: flex; align-items: center; justify-content: space-between; gap: 12px;">
            <div>
              <div style="font-size: 13px; font-weight: 600; color: #000000;">Strictly Necessary</div>
              <div style="font-size: 11px; color: #6B7280; margin-top: 2px;">Required for secure sign-in, session protection, and interview rooms.</div>
            </div>
            <label class="zc-toggle" title="Always active">
              <input type="checkbox" checked disabled>
              <span class="zc-slider"></span>
            </label>
          </div>

          <div style="padding: 12px 14px; border: 1px solid #EBE8E4; border-radius: 14px; background: #FFFFFF; display: flex; align-items: center; justify-content: space-between; gap: 12px;">
            <div>
              <div style="font-size: 13px; font-weight: 600; color: #000000;">Functional Preferences</div>
              <div style="font-size: 11px; color: #6B7280; margin-top: 2px;">Remembers your selected interviewer, audio calibration, and workspace settings.</div>
            </div>
            <label class="zc-toggle">
              <input type="checkbox" id="zc-pref-toggle" ${current.preferences ? 'checked' : ''}>
              <span class="zc-slider"></span>
            </label>
          </div>

          <div style="padding: 12px 14px; border: 1px solid #EBE8E4; border-radius: 14px; background: #FFFFFF; display: flex; align-items: center; justify-content: space-between; gap: 12px;">
            <div>
              <div style="font-size: 13px; font-weight: 600; color: #000000;">Diagnostics &amp; Quality</div>
              <div style="font-size: 11px; color: #6B7280; margin-top: 2px;">Helps measure voice latency and stability. Never used for advertising.</div>
            </div>
            <label class="zc-toggle">
              <input type="checkbox" id="zc-analytics-toggle" ${current.analytics ? 'checked' : ''}>
              <span class="zc-slider"></span>
            </label>
          </div>
        </div>

        <div style="padding: 14px 22px; background: #FDFCFC; border-top: 1px solid #F3F4F6; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px;">
          <a href="privacy.html" style="font-size: 12px; font-weight: 600; color: #4B5563; text-decoration: underline;">Privacy Policy</a>
          <div style="display: flex; align-items: center; gap: 8px;">
            <button type="button" id="zc-save-prefs" class="zc-btn-secondary">Save Preferences</button>
            <button type="button" id="zc-accept-all-modal" class="zc-btn-primary">Accept All</button>
          </div>
        </div>
      </div>
    `;

    document.body.appendChild(backdrop);

    backdrop.addEventListener('click', (e) => {
      if (e.target === backdrop) closeModal();
    });
    document.getElementById('zc-close-modal').addEventListener('click', closeModal);
    document.getElementById('zc-save-prefs').addEventListener('click', () => {
      writeConsentCookie({
        preferences: document.getElementById('zc-pref-toggle').checked,
        analytics: document.getElementById('zc-analytics-toggle').checked,
      });
      closeModal();
      removeBanner();
    });
    document.getElementById('zc-accept-all-modal').addEventListener('click', () => {
      writeConsentCookie({ preferences: true, analytics: true });
      closeModal();
      removeBanner();
    });
  }

  function showBannerIfNeeded() {
    if (readConsentCookie()) return;
    injectStyles();
    if (document.getElementById('zavran-cookie-banner')) return;

    const banner = document.createElement('div');
    banner.id = 'zavran-cookie-banner';
    banner.setAttribute('role', 'region');
    banner.setAttribute('aria-label', 'Cookie and privacy notice');
    banner.innerHTML = `
      <div style="display: flex; flex-direction: column; gap: 10px;">
        <div style="font-size: 13px; font-weight: 700; color: #000000;">Cookies &amp; Privacy</div>
        <p style="margin: 0; font-size: 12px; line-height: 1.5; color: #4B5563;">
          Zavran AI uses strictly necessary cookies for secure authentication and optional cookies to remember your interview preferences. Read our
          <a href="privacy.html" style="color: #000000; font-weight: 600; text-decoration: underline;">Privacy Policy</a>.
        </p>
        <div style="display: flex; align-items: center; justify-content: flex-end; gap: 8px; flex-wrap: wrap; padding-top: 2px;">
          <button type="button" id="zc-customize-btn" class="zc-btn-ghost">Customize</button>
          <button type="button" id="zc-essential-btn" class="zc-btn-secondary">Essential Only</button>
          <button type="button" id="zc-accept-btn" class="zc-btn-primary">Accept All</button>
        </div>
      </div>
    `;
    document.body.appendChild(banner);

    document.getElementById('zc-customize-btn').addEventListener('click', openPreferences);
    document.getElementById('zc-essential-btn').addEventListener('click', () => {
      writeConsentCookie({ preferences: false, analytics: false });
      removeBanner();
    });
    document.getElementById('zc-accept-btn').addEventListener('click', () => {
      writeConsentCookie({ preferences: true, analytics: true });
      removeBanner();
    });
  }

  window.ZavranConsent = {
    getConsent: readConsentCookie,
    hasConsent: (category) => {
      if (category === 'essential') return true;
      const c = readConsentCookie();
      return Boolean(c && c[category]);
    },
    openPreferences,
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', showBannerIfNeeded);
  } else {
    showBannerIfNeeded();
  }
})();
