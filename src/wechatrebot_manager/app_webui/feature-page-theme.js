"use strict";

(() => {
  const paletteNames = [
    "ink", "ink-2", "muted", "subtle", "line", "line-strong", "radius", "focus-outline",
    "canvas", "surface", "surface-2", "surface-muted", "surface-inset", "surface-hover",
    "surface-selected", "control-surface", "list-surface", "list-hover", "list-selected",
    "list-selected-ink", "list-selected-muted", "search-surface", "sidebar-surface", "sidebar-line",
    "blue-700", "blue-600", "blue-100", "primary-ink", "primary-hover", "secondary-line",
    "green-700", "green-600", "green-100", "amber-700", "amber-100", "red-700", "red-100",
  ];

  function frameOrigin(frame) {
    if (!frame?.contentWindow || !frame.src) return null;
    const origin = new URL(frame.src, window.location.href).origin;
    return origin === window.location.origin ? origin : null;
  }

  function appearance(preference) {
    const skin = document.documentElement.dataset.skin || "default";
    const preferenceTheme = preference === "dark" ? "dark" : "light";
    const theme = skin === "codex-black" ? "dark" : preferenceTheme;
    return {skin, preferenceTheme, theme};
  }

  window.sendFeaturePageContext = function (frame, mode = appearance(document.documentElement.dataset.theme)) {
    const origin = frameOrigin(frame);
    if (!origin) return;
    frame.contentWindow.postMessage({channel: "wechatrebot-theme", ...mode}, origin);
    frame.contentWindow.postMessage({channel: "astrbot-plugin-page", kind: "context", context: {
      locale: "zh-CN", isDark: mode.theme === "dark", ...mode,
    }}, origin);
  };

  // The page may announce readiness before load, or disappear during a stylesheet request.
  const pendingStyles = new WeakMap();
  function ensureStyle(doc, id, path) {
    const existing = doc.getElementById(id);
    if (existing || !doc.head) return pendingStyles.get(existing);
    const link = doc.createElement("link");
    link.id = id;
    link.rel = "stylesheet";
    link.href = new URL(path, window.location.href).href;
    const ready = new Promise((resolve) => {
      const finish = () => { clearTimeout(timer); resolve(); };
      const timer = setTimeout(finish, 2000);
      link.onload = link.onerror = finish;
    });
    pendingStyles.set(link, ready);
    doc.head.appendChild(link);
    return ready;
  }

  window.syncFeaturePageTheme = function (frame, preference, onStylesReady = null) {
    const styles = [];
    try {
      if (!frameOrigin(frame)) return;
      const doc = frame.contentDocument;
      const root = doc?.documentElement;
      if (!root || doc.URL === "about:blank") return;
      const mode = appearance(preference);
      // Plugin Center owns its catalog. Inline tokens there would outlive the next skin change.
      if (!doc.getElementById("managerSkinCatalog")) {
        root.dataset.theme = mode.preferenceTheme;
        root.dataset.skin = mode.skin;
        root.style.colorScheme = mode.theme;
        const palette = getComputedStyle(document.documentElement);
        for (const name of paletteNames) {
          const value = palette.getPropertyValue("--" + name).trim();
          if (value) root.style.setProperty("--" + name, value);
          else root.style.removeProperty("--" + name);
        }
        root.dataset.managerFeaturePage = doc.querySelector(".studio-shell") ? "mimo" : "plugin";
        if (root.dataset.managerFeaturePage === "mimo") {
          styles.push(ensureStyle(doc, "wechatrebot-feature-page-overrides", "/feature-page-overrides.css"));
        }
        styles.push(ensureStyle(doc, "wechatrebot-plugin-skin-bridge", "/plugin-skin-bridge.css"));
      }
      window.sendFeaturePageContext(frame, mode);
    } catch (_error) {
      // A navigation can replace the document between the origin check and access.
    } finally {
      if (onStylesReady) Promise.all(styles).then(onStylesReady);
    }
  };
})();
