(() => {
  "use strict";

  const state = {
    bootstrap: null,
    theme: "light",
    status: null,
    activePage: "home",
    featuresLoaded: false,
    featuresEngineOnline: false,
    features: [],
    featureAudience: "all",
    helpAudience: "all",
    selectedFeature: null,
    featureDetail: null,
    featureTab: "basic",
    featureReferenceOpen: {},
    featureDirty: false,
    featureSaving: false,
    featurePageDirty: false,
    featurePageBusy: false,
    featureLoad: 0,
    featurePrefetch: 0,
    featuresLoad: 0,
    featureDetails: {},
    imageServiceChoicesStale: false,
    featureFeedback: "",
    featurePageLoad: 0,
    groupsLoaded: false,
    groupsBusy: false,
    groups: [],
    groupAccount: "",
    groupMemberCounts: {},
    groupUpdatedAt: "",
    groupStale: false,
    selectedGroup: null,
    groupMembers: {},
    groupMemberLoad: 0,
    groupRefreshRetryTimer: 0,
    groupPolicies: {},
    groupInspectorView: "policy",
    chatManagementTab: "groups",
    contactsLoaded: false,
    contactsBusy: false,
    contacts: [],
    contactAccount: "",
    contactUpdatedAt: "",
    contactStale: false,
    contactTruncated: false,
    contactPage: 1,
    selectedContact: null,
    contactDetails: {},
    privatePolicies: {},
    contactLoad: 0,
    historyKind: "all",
    historyAccessAccount: undefined,
    historyAccount: "",
    historyReadyAccount: "",
    historyConversationSnapshot: null,
    conversations: [],
    selectedConversation: null,
    selectedMessages: [],
    selectedSenderKey: "",
    historyLoad: 0,
    historyConversationsLoading: false,
    messageLoad: 0,
    historyMessagesLoading: false,
    historyPolling: false,
    historyHasMore: false,
    historyHasNewer: false,
    historyLoadingOlder: false,
    historyManualRefresh: false,
    historyExporting: false,
    historyActionNotice: null,
    historyOlderLoad: 0,
    historyMessageQuery: "",
    historyMessageCache: new Map(),
    historyMessageRequests: new Map(),
    historyMessageCacheEpoch: 0,
    schedules: [],
    agentSchedules: [],
    scheduledContext: null,
    legacyMigrations: [],
    legacyMigrationLoading: false,
    scheduledCommandCatalog: [],
    scheduledEditor: null,
    scheduledDirty: false,
    scheduledBusy: false,
    scheduledLoad: 0,
    scheduledTimeLoad: 0,
    scheduledChatFilter: null,
    scheduledTargetTab: "group",
    scheduledReturnDraft: false,
    experience: null,
    readiness: null,
    maintenance: null,
    restorePending: false,
    restoreRefreshing: false,
    responseTraces: [],
    activityItems: [],
    activityPage: 1,
    polling: false,
    lastRuntimeStatus: null,
    startActionRevision: 0,
    startPending: false,
    startPreparing: false,
    stopPending: false,
    stopRequestPending: false,
    composing: false,
    availableUpdate: null,
    mandatoryUpdate: false,
    updateChecking: false,
    updateCheckTimer: 0,
    settingsSection: "model",
    webSearch: null,
    webSearchDirty: false,
    webSearchSaving: false,
    webSearchLoading: false,
    webSearchUnconfirmed: false,
    providerScreen: "overview",
    providerDirty: false,
    providerBaseline: "",
    providerCleanStatus: "尚未保存",
    providerModels: [],
    providerModelFiltering: false,
    providerModelFocus: -1,
    dismissedHomeSetupAlerts: new Set(),
  };

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const THEME_STORAGE_KEY = "wechatrebot-theme";
  const HOME_SETUP_DISMISSALS_STORAGE_KEY = "wechatrebot-home-setup-dismissals";
  const GROUP_MEMBER_COUNTS_STORAGE_PREFIX = "wechatrebot-group-member-counts:";
  const CONTACT_PAGE_SIZE = 100;
  const HISTORY_PAGE_SIZE = 20;
  const HISTORY_PRELOAD_THRESHOLD = 120;
  const HISTORY_MESSAGE_CACHE_LIMIT = 32;
  const HISTORY_MESSAGE_WINDOW_LIMIT = 200;
  const HISTORY_MESSAGE_CACHE_TTL_MS = 30000;
  const GROUP_DIRECTORY_RETRY_DELAYS_MS = [1500, 4000];
  const GROUP_MEMBER_RETRY_DELAYS_MS = [800, 2000];
  const GROUP_MEMBER_REQUEST_CONCURRENCY = 4;
  const AVATAR_RETRY_DELAYS_MS = [1200, 4000];
  const escapeHtml = (value) => String(value ?? "")
    .replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");

  function normalizeTheme(value) {
    return value === "dark" ? "dark" : "light";
  }

  function storedTheme() {
    const saved = document.documentElement.dataset.savedTheme;
    if (saved === "dark" || saved === "light") return saved;
    try {
      return normalizeTheme(window.localStorage.getItem(THEME_STORAGE_KEY));
    } catch (_error) {
      return normalizeTheme(document.documentElement.dataset.theme);
    }
  }

  function effectiveTheme() {
    return document.documentElement.dataset.skin === "codex-black" ? "dark" : state.theme;
  }

  function syncEmbeddedTheme(frame = $("#featurePageFrame"), onStylesReady = null) {
    window.syncFeaturePageTheme(frame, state.theme, onStylesReady);
  }

  async function syncWindowTheme() {
    // Older manager bridges and browser previews may have no native caption.
    if (typeof window.pywebview?.api?.sync_window_theme !== "function") return;
    const palette = getComputedStyle(document.documentElement);
    try {
      await api("sync_window_theme", effectiveTheme(),
        palette.getPropertyValue("--surface").trim(), palette.getPropertyValue("--ink").trim());
    } catch (error) {
      window.managerErrorReporter?.capture(error, state.activePage);
    }
  }

  function applyTheme(value, persist = false) {
    const theme = normalizeTheme(value);
    state.theme = theme;
    document.documentElement.dataset.theme = theme;
    const scheme = effectiveTheme();
    document.documentElement.style.colorScheme = scheme;
    const colorScheme = document.querySelector('meta[name="color-scheme"]');
    if (colorScheme) colorScheme.content = scheme === "dark" ? "dark light" : "light dark";
    if (persist) {
      try { window.localStorage.setItem(THEME_STORAGE_KEY, theme); } catch (_error) { /* storage is optional in WebView2 */ }
    }
    const button = $("#themeToggle");
    const iconNode = $("#themeToggleIcon");
    const textNode = $("#themeToggleText");
    const nextMode = document.documentElement.dataset.skin === "codex-black"
      ? (theme === "dark" ? "标准曜石黑" : "极致纯黑")
      : (theme === "dark" ? "浅色模式" : "深色模式");
    const nextLabel = "切换到" + nextMode;
    if (button) {
      button.setAttribute("aria-pressed", String(theme === "dark"));
      button.setAttribute("aria-label", nextLabel);
      button.title = nextLabel;
      button.classList.toggle("is-dark", theme === "dark");
    }
    if (iconNode) iconNode.setAttribute("href", theme === "dark" ? "#i-sun" : "#i-moon");
    if (textNode) textNode.textContent = nextMode;
    syncEmbeddedTheme();
    void syncWindowTheme();
  }

  function initializeTheme() {
    applyTheme(storedTheme());
  }

  let coreSettings;
  let subscription;

  function initializeControllers() {
    coreSettings = window.createRobotCoreSettings({
      read: () => api("get_robot_core"),
      request: (method, endpoint, payload) => api("request_robot_core", method, endpoint, payload),
      save: (config, revision, identity) => api("save_robot_core", config, revision, identity),
      applyBrand: (brand) => {
        state.bootstrap.brand = brand;
        applyBrand(brand);
      },
      schemaMarkup, configFromForm, escapeHtml, confirmAction, toast, reportError, growTextarea,
    });

    subscription = window.createSubscriptionPage({
      api, escapeHtml, confirmAction, copyText, navigate, toast, refreshRuntime: refreshStatus, openModels,
      openMaintenance: async () => { await navigate("settings"); setSettingsSection("system", true); },
    });
  }

  async function openModels() {
    await navigate("settings");
    setSettingsSection("model");
    showProviderOverview();
  }

  function safeImageUrl(value) {
    try {
      const parsed = new URL(String(value || "").trim());
      return ["http:", "https:"].includes(parsed.protocol) || /^data:image\/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+$/.test(parsed.href) ? parsed.href : "";
    } catch (_error) { return ""; }
  }

  function avatarMarkup(className, name, value) {
    const fallback = String(name || "聊").trim().slice(0, 1) || "聊";
    const source = safeImageUrl(value);
    return `<span class="${className} avatar-frame" aria-hidden="true"><span class="avatar-fallback">${escapeHtml(fallback)}</span>${source ? `<img src="${escapeHtml(source)}" data-avatar-source="${escapeHtml(source)}" alt="" loading="lazy">` : ""}</span>`;
  }

  function bindAvatarFallbacks(root = document) {
    $$(".avatar-frame img", root).forEach((image) => {
      if (image.dataset.avatarFallbackBound === "true") return;
      image.dataset.avatarFallbackBound = "true";
      image.addEventListener("error", () => {
        const frame = image.closest(".avatar-frame");
        const retry = Number(image.dataset.avatarRetry || "0");
        if (!frame || retry >= AVATAR_RETRY_DELAYS_MS.length) {
          image.remove();
          return;
        }

        image.dataset.avatarRetry = String(retry + 1);
        image.hidden = true;
        window.setTimeout(() => {
          if (!image.isConnected) return;
          try {
            const source = new URL(image.dataset.avatarSource || image.src);
            source.searchParams.set("avatar_retry", `${Date.now()}-${retry}`);
            image.src = source.href;
            image.hidden = false;
          } catch (_error) {
            image.remove();
          }
        }, AVATAR_RETRY_DELAYS_MS[retry]);
      });
    });
  }

  function toast(message, type = "success") {
    const region = $("#toastRegion");
    // Rapid repeated actions should extend one receipt, not stack it over the editor.
    const previous = region.lastElementChild;
    const repeat = type === "success" && previous?.matches(".toast:not(.error)") && previous.textContent === message;
    const item = repeat ? previous : document.createElement("div");
    if (!repeat) {
      item.className = `toast ${type === "error" ? "error" : ""}`;
      item.textContent = message;
      region.append(item);
    }
    window.clearTimeout(item.dismissTimer);
    item.dismissTimer = window.setTimeout(() => item.remove(), 3600);
  }

  async function api(method, ...args) {
    const bridge = window.pywebview?.api;
    if (!bridge || typeof bridge[method] !== "function") {
      throw new Error("软件界面尚未连接，请重新打开。 ");
    }
    const result = await bridge[method](...args);
    if (!result?.ok) {
      const detail = result?.error || {};
      const error = new Error(detail.message || "操作未完成，请稍后重试。 ");
      error.product = detail;
      throw error;
    }
    if (result.message) toast(result.message);
    return result.data;
  }

  function reportError(error) {
    const product = error?.product;
    const title = product?.title || "操作未完成";
    const originalDetail = (typeof product?.detail === "string" ? product.detail.trim() : "")
      || (typeof product?.message === "string" ? product.message.trim() : "");
    const detail = String(product?.code || "").startsWith("LIC-")
      ? subscription?.formatMessage?.({...product, message: originalDetail}) || originalDetail : originalDetail;
    const message = product
      ? `${title}${detail && detail !== title ? `：${detail}` : ""}${product.code ? `（${product.code}）` : ""}`
      : (error?.message || "操作未完成，请稍后重试。 ");
    toast(message, "error");
    if (!product) window.managerErrorReporter?.capture(error, state.activePage);
    else if (product.recorded === false && product.code !== "11007") toast("错误记录未能保存，请截图联系技术支持。", "error");
  }

  function debounce(fn, wait = 280) {
    let timer = 0;
    return (...args) => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => fn(...args), wait);
    };
  }

  function icon(id) {
    return `<svg aria-hidden="true"><use href="#${id}"/></svg>`;
  }

  function shortTime(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value).replace("T", " ").slice(0, 16);
    return new Intl.DateTimeFormat("zh-CN", {
      month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
    }).format(date);
  }

  function fullTime(value) {
    if (!value) return "—";
    const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
    if (Number.isNaN(date.getTime())) return String(value).replace("T", " ").slice(0, 19);
    return new Intl.DateTimeFormat("zh-CN", {
      year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
    }).format(date);
  }

  function localDateInputValue(value = new Date()) {
    const year = value.getFullYear();
    const month = String(value.getMonth() + 1).padStart(2, "0");
    const day = String(value.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
  }

  function setStage(element, mode, label) {
    element.classList.remove("done", "current", "problem");
    if (mode) element.classList.add(mode);
    $("em", element).textContent = label;
  }

  const STARTUP_STATES = new Set([
    "CHECKING", "CORE_STARTING", "CORE_READY", "CONNECTION_STARTING",
  ]);

  function startingStatus(status) {
    return {
      ...(status || {}),
      state: "CORE_STARTING",
      title: "正在启动机器人",
      message: "正在准备机器人功能，请稍候。",
      busy: true,
      online: false,
      can_start: false,
      can_stop: false,
      error: null,
      environment: status?.environment || {},
      runtime: status?.runtime || {},
    };
  }

  function reconcileStartPending(status, {optimistic = false} = {}) {
    const current = status?.state || "STOPPED";
    if (state.startPreparing && ["STOPPED", "LICENSE_READY"].includes(current)
      && status?.environment?.ready && !status?.error) {
      const loggedIn = status.runtime?.account_status_available !== false
        && status.runtime?.wechat_logged_in !== false && Boolean(status.runtime?.wechat_identity);
      return {...startingStatus(status),
        title: loggedIn ? "微信已登录，正在确认启动" : "正在准备启动机器人",
        message: loggedIn ? "正在核对当前账号与授权，确认后会继续启动，无需再次点击启动。" : "正在检查授权与微信连接，请按提示完成确认。"};
    }
    if (status?.start_pending === true) {
      state.startPending = false;
      return status;
    }
    if (!optimistic && Object.hasOwn(status || {}, "start_pending") && !state.startPreparing) {
      state.startPending = false;
      return status;
    }
    if (!state.startPending) return status;
    if (!optimistic && current === "LICENSE_READY" && status?.runtime?.connection_ready && !status?.busy && !state.startPreparing) {
      state.startPending = false;
      return status;
    }
    if (["STOPPED", "LICENSE_READY"].includes(current) && status?.environment?.ready && !status?.error) {
      return startingStatus(status);
    }
    if (!STARTUP_STATES.has(current)) state.startPending = false;
    return status;
  }

  function renderStatus(rawStatus, {optimistic = false} = {}) {
    renderRuntimeEnvironment(rawStatus?.runtime_environment);
    if (!optimistic) {
      state.lastRuntimeStatus = rawStatus;
      const stopped = ["STOPPED", "LICENSE_READY", "LICENSE_PAUSED", "ERROR", "STOP_WAIT_WECHAT"].includes(rawStatus?.state);
      // A status read may finish before the stop request's own response.
      if (!state.stopRequestPending && (rawStatus?.state === "STOPPING"
        || (stopped && !rawStatus?.start_pending && !rawStatus?.busy))) {
        state.stopPending = false;
      }
    }
    const wasOnline = Boolean(state.status?.online);
    const wasAccountUnavailable = state.status?.runtime?.account_status_available === false;
    const status = reconcileStartPending(rawStatus, {optimistic});
    state.status = status;
    subscription.updateRuntime(status);
    const runtime = status.runtime || {};
    const environment = status.environment || {};
    const current = status.state || "STOPPED";
    const online = Boolean(status.online);
    const runtimeEnvironmentBlocked = status.runtime_environment?.ready === false && !online && !status.can_stop;
    const licenseWaiting = ["LICENSE_READY", "LICENSE_PAUSED"].includes(current);
    const waiting = current === "LICENSE_PAUSED" || ["WAITING_WECHAT", "VERIFYING_CONNECTION", "STOP_WAIT_WECHAT"].includes(current);
    const problem = current === "ERROR";
    const active = !licenseWaiting && !["STOPPED", "ERROR"].includes(current);
    const starting = state.startPending || ["CORE_STARTING", "CORE_READY", "CONNECTION_STARTING"].includes(current);
    const accountStatusAvailable = runtime.account_status_available !== false;
    if (!wasAccountUnavailable && !accountStatusAvailable) suspendHistoryReads();
    const wechatLoggedIn = accountStatusAvailable && Boolean(runtime.wechat_identity);
    if (!accountStatusAvailable && ((state.agentSchedules || []).length
      || $("#scheduledTaskRuns").dataset.agentAccount)) invalidateAgentSchedules();
    const confirmingConnection = !status.error && ((current === "VERIFYING_CONNECTION" && !wechatLoggedIn)
      || (current === "RUNNING" && !online && !accountStatusAvailable));
    contactProfile.updateAccount(accountStatusAvailable ? String(runtime.wechat_identity || "").trim() : "");
    const coreStarted = Boolean(runtime.engine_ready);
    const messageConnected = online || Boolean(runtime.connection_ready && runtime.hook_ready
      && wechatLoggedIn && runtime.upstream_connected && runtime.heartbeat_fresh);
    const connectionProgress = wechatLoggedIn && active && !messageConnected && !status.error
      && !["STOPPING", "STOP_WAIT_WECHAT"].includes(current)
      ? !runtime.connection_ready || !runtime.hook_ready
        ? {label: "确认微信连接", message: "已确认微信账号，正在重新检查微信连接，恢复后会自动继续。"}
        : !coreStarted
          ? {label: "等待功能就绪", message: "微信已登录，正在等待机器人功能就绪，完成后会自动建立消息连接。"}
          : !runtime.upstream_connected
            ? {label: "建立消息连接", message: "微信已登录，机器人功能已就绪，正在建立消息连接。"}
            : {label: "确认消息通信", message: "消息连接已建立，正在确认通信状态，完成后会自动变为可用。"}
      : null;
    const verifyingLoggedIn = connectionProgress && ["VERIFYING_CONNECTION", "RUNNING"].includes(current);
    // The backend verifies both the entitlement and the current WeChat account.
    // Preview fixtures without this field continue to use their runtime identity.
    if (Object.hasOwn(status, "history_account")) {
      state.historyAccessAccount = String(status.history_account || "").trim();
    }
    // A session-aware bridge must revalidate even if the same account logs back in.
    // Legacy bridges can only suspend reads while the account probe is pending.
    const historyAccount = !accountStatusAvailable && current !== "LICENSE_PAUSED"
      ? (state.historySession ? "" : state.historyAccount)
      : state.historyAccessAccount === undefined
      ? (accountStatusAvailable ? String(runtime.wechat_identity || "").trim() : state.historyAccount)
      : (wechatLoggedIn && String(runtime.wechat_identity).trim() === state.historyAccessAccount ? state.historyAccessAccount : "");

    const accountSession = String(runtime.account_session || "");
    if (historyAccount !== state.historyAccount || ((state.historySession || accountSession) && accountSession !== state.historySession)) {
      if (state.historyAccount || state.historySession) coreSettings.accountChanged();
      if (state.featureDetail?.account_scoped && $("#featurePageFrame")) {
        // Destroy both frames, including outstanding requests and their drafts, on a new login.
        state.featurePageLoad += 1;
        state.featureLoad += 1;
        state.featurePageDirty = state.featurePageBusy = false;
        state.selectedFeature = "";
        state.featureDetail = null;
        $("#featureDetail").classList.remove("native-page", "has-reference");
        const notice = document.createElement("p");
        notice.className = "empty-state";
        notice.textContent = "微信登录状态已变化，原页面已关闭。请核对账号后重新打开该功能。";
        $("#featureDetail").replaceChildren(notice);
      }
      state.historySession = accountSession;
      state.historyAccount = historyAccount;
      if (typeof moments !== "undefined") moments.reset();
      invalidateHistoryState();
      renderHistoryAccountGate(historyAccount);
      invalidateScheduledContext();
      if (state.activePage === "schedules") void loadSchedules();
      if (state.activePage === "history") {
        if (historyAccount) void loadConversations({silent: true, refreshGroups: true});
      }
    }
    // An unavailable probe is not an account change. Keep configuration drafts
    // read-only until identity returns; confirmed logout/access loss clears them.
    const chatAccountChanged = updateChatManagementAccount(
      historyAccount, !accountStatusAvailable && current !== "LICENSE_PAUSED",
    );
    if ((chatAccountChanged && state.activePage === "groups")
        || (wasAccountUnavailable && accountStatusAvailable
            && (state.activePage !== "history" || state.historyReadyAccount !== historyAccount))) {
      void refreshVisibleChatData().catch(reportError);
    }
    setHistoryActionsEnabled(
      wechatLoggedIn && Boolean(historyAccount) && state.historyReadyAccount === historyAccount
    );

    // Details prefetched while the engine is starting can carry a stale
    // offline flag. Once the run center confirms the robot is online, force
    // the visible feature to read its live state again without touching a
    // user's unsaved draft.
    if (
      !wasOnline
      && online
      && state.activePage === "features"
      && state.selectedFeature
      && !state.featureDirty
      && !state.featureSaving
      && !$("#featurePageFrame")?.getAttribute("src")
    ) {
      state.featurePrefetch += 1;
      state.featureDetails = {};
      state.featuresEngineOnline = true;
      void openFeature(state.selectedFeature, false, true);
    }

    $("#stateTitle").textContent = runtimeEnvironmentBlocked ? "运行环境未就绪" : confirmingConnection ? "正在确认连接"
      : verifyingLoggedIn ? (coreStarted ? "微信已登录，正在连接消息服务" : "微信已登录，正在启动机器人功能") : status.title;
    $("#stateMessage").textContent = runtimeEnvironmentBlocked ? "请先完成上方的运行环境安装，再启动机器人。" : current === "STOP_WAIT_WECHAT"
      ? "关闭微信后会自动完成停止，也可再次点击“停止运行”立即结束机器人服务。"
      : confirmingConnection ? "微信连接状态暂时无法确认，正在重新检测。"
      : verifyingLoggedIn ? connectionProgress.message
      : current === "LICENSE_PAUSED" ? subscription.formatMessage?.(undefined, status.message) || status.message : status.message;
    const accountDisplay = !accountStatusAvailable ? (active || runtime.connection_ready ? "正在确认微信连接…" : "尚未连接")
      : runtime.wechat_identity ? `已登录：${runtime.wechat_identity}` : "尚未连接";
    const accountEl = $("#accountText");
    if (accountEl) {
      accountEl.textContent = accountDisplay;
      accountEl.title = accountDisplay;
    }
    $("#lastCheckText").textContent = `检查于 ${new Date().toLocaleTimeString("zh-CN", {hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false})}`;

    const global = $("#globalStatus");
    const statusBadgeClass = `status-badge ${online ? "online" : problem ? "error" : waiting ? "warning" : "checking"}`;
    const statusLabel = online ? "机器人可用" : problem ? "需要处理" : confirmingConnection ? "正在确认连接" : verifyingLoggedIn ? connectionProgress.label : waiting ? status.title : active ? (current === "STOPPING" ? "正在停止" : "正在启动") : environment.ready ? "等待启动" : "环境未就绪";
    global.className = statusBadgeClass;
    const globalMarkup = `<span></span>${escapeHtml(statusLabel)}`;
    if (global.innerHTML !== globalMarkup) global.innerHTML = globalMarkup;
    const homeTone = online ? "success" : problem ? "error" : waiting || !environment.ready ? "warning" : "neutral";
    const homeBotName = $("#homeBotName");
    if (homeBotName) homeBotName.textContent = $("#brandName")?.textContent || "WxRebot";
    const homeBotDot = $("#homeBotDot");
    if (homeBotDot) homeBotDot.dataset.tone = homeTone;
    const homeNavStatusDot = $("#homeNavStatusDot");
    if (homeNavStatusDot) homeNavStatusDot.dataset.tone = homeTone;
    const sideDot = $("#sideHealthDot");
    sideDot.className = `health-dot ${online ? "online" : problem ? "error" : waiting || !environment.ready ? "warning" : ""}`;
    const sideHealthLabel = online ? "机器人在线" : problem ? "需要处理" : confirmingConnection ? "正在确认连接" : verifyingLoggedIn ? connectionProgress.label : waiting ? "等待操作" : active ? (current === "STOPPING" ? "正在停止" : "正在启动") : "当前未运行";
    $("#sideHealthText").textContent = sideHealthLabel;
    const sideHealth = $(".sidebar-health");
    if (sideHealth) sideHealth.title = sideHealthLabel;
    const brandBlock = $(".brand-block");
    if (brandBlock) brandBlock.title = `${$("#brandName")?.textContent || "WxRebot"} · ${sideHealthLabel}`;

    const orbit = $("#statusOrbit");
    orbit.dataset.state = online ? "online" : problem ? "error" : waiting || confirmingConnection ? "waiting" : status.busy || active ? "starting" : "stopped";
    const homeStatusIcon = $("#homeStatusIcon");
    if (homeStatusIcon) {
      const loading = !online && !problem && !waiting && (status.busy || active);
      homeStatusIcon.className = `home-status-icon ${problem ? "problem" : waiting ? "waiting" : online ? "online" : "checking"}${loading ? " loading" : ""}`;
      if (online || problem || waiting) {
        homeStatusIcon.textContent = online ? "✓" : "!";
      } else {
        const symbol = loading ? "i-refresh" : "i-play";
        // Preserve the SVG across status polls so its animation stays smooth.
        if (homeStatusIcon.querySelector("use")?.getAttribute("href") !== `#${symbol}`) {
          homeStatusIcon.innerHTML = icon(symbol);
        }
      }
    }
    const primary = $("#primaryAction");
    const stopMode = !status.can_start && (status.can_stop || online);
    const cancelStart = stopMode && status.start_pending && !online;
    const verificationStop = current === "VERIFYING_CONNECTION" && status.can_stop
      && !status.start_pending;
    const stopping = state.stopPending || current === "STOPPING";
    const primaryLabel = stopping ? "正在停止…" : cancelStart ? "取消启动"
      : stopMode ? (verificationStop ? "停止机器人" : "停止运行") : starting ? "启动中…" : "启动";
    const primarySymbol = stopping || (starting && !cancelStart) ? "i-refresh" : stopMode ? "i-stop" : "i-play";
    if (primary.querySelector("use")?.getAttribute("href") !== `#${primarySymbol}`
      || primary.querySelector("span")?.textContent !== primaryLabel) {
      primary.innerHTML = `${icon(primarySymbol)}<span>${primaryLabel}</span>`;
    }
    primary.dataset.action = stopMode ? "stop" : "start";
    primary.disabled = Boolean(state.startPreparing || state.stopPending
      || (status.busy && !cancelStart && !verificationStop))
      || (!status.can_start && !status.can_stop)
      || (state.mandatoryUpdate && !stopMode);
    primary.setAttribute("aria-busy", String(Boolean(status.busy || state.stopPending)));
    primary.setAttribute("aria-label", primaryLabel);
    primary.title = current === "STOP_WAIT_WECHAT" ? "立即停止机器人，保留微信窗口"
      : cancelStart ? "取消本次启动，停止机器人功能" : stopMode ? "安全停止机器人" : primaryLabel;
    const stopRetainedConnection = $("#stopRetainedConnection");
    const canStopRetainedConnection = licenseWaiting && status.can_start && status.can_stop && !status.busy;
    stopRetainedConnection.hidden = !canStopRetainedConnection;
    stopRetainedConnection.disabled = !canStopRetainedConnection;

    const alert = $("#environmentAlert");
    alert.hidden = Boolean(environment.ready);
    if (!environment.ready) {
      $("#environmentCode").textContent = environment.code || "11001";
      $("#environmentTitle").textContent = environment.title || "微信环境未就绪";
      $("#environmentMessage").textContent = environment.message || "请完成微信安装后重新检测。 ";
      $("#environmentSolutions").innerHTML = (environment.solutions || []).map((item) => `<li>${escapeHtml(item)}</li>`).join("");
    }

    const errorPanel = $("#errorPanel");
    errorPanel.hidden = !status.error;
    if (status.error) {
      $("#errorTitle").textContent = status.error.title;
      $("#errorMessage").textContent = status.error.message;
      $("#errorCode").textContent = status.error.code;
      $("#errorSolutions").innerHTML = (status.error.solutions || []).map((item) => `<li>${escapeHtml(item)}</li>`).join("");
    }

    setStage($("#stageEnvironment"), environment.ready ? "done" : "problem", environment.ready ? "已通过" : "未通过");
    setStage($("#stageCore"), coreStarted ? "done" : active ? "current" : "", coreStarted ? "已就绪" : confirmingConnection ? "状态待确认" : active ? "启动中" : "未启动");
    const connectionStarting = current === "CONNECTION_STARTING";
    const connectionWaiting = ["WAITING_WECHAT", "VERIFYING_CONNECTION"].includes(current);
    const connectionRetained = licenseWaiting && runtime.connection_ready;
    const connectionMode = messageConnected ? "done" : confirmingConnection || connectionWaiting || connectionStarting || wechatLoggedIn || connectionRetained ? "current" : problem && coreStarted ? "problem" : "";
    setStage($("#stageConnection"), connectionMode, messageConnected ? "已连接" : confirmingConnection ? "确认中" : connectionProgress ? connectionProgress.label : wechatLoggedIn ? (active ? "连接中" : "待启动") : connectionRetained ? "连接已保留" : connectionStarting ? "正在打开" : connectionWaiting ? "连接中" : problem && coreStarted ? "未完成" : "未连接");

    $("#signalWechat").textContent = environment.ready ? "版本兼容" : "未就绪";
    const wechatConnection = !accountStatusAvailable && (active || runtime.connection_ready) ? "状态待确认" : runtime.hook_ready || wechatLoggedIn ? "已连接" : "待连接";
    $("#signalWechatDetail").textContent = environment.ready ? `${environment.version || "已检测"} · ${wechatConnection}` : "请安装或重新选择微信";
    $("#signalCore").textContent = runtime.engine_ready ? "运行正常" : confirmingConnection ? "状态待确认" : active ? "正在启动" : "未启动";
    $("#signalMessage").textContent = online ? "通信正常" : confirmingConnection ? "正在确认连接" : connectionProgress ? connectionProgress.label : wechatLoggedIn ? (active ? (coreStarted ? "正在连接消息服务" : "已登录，功能启动中") : "微信已登录，机器人未启动") : connectionRetained ? "连接已保留" : runtime.connection_ready ? "正在确认" : "未连接";
    $("#wechatPath").textContent = environment.path || "尚未选择";
  }

  async function refreshStatus() {
    if (state.polling) return;
    state.polling = true;
    const revision = state.startActionRevision;
    try {
      const status = await api("get_status");
      // A read started before the current action cannot restore its old idle state.
      if (revision === state.startActionRevision) renderStatus(status);
    } catch (error) {
      reportError(error);
    } finally {
      state.polling = false;
    }
  }

  async function runPrimaryAction() {
    if (state.restorePending) { toast("备份已恢复，请先到系统设置重新读取恢复结果。", "error"); return; }
    const button = $("#primaryAction");
    const action = button.dataset.action === "stop" ? "stop" : "start";
    const cancelStart = action === "stop" && state.status?.start_pending && state.status?.can_stop;
    const verificationStop = action === "stop" && state.status?.state === "VERIFYING_CONNECTION"
      && state.status?.can_stop && !state.status?.start_pending;
    if (state.startPreparing || state.stopPending
      || (state.status?.busy && !cancelStart && !verificationStop)) return;
    if (action === "start" && state.status?.start_pending) return;
    if (action === "stop" && !cancelStart && (["STOP_WAIT_WECHAT", "LICENSE_READY", "LICENSE_PAUSED"].includes(state.status?.state)
      || ["13001", "13002", "13008"].includes(state.status?.error?.code))) {
      runForceStop();
      return;
    }
    button.disabled = true;
    state.startActionRevision += 1;
    state.startPreparing = action === "start";
    state.stopPending = action === "stop";
    state.stopRequestPending = action === "stop";
    if (state.startPreparing || state.stopPending) {
      renderStatus(state.lastRuntimeStatus || state.status, {optimistic: true});
    }
    try {
      if (action === "start" && !await subscription.beforeStart()) return;
      if (action === "start") {
        state.startPending = true;
        renderStatus(startingStatus(state.lastRuntimeStatus || state.status), {optimistic: true});
      }
      const result = await api(action === "stop" ? "stop_robot" : "start_robot");
      if (action === "stop" && result?.accepted === false) {
        throw new Error("停止请求未被接受，请稍后重试。");
      }
      if (action === "start" && result?.accepted === false) {
        state.startPending = false;
        await refreshStatus();
      }
      window.setTimeout(refreshStatus, 250);
    } catch (error) {
      if (action === "start") state.startPending = false;
      if (action === "stop") state.stopPending = false;
      reportError(error);
      await refreshStatus();
    } finally {
      state.startPreparing = false;
      state.stopRequestPending = false;
      state.startActionRevision += 1;
      renderStatus(state.startPending ? state.status : state.lastRuntimeStatus || state.status, {optimistic: true});
    }
  }

  function runForceStop() {
    confirmAction({
      title: "停止运行？",
      message: "将立即结束机器人功能和消息连接，保留微信窗口。正在处理的消息可能会中断。",
      confirmText: "停止运行",
      pendingText: "正在停止…",
      onConfirm: async () => {
        if (state.stopPending) return;
        state.stopPending = true;
        state.stopRequestPending = true;
        state.startActionRevision += 1;
        renderStatus(state.status, {optimistic: true});
        try {
          const result = await api("force_stop_robot");
          if (result?.accepted === false) throw new Error(result.message || "正在处理上一个操作。 ");
          window.setTimeout(refreshStatus, 150);
        } catch (error) {
          state.stopPending = false;
          throw error;
        } finally {
          state.stopRequestPending = false;
          state.startActionRevision += 1;
          renderStatus(state.lastRuntimeStatus || state.status, {optimistic: true});
        }
      },
    });
  }

  async function checkEnvironment() {
    const revision = state.startActionRevision;
    try {
      const status = await api("check_environment");
      if (revision === state.startActionRevision) renderStatus(status);
    } catch (error) { reportError(error); }
  }

  async function chooseWechat() {
    const revision = state.startActionRevision;
    try {
      const result = await api("select_wechat", "");
      if (!result?.cancelled) {
        if (revision === state.startActionRevision) renderStatus(result);
        toast("微信路径已保存。 ");
      }
    } catch (error) { reportError(error); }
  }

  const PAGE_TITLES = {
    home: "运行中心", features: "功能中心", groups: "群聊&私聊配置", history: "消息中心", moments: "朋友圈",
    schedules: "定时任务", activity: "运行记录", settings: "机器人总设置", help: "帮助", subscription: "订阅与授权",
  };

  const SETTINGS_SECTIONS = new Set(["model", "core", "search", "skin", "system"]);

  const retainedPageScroll = new Map(["groups", "history", "schedules", "activity"].map(page => [page, 0]));

  async function navigate(page) {
    if (state.restorePending && page !== "settings") { toast("备份已恢复，请先重新读取恢复结果。", "error"); return; }
    if (!PAGE_TITLES[page] || state.featureSaving || state.featurePageBusy || state.scheduledBusy || coreSettings.busy) return;
    if (page !== state.activePage && coreSettings.guard(() => navigate(page))) return;
    if (page !== state.activePage && (state.featureDirty || state.featurePageDirty)) { discardFeatureChanges(() => navigate(page)); return; }
    if (page !== state.activePage && guardProviderDraft(() => navigate(page))) return;
    if (page !== state.activePage && state.activePage === "schedules" && guardScheduledDraft(() => navigate(page))) return;
    const leavingGroupManagement = state.activePage === "groups" && page !== "groups";
    const content = $(".content-scroll");
    if (content && retainedPageScroll.has(state.activePage)) retainedPageScroll.set(state.activePage, content.scrollTop);
    if (state.activePage === "settings" && page !== "settings") {
      clearProviderTest();
      clearProviderModels();
    }
    if (state.activePage === "moments" && page !== "moments") moments.leave();
    state.activePage = page;
    if (leavingGroupManagement) {
      window.clearTimeout(state.groupRefreshRetryTimer);
      state.groupRefreshRetryTimer = 0;
      state.groupMemberLoad += 1;
      clearPendingGroupMemberLoading();
    }
    syncGroupPolicyPolling();
    $$(".nav-item").forEach((item) => item.classList.toggle("active", item.dataset.page === page));
    $$(".page").forEach((item) => item.classList.toggle("active", item.id === `page-${page}`));
    $("#pageTitle").textContent = PAGE_TITLES[page];
    $("#defaultTopActions").hidden = page === "schedules";
    $("#scheduleTopActions").hidden = page !== "schedules";
    document.title = `${PAGE_TITLES[page]} · WxRebot`;
    if (content) {
      content.classList.toggle("history-active", page === "history");
      content.classList.toggle("split-active", new Set(["home", "features", "groups", "history", "moments"]).has(page));
      content.scrollTop = retainedPageScroll.get(page) || 0;
    }
    if (page !== "history") {
      const ctxMenu = $("#historyContextMenu");
      if (ctxMenu) ctxMenu.hidden = true;
      const profileCard = $("#senderProfileCard");
      if (profileCard) profileCard.hidden = true;
    }
    if (page === "moments") void moments.enter();
    await subscription.onNavigate(page);
    if (page === "home") void loadRuntimeAlerts();
    if (page === "features" && !state.featuresLoaded) await loadFeatures();
    if (page === "features" && state.imageServiceChoicesStale) {
      state.imageServiceChoicesStale = false;
      if (state.selectedFeature) await openFeature(state.selectedFeature, false, true);
    }
    if (page === "groups") {
      if (state.chatManagementTab === "groups") {
        if (!state.groupsLoaded) await loadGroups(true);
        if (state.groupInspectorView === "members" && state.selectedGroup
            && !state.groupMembers[state.selectedGroup]) renderGroupInspector();
      }
      if (state.chatManagementTab === "private") {
        if (!state.contactsLoaded) await loadContacts(false);
      }
    }
    if (page === "history") {
      // Navigation only reveals the retained page. Polling and explicit refresh
      // update its data without making tab switches depend on another read.
      if (!state.historyAccount || state.historyReadyAccount !== state.historyAccount) {
        if (!state.historyConversationsLoading) {
          await loadConversations({refreshGroups: true});
        }
      }
    }
    if (page === "schedules") {
      if (!state.scheduledContext || state.scheduledContext.loading || state.scheduledContext.readFailed
          || (state.historyAccount && state.scheduledContext.account_id !== state.historyAccount)) {
        await loadSchedules({background: true});
      }
      if (state.scheduledReturnDraft && state.scheduledEditor) {
        state.scheduledReturnDraft = false;
        renderScheduledEditor();
      }
    }
    if (page === "activity") await loadActivity({initialOnly: true});
    if (page === "help") {
      if (!state.featuresLoaded) await loadFeatures();
      renderHelp();
    }
    if (page === "settings") {
      setSettingsSection(state.settingsSection);
    }
  }

  async function openModelSettings() {
    await navigate("settings");
    if (state.activePage === "settings") selectSettingsSection("model");
  }

  async function copyText(value, label = "群标识") {
    const text = String(value || "");
    if (!text) return;
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(text);
      else throw new Error("clipboard unavailable");
    } catch (_error) {
      const input = document.createElement("textarea");
      input.value = text;
      input.setAttribute("readonly", "");
      input.style.position = "fixed";
      input.style.opacity = "0";
      document.body.append(input);
      input.select();
      let copied = false;
      try { copied = document.execCommand("copy"); } catch (_copyError) { copied = false; }
      finally { input.remove(); }
      if (!copied) { toast(`复制失败，请手动选择${label}复制。`, "error"); return false; }
    }
    toast(`${label}已复制。`);
    return true;
  }

  async function refreshVisibleChatData() {
    if (document.visibilityState === "hidden") return;
    if (state.activePage === "groups") {
      if (state.chatManagementTab === "groups" && !state.groupsLoaded) await loadGroups(false, {background: true});
      if (state.chatManagementTab === "private" && !state.contactsLoaded) await loadContacts(false, {background: true});
      return;
    }
    if (state.activePage === "schedules") {
      await loadSchedules({background: true});
      return;
    }
    if (state.activePage === "activity") {
      await loadActivity({background: true});
      return;
    }
    if (state.activePage !== "history" || state.historyPolling || state.historyLoadingOlder
        || state.historyConversationsLoading || state.historyMessagesLoading) return;
    state.historyPolling = true;
    try {
      await loadConversations({silent: true, forceRefresh: true});
    } finally {
      state.historyPolling = false;
    }
  }

  let modalResolve = null;
  function syncShellInteractivity() {
    const shell = $(".app-shell");
    const inert = Boolean(state.updateInstalling
      || !$("#modalBackdrop").hidden || !$("#onboardingBackdrop").hidden);
    if (shell && shell.inert !== inert) shell.inert = inert;
  }

  function managerCloseState({ignoreModalBusy = false} = {}) {
    return {
      dirty: Boolean(state.featureDirty || state.featurePageDirty || state.providerDirty || state.webSearchDirty
        || state.scheduledDirty || coreSettings.dirty || moments.dirty || hasChatDrafts()),
      busy: Boolean(state.featureSaving || state.featurePageBusy || state.webSearchSaving || state.scheduledBusy
        || coreSettings.busy || moments.busy || isProviderSaving() || isPrivatePolicySaving() || state.historyExporting
        || state.startPreparing || state.startPending || state.stopPending
        || state.stopRequestPending || state.status?.busy || state.restoreRefreshing
        || (!ignoreModalBusy && $("#modalBackdrop")?.dataset.busy === "true")),
      updating: Boolean(state.updateInstalling),
    };
  }

  function confirmAction({title, message, subject = null, confirmText = "确认", cancelText = "取消", pendingText = "处理中…", pendingMessage = "", statusText = "", indeterminate = false, hideConfirm = false, field = null, intent = "danger", dismissible = true, onConfirm, onCancel, onOpen}) {
    const backdrop = $("#modalBackdrop");
    const cancel = $("#modalCancel");
    const confirm = $("#modalConfirm");
    const status = $("#modalStatus");
    const statusLabel = $("#modalStatusText");
    $("#modalTitle").textContent = title;
    $("#modalSubject").hidden = !subject;
    $("#modalSubjectLabel").textContent = subject?.label || "";
    $("#modalSubjectValue").textContent = subject?.value || "";
    $("#modalMessage").textContent = message;
    confirm.hidden = Boolean(hideConfirm);
    confirm.textContent = confirmText;
    cancel.textContent = cancelText;
    confirm.className = `button ${["primary", "secondary", "danger"].includes(intent) ? intent : "danger"}`;
    const fieldControl = field?.type === "select"
      ? `<select id="modalInput">${(field.options || []).map((option) => `<option value="${escapeHtml(option.value)}" ${String(option.value) === String(field.value ?? "") ? "selected" : ""}>${escapeHtml(option.label)}</option>`).join("")}</select>`
      : (field ? `<input id="modalInput" type="${escapeHtml(field.type || "text")}" value="${escapeHtml(field.value || "")}">` : "");
    $("#modalField").innerHTML = field ? `<label class="modal-field"><span>${escapeHtml(field.label)}</span>${fieldControl}</label>` : "";
    if (status && statusLabel) {
      statusLabel.textContent = statusText || "";
      status.hidden = !statusText;
    }
    $("#modalProgress").hidden = !indeterminate;
    $("#modalProgressBar").style.width = indeterminate ? "36%" : "0%";
    $("#modalProgressBar").classList.toggle("is-indeterminate", Boolean(indeterminate));
    $("#modalError").hidden = true;
    $("#modalError").textContent = "";
    backdrop.dataset.busy = "false";
    backdrop.hidden = false;
    const body = $("#modalBody");
    body.scrollTop = 0;
    const updateScrollFocus = () => { body.tabIndex = body.scrollHeight > body.clientHeight ? 0 : -1; };
    updateScrollFocus();
    cancel.disabled = false;
    confirm.disabled = Boolean(hideConfirm);
    let complete;
    let fail;
    const completed = new Promise((resolve, reject) => { complete = resolve; fail = reject; });
    const restoreFocus = document.activeElement;
    syncShellInteractivity();
    // Login returns from another window; do not leave Enter focused on Cancel.
    if (dismissible) cancel.focus();
    else body.focus();
    let cleanup = null;
    const runCleanup = () => {
      const fn = cleanup;
      cleanup = null;
      if (typeof fn === "function") fn();
    };
    const close = () => {
      runCleanup();
      backdrop.hidden = true;
      if (status) status.hidden = true;
      $("#modalProgress").hidden = true;
      $("#modalProgressBar").style.width = "0%";
      $("#modalProgressBar").classList.remove("is-indeterminate");
      confirm.hidden = false;
      syncShellInteractivity();
      restoreFocus?.focus();
    };
    let settled = false;
    const settle = (ok, {error = null} = {}) => {
      if (settled) return false;
      settled = true;
      backdrop.dataset.busy = "false";
      close();
      if (error) fail(error);
      else complete(ok);
      return true;
    };
    modalResolve = async (confirmed, {implicit = false} = {}) => {
      if (settled || backdrop.dataset.busy === "true" || (implicit && !dismissible)) return;
      if (!confirmed) {
        settled = true;
        close();
        try { await onCancel?.(); }
        finally { complete(false); }
        return;
      }
      if (hideConfirm) return;
      backdrop.dataset.busy = "true";
      confirm.disabled = true;
      confirm.textContent = pendingText;
      cancel.disabled = true;
      $("#modalError").hidden = true;
      if (pendingMessage) $("#modalMessage").textContent = pendingMessage;
      try {
        await onConfirm(field ? $("#modalInput").value : undefined);
        settled = true;
        close();
        complete(true);
      } catch (error) {
        const product = error?.product;
        const detail = product
          ? `${product.message || product.title || "操作未完成"}${product.code ? `（错误码 ${product.code}）` : ""}`
          : (error?.message || "操作未完成，请稍后重试。 ");
        $("#modalMessage").textContent = message;
        $("#modalError").textContent = detail;
        $("#modalError").hidden = false;
        updateScrollFocus();
        reportError(error);
      } finally {
        backdrop.dataset.busy = "false";
        confirm.disabled = Boolean(hideConfirm);
        confirm.textContent = confirmText;
        cancel.disabled = false;
      }
    };
    if (typeof onOpen === "function") {
      const teardown = onOpen({
        isClosed: () => settled,
        setStatus: (text) => {
          if (settled || !status || !statusLabel) return;
          statusLabel.textContent = text || "";
          status.hidden = !text;
          updateScrollFocus();
        },
        setError: (text) => {
          if (settled) return;
          $("#modalError").textContent = text || "";
          $("#modalError").hidden = !text;
          updateScrollFocus();
        },
        resolve: () => settle(true),
        reject: (error) => settle(false, {error}),
      });
      if (typeof teardown === "function") {
        if (settled) teardown();
        else cleanup = teardown;
      }
    }
    return completed;
  }

  function requiredValues(form) {
    const missing = $$('[required]', form).find((input) => !input.value.trim());
    if (missing) { missing.focus(); toast("请填写所有必填项。 ", "error"); return false; }
    return true;
  }

  function readHomeSetupAlertDismissals() {
    try {
      const saved = JSON.parse(window.localStorage.getItem(HOME_SETUP_DISMISSALS_STORAGE_KEY) || "[]");
      return new Set(Array.isArray(saved) ? saved.filter((item) => typeof item === "string") : []);
    } catch (_error) {
      return new Set();
    }
  }

  function renderHomeSetupAlerts() {
    const container = $("#homeSetupAlerts");
    if (!container) return;
    const services = state.bootstrap?.providers;
    if (!Array.isArray(services)) {
      container.replaceChildren();
      delete container.dataset.reminders;
      container.hidden = true;
      return;
    }
    const configured = services.filter((service) => service?.configured);
    const chatServices = configured.filter((service) => (service.service_kind || "chat") === "chat");
    const defaultReplyService = chatServices.find((service) => service.is_default);
    const hasReplyModel = Boolean(defaultReplyService);
    const visionService = chatServices.find((service) =>
      Array.isArray(service.modalities) && service.modalities.includes("image"));
    const hasImageUnderstanding = Boolean(visionService);
    const imageService = configured.find((service) => service.service_kind === "image");
    const hasImageModel = Boolean(imageService);
    const vectorService = configured.find((service) => service.service_kind === "embedding");
    const hasVectorModel = Boolean(vectorService);

    const shortModelName = (service, fallback) => {
      const raw = String(service?.model || service?.name || "").trim();
      if (!raw) return fallback;
      const tail = raw.includes("/") ? raw.split("/").pop() : raw;
      return tail || raw;
    };
    const setCap = (valueSel, dotSel, text, tone) => {
      const valEl = $(valueSel);
      if (valEl) {
        valEl.textContent = text;
        valEl.title = text;
        valEl.dataset.tone = tone;
      }
      const dotEl = $(dotSel);
      if (dotEl) dotEl.dataset.tone = tone;
    };
    setCap("#homeCapReplyValue", "#homeCapReplyDot", hasReplyModel ? shortModelName(defaultReplyService, "已配置") : "未配置", hasReplyModel ? "success" : "error");
    setCap("#homeCapVisionValue", "#homeCapVisionDot", hasImageUnderstanding ? "已支持" : "未配置", hasImageUnderstanding ? "success" : "warning");
    setCap("#homeCapImageValue", "#homeCapImageDot", hasImageModel ? shortModelName(imageService, "已配置") : "未配置", hasImageModel ? "success" : "neutral");
    setCap("#homeCapVectorValue", "#homeCapVectorDot", hasVectorModel ? shortModelName(vectorService, "已配置") : "未配置", hasVectorModel ? "success" : "neutral");

    const readyCount = [hasReplyModel, hasImageUnderstanding, hasImageModel, hasVectorModel].filter(Boolean).length;
    const modelsTone = !hasReplyModel ? "error" : readyCount === 4 ? "success" : "warning";
    const modelsBadge = $("#homeModelsBadge");
    if (modelsBadge) {
      modelsBadge.dataset.tone = modelsTone;
      modelsBadge.innerHTML = `<span></span>${readyCount} / 4 已就绪`;
    }
    const modelsDot = $("#homeNavModelsDot");
    if (modelsDot) modelsDot.dataset.tone = modelsTone;

    const reminders = [
      !hasReplyModel && {
        id: "reply-model",
        priority: 1,
        title: "未配置回复模型",
        message: "配置一个可用的回复模型后，机器人才能回答消息。",
      },
      hasReplyModel && !hasImageUnderstanding && {
        id: "image-understanding",
        priority: 2,
        title: "未配置图片理解（多模态）模型",
        message: "当前没有支持图片输入的聊天模型，机器人无法理解收到的图片。",
      },
      !hasImageModel && {
        id: "image-generation",
        priority: 3,
        title: "未配置生图模型",
        message: "需要图片生成时，请在模型服务中添加图片模型。",
      },
      !hasVectorModel && {
        id: "vector-model",
        priority: 4,
        title: "未配置向量模型",
        message: "向量检索相关功能需要单独配置向量模型。",
      },
    ].filter((item) => item && !state.dismissedHomeSetupAlerts.has(item.id));
    const signature = reminders.map((item) => item.id).join(",");
    if (container.dataset.reminders === signature) return;
    container.dataset.reminders = signature;
    container.innerHTML = reminders.map((item) => `
      <article class="home-setup-alert" data-priority="${item.priority}">
        <span class="home-setup-alert-icon" aria-hidden="true">!</span>
        <div class="home-setup-alert-copy"><strong>${escapeHtml(item.title)}</strong><p>${escapeHtml(item.message)}</p></div>
        <div class="home-setup-alert-actions">
          <button class="button secondary small" type="button" data-home-setup-configure>去配置</button>
          <button class="button ghost small" type="button" data-home-setup-dismiss="${escapeHtml(item.id)}">不再提示</button>
        </div>
      </article>`).join("");
    container.hidden = reminders.length === 0;
    $$('[data-home-setup-configure]', container).forEach((button) => button.addEventListener("click", openModelSettings));
    $$('[data-home-setup-dismiss]', container).forEach((button) => button.addEventListener("click", () => {
      state.dismissedHomeSetupAlerts.add(button.dataset.homeSetupDismiss);
      try {
        window.localStorage.setItem(
          HOME_SETUP_DISMISSALS_STORAGE_KEY,
          JSON.stringify([...state.dismissedHomeSetupAlerts]),
        );
      } catch (_error) { /* Keep the dismissal for this window if storage is unavailable. */ }
      renderHomeSetupAlerts();
    }));
  }

  function applyBrand(brand) {
    $("#brandName").textContent = "WxRebot";
    const mark = $("#brandMark");
    if (mark && !mark.querySelector("img")) mark.innerHTML = '<img src="assets/app-icon.png" alt="">';
    document.title = "WxRebot · 机器人管理";
  }

  function updateToggleCopy(event) {
    const input = event.currentTarget;
    const label = input.closest(".toggle")?.querySelector("span:last-child");
    if (!label) return;
    if (input.name === "scheduled_enabled") label.textContent = input.checked ? "已允许" : "已暂停";
    else if (input.name === "bot_enabled") label.textContent = input.checked ? "已启用" : "已停用";
    else label.textContent = input.checked ? "已启用" : "已关闭";
  }

  function updatePolicyToggle(event) {
    updateToggleCopy(event);
    const input = event.currentTarget;
    if (input.name !== "quiet_enabled") return;
    const fields = $(".quiet-hours-fields", input.form);
    if (fields) fields.hidden = !input.checked;
  }

  function bindSearch(boxSelector, inputSelector, callback) {
    const input = $(inputSelector);
    const box = $(boxSelector);
    if (!input.hasAttribute("aria-label")) input.setAttribute("aria-label", input.placeholder || "搜索");
    const update = () => box.classList.toggle("has-value", Boolean(input.value));
    input.addEventListener("compositionstart", () => { state.composing = true; });
    input.addEventListener("compositionend", () => { state.composing = false; update(); callback(); });
    input.addEventListener("input", debounce(() => { update(); if (!state.composing) callback(); }));
    $(".clear-search", box).addEventListener("click", () => { input.value = ""; update(); input.focus(); callback(); });
  }

  function bindEvents() {
    initializeTheme();
    window.addEventListener("manager-skin-change", () => applyTheme(state.theme));
    window.initializePanelLayout();
    window.initializeHistoryDateRange(() => loadConversations({latest: true}));
    // Keep the browser-native calendar/clock as the single source of truth,
    // while making the whole field open it on a direct click.
    document.addEventListener("click", (event) => {
      const input = event.target.closest?.("input[type=date], input[type=time]");
      if (!input || input.disabled || typeof input.showPicker !== "function") return;
      try { input.showPicker(); } catch (_error) { /* browser may already have opened it */ }
    });
    // Keep the route, toolbar and focus in sync with the click. A cancelled press
    // fades back by itself; animation never defers a navigation or bypasses a guard.
    const reduceNavMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)");
    let pageFade;
    $$(".nav-item").forEach((item) => {
      const page = item.dataset.page;
      const dim = () => {
        if (page === state.activePage || reduceNavMotion?.matches) return;
        pageFade?.cancel();
        pageFade = $(".content-scroll")?.animate?.(
          [{opacity: 1}, {opacity: 0.35, offset: 0.4}, {opacity: 1}],
          {duration: 200, easing: "ease-out"}
        );
      };
      item.addEventListener("pointerdown", event => { if (event.button === 0) dim(); });
      item.addEventListener("keydown", event => {
        if (!event.repeat && (event.key === "Enter" || event.key === " ")) dim();
      });
      item.addEventListener("click", () => {
        const previous = state.activePage;
        pageFade?.cancel();
        void navigate(page);
        if (page !== previous && state.activePage === page && !reduceNavMotion?.matches) {
          pageFade = $(".content-scroll")?.animate?.(
            [{opacity: 0.25}, {opacity: 1}], {duration: 160, easing: "ease-out"}
          );
        }
      });
    });
    $$('[data-home-page], [data-home-shortcut]').forEach((item) => item.addEventListener("click", () => {
      const target = item.dataset.homePage || item.dataset.homeShortcut;
      if (target === "settings") openModelSettings();
      else if (target) navigate(target);
    }));
    $$('[data-home-section]').forEach((button) => button.addEventListener("click", () => {
      $$('[data-home-section]').forEach((entry) => entry.classList.toggle("active", entry === button));
      const target = document.getElementById(button.dataset.homeSection);
      if (target) {
        if (target.hidden && button.dataset.homeSection === "runtimeAlerts") {
          toast("当前暂无需要处理的运行提醒。");
          return;
        }
        target.scrollIntoView({behavior: "smooth", block: "start"});
      }
    }));
    $("#homeRefreshBtn")?.addEventListener("click", () => { void refreshStatus(); });
    $("#themeToggle").addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try {
        const theme = state.theme === "dark" ? "light" : "dark";
        await api("save_theme", theme);
        applyTheme(theme, true);
      } catch (error) {
        reportError(error);
      } finally {
        button.disabled = false;
      }
    });
    $("#primaryAction").addEventListener("click", runPrimaryAction);
    $("#stopRetainedConnection").addEventListener("click", runForceStop);
    $("#retryEnvironment").addEventListener("click", checkEnvironment);
    $("#settingsCheckWechat").addEventListener("click", checkEnvironment);
    $("#chooseWechat").addEventListener("click", chooseWechat);
    $("#settingsChooseWechat").addEventListener("click", chooseWechat);
    $("#downloadWechat").addEventListener("click", async () => { try { await api("open_wechat_download"); } catch (error) { reportError(error); } });
    bindSearch("#featureSearchBox", "#featureSearch", renderFeatureList);
    $("#refreshFeatures").addEventListener("click", refreshFeatures);
    $$("#featureAudience button").forEach((button) => button.addEventListener("click", () => {
      const changed = state.featureAudience !== button.dataset.audience;
      state.featureAudience = button.dataset.audience;
      $$("#featureAudience button").forEach((item) => item.classList.toggle("active", item === button));
      renderFeatureList();
      if (changed) window.managerMotion?.enter($("#featureList"));
    }));
    bindSearch("#groupSearchBox", "#groupSearch", renderGroups);
    bindSearch("#contactSearchBox", "#contactSearch", () => { state.contactPage = 1; renderContacts(); });
    bindSearch("#historySearchBox", "#historySearch", loadConversations);
    bindSearch("#helpSearchBox", "#helpSearch", renderHelp);
    $$("#helpAudience button").forEach((button) => {
      button.addEventListener("click", () => {
        const changed = state.helpAudience !== button.dataset.helpAudience;
        state.helpAudience = button.dataset.helpAudience;
        $$("#helpAudience button").forEach((item) => item.classList.toggle("active", item === button));
        renderHelp();
        if (changed) window.managerMotion?.enter($("#helpFeatureGrid"));
      });
      button.disabled = false;
    });
    $$("[data-help-target]").forEach((button) => {
      button.addEventListener("click", () => button.dataset.helpTarget === "settings"
        ? openModelSettings() : navigate(button.dataset.helpTarget));
      button.disabled = false;
    });
    $("#refreshGroups").addEventListener("click", () => loadGroups(true));
    $("#refreshContacts").addEventListener("click", () => loadContacts(true));
    $$('[data-chat-management-tab]').forEach((button, index, tabs) => {
      button.addEventListener("click", () => selectChatManagementTab(button.dataset.chatManagementTab));
      button.addEventListener("keydown", (event) => {
        if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
        event.preventDefault();
        let next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : index + (event.key === "ArrowRight" ? 1 : -1);
        next = (next + tabs.length) % tabs.length;
        selectChatManagementTab(tabs[next].dataset.chatManagementTab, true);
      });
    });
    $("#contactPrevious").addEventListener("click", () => { state.contactPage -= 1; renderContacts(); $(".contact-table-scroll").scrollTop = 0; });
    $("#contactNext").addEventListener("click", () => { state.contactPage += 1; renderContacts(); $(".contact-table-scroll").scrollTop = 0; });
    $$("#historyKinds button").forEach((button) => button.addEventListener("click", () => {
      state.historyKind = button.dataset.kind;
      $$("#historyKinds button").forEach((item) => item.classList.toggle("active", item === button));
      loadConversations({localFilter: true});
    }));
    $("#historyFilter").addEventListener("click", () => loadConversations({forceRefresh: true}));
    $("#refreshHistory").addEventListener("click", refreshHistoryRecords);
    $("#newMessageButton").addEventListener("click", () => {
      if (state.historyHasNewer && state.selectedConversation) {
        void selectConversation(state.selectedConversation.conversation_id, {latest: true});
        return;
      }
      const list = $("#messageList");
      list.scrollTop = list.scrollHeight;
      $("#newMessageButton").hidden = true;
    });
    $("#messageList").addEventListener("scroll", () => {
      const list = $("#messageList");
      updateHistoryMessageScrollPosition();
      if (list.scrollTop <= HISTORY_PRELOAD_THRESHOLD) void loadOlderMessages();
      if (!state.historyHasNewer && list.scrollHeight - list.scrollTop - list.clientHeight < 80) $("#newMessageButton").hidden = true;
    });
    $("#exportHistory").addEventListener("click", async () => {
      if (state.historyExporting || !canEditHistory()) return;
      const accountId = state.historyAccount;
      const button = $("#exportHistory");
      const sr = $(".header-btn-sr", button);
      const originalText = sr ? sr.textContent : button.innerHTML;
      state.historyExporting = true;
      button.classList.add("is-busy");
      if (sr) sr.textContent = "导出中…";
      else button.textContent = "导出中…";
      setHistoryActionsEnabled(canEditHistory());
      try {
        const result = await api("export_history", "csv", accountId);
        if (handleHistoryActionDenied(result, accountId, "导出")) return;
        if (!result?.cancelled) toast(`已导出到 ${result.path}`);
      } catch (error) { reportError(error); }
      finally {
        state.historyExporting = false;
        button.classList.remove("is-busy");
        if (sr) sr.textContent = originalText;
        else button.innerHTML = originalText;
        setHistoryActionsEnabled(canEditHistory());
      }
    });
    $("#refreshSchedules").addEventListener("click", loadSchedules);
    $("#newScheduledTask").addEventListener("click", () => openScheduledEditor());
    ["#scheduledActionFilter", "#scheduledTargetFilter", "#scheduledStatusFilter"].forEach((selector) => $(selector).addEventListener("change", renderScheduledTasks));
    $("#clearScheduledChatFilter").addEventListener("click", () => { state.scheduledChatFilter = null; renderScheduledTasks(); });
    $("#manageGroupPolicies").addEventListener("click", async () => { await selectChatManagementTab("groups"); await navigate("groups"); });
    $("#refreshActivity").addEventListener("click", loadActivity);
    $("#generateResponseTrace").addEventListener("click", generateResponseTrace);
    $$("#settingsTabs [data-settings-tab]").forEach((button) => button.addEventListener("click", () => selectSettingsSection(button.dataset.settingsTab)));
    coreSettings.init();
    $("#openChatRules").addEventListener("click", () => navigate("groups"));
    $("#webSearchForm").addEventListener("submit", saveWebSearchSettings);
    $("#reloadWebSearch").addEventListener("click", reloadWebSearchSettings);
    $("#webSearchProvider").addEventListener("change", () => {
      $("#webSearchKey").value = "";
      state.webSearchClearKey = false;
      updateWebSearchProviderCopy();
    });
    $("#webSearchForm").addEventListener("input", (event) => {
      state.webSearchDirty = true;
      if (event.target.name === "key" && event.target.value.trim()) {
        state.webSearchClearKey = false;
        if (!state.webSearchUnconfirmed) $("#webSearchNote").textContent = "新密钥将在保存时替换当前服务商密钥。";
      }
    });
    $("#webSearchForm").addEventListener("change", (event) => {
      state.webSearchDirty = true;
      if (event.target.name === "enabled") {
        updateToggleCopy({currentTarget: event.target});
        $("#webSearchDetails").hidden = !event.target.checked;
        $("#clearWebSearchKey").hidden = !event.target.checked;
        if (!state.webSearchUnconfirmed) $("#webSearchNote").textContent = "有修改尚未保存。";
      }
    });
    $("#revealWebSearchKey").addEventListener("click", (event) => {
      const input = $("#webSearchKey");
      const showing = input.type === "text";
      input.type = showing ? "password" : "text";
      event.currentTarget.textContent = showing ? "显示" : "隐藏";
      event.currentTarget.setAttribute("aria-pressed", String(!showing));
    });
    $("#clearWebSearchKey").addEventListener("click", () => {
      $("#webSearchKey").value = "";
      state.webSearchClearKey = true;
      state.webSearchDirty = true;
      if (!state.webSearchUnconfirmed) $("#webSearchNote").textContent = "当前服务商密钥将在保存时清除。";
    });
    $("#manageMemories").addEventListener("click", openMemoryManager);
    $("#addFreeModel").addEventListener("click", addFreeModel);
    $("#providerForm").addEventListener("submit", saveProvider);
    $("#reloadProviderServices").addEventListener("click", reloadProviderServices);
    $("#providerForm").addEventListener("input", updateProviderDirty);
    $("#providerForm").addEventListener("change", updateProviderDirty);
    $("#providerForm").addEventListener("input", (event) => {
      if (["api_base", "model", "thinking_enabled"].includes(event.target.name)) syncProviderThinkingControl();
    });
    $("#providerForm").addEventListener("change", (event) => {
      if (["api_base", "model", "thinking_enabled"].includes(event.target.name)) syncProviderThinkingControl();
    });
    $("#providerPreset").addEventListener("change", (event) => { applyProviderPreset(event.currentTarget.value); updateProviderDirty(); });
    $("#providerKindTabs").addEventListener("click", (event) => {
      const tab = event.target.closest("[data-provider-kind-tab]");
      if (tab) selectProviderKind(tab.dataset.providerKindTab);
    });
    $("#providerKindBar").addEventListener("click", (event) => {
      const filterBtn = event.target.closest("[data-provider-filter]");
      if (filterBtn) { setProviderFilter(filterBtn.dataset.providerFilter); return; }
      const createKind = event.target.closest("[data-provider-create-kind]");
      if (createKind) beginNewProviderForKind(createKind.dataset.providerCreateKind);
    });
    $("#providerKindGuidance").addEventListener("click", (event) => {
      const portal = event.target.closest("[data-portal-preset]");
      if (portal) { void openProviderPortal(portal.dataset.portalPreset); return; }
      if (event.target.closest("#retryFreeImageCatalog")) void loadFreeImageCatalog(true);
    });
    $("#providerKindMismatch").addEventListener("click", (event) => {
      const switcher = event.target.closest("[data-provider-switch-kind]");
      if (switcher) selectProviderKind(switcher.dataset.providerSwitchKind);
    });
    $("#closeProviderEditor").addEventListener("click", requestProviderOverview);
    $("#cancelProviderEdit").addEventListener("click", requestProviderOverview);
    $("#testProvider").addEventListener("click", testSelectedProvider);
    $("#discoverProviderModels").addEventListener("click", discoverProviderModels);
    bindProviderModelCombobox();
    $("#deleteProvider").addEventListener("click", deleteSelectedProvider);
    $("#revealProviderKey").addEventListener("click", (event) => {
      const input = $("#providerApiKey");
      const showing = input.type === "text";
      input.type = showing ? "password" : "text";
      event.currentTarget.textContent = showing ? "显示" : "隐藏";
      event.currentTarget.setAttribute("aria-pressed", String(!showing));
    });
    $("#providerServiceList").addEventListener("click", (event) => {
      const testAll = event.target.closest("[data-provider-test-all]");
      if (testAll) { testAllProviders(); return; }
      const test = event.target.closest("[data-provider-test]");
      if (test) { testProviderCard(test.dataset.providerTest); return; }
      const embeddingDefault = event.target.closest("[data-provider-embedding-default]");
      if (embeddingDefault) { setDefaultEmbeddingProvider(embeddingDefault.dataset.providerEmbeddingDefault, embeddingDefault); return; }
      const createKind = event.target.closest("[data-provider-create-kind]");
      if (createKind) { beginNewProviderForKind(createKind.dataset.providerCreateKind); return; }
      const create = event.target.closest("[data-provider-create]");
      if (create) { beginNewProvider(); return; }
      const edit = event.target.closest("[data-provider-edit]");
      if (edit) { editProvider(edit.dataset.providerEdit); return; }
      const makeDefault = event.target.closest("[data-provider-default]");
      if (makeDefault) { setProviderDefault(makeDefault.dataset.providerDefault, makeDefault); return; }
      const thinking = event.target.closest("[data-provider-thinking]");
      if (thinking) { setProviderThinking(thinking.dataset.providerThinking, thinking); return; }
      const remove = event.target.closest("[data-provider-delete]");
      if (remove) deleteProvider(remove.dataset.providerDelete);
    });
    document.addEventListener("click", (event) => {
      $$(".provider-card-menu[open]").forEach((menu) => {
        if (!menu.contains(event.target)) menu.removeAttribute("open");
      });
    });
    $("#openInstall").addEventListener("click", async () => { try { await api("open_install_folder"); } catch (error) { reportError(error); } });
    $("#openUninstaller").addEventListener("click", async () => { try { await api("open_uninstaller"); } catch (error) { reportError(error); } });
    $("#createBackup").addEventListener("click", createBackup);
    $("#restoreBackup").addEventListener("click", chooseRestoreBackup);
    $("#exportDiagnostics").addEventListener("click", exportDiagnostics);
    $("#copyDiagnosticPath").addEventListener("click", () => { void copyText($("#diagnosticExportPath").textContent, "保存位置"); });
    $("#openOnboarding").addEventListener("click", () => { showOnboarding(true); });
    $("#cleanHistory").addEventListener("click", () => {
      const accountId = state.historyAccount;
      if (!canEditHistory(accountId)) return;
      confirmAction({
        title: "按日期清理聊天记录",
        message: "将删除所选日期以前的本机记录副本，此操作无法撤销。",
        confirmText: "开始清理",
        field: {label: "保留此日期及之后的记录", type: "date", value: ""},
        onConfirm: async (value) => {
          if (!canEditHistory(accountId)) { handleHistoryActionDenied(null, accountId, "清理"); return; }
          const result = await api("delete_history_before", value, accountId);
          if (handleHistoryActionDenied(result, accountId, "清理")) return;
          toast(`已清理 ${result.deleted} 条记录。 `);
          // Cleanup is opened from settings: refresh the retained records even
          // while the history page is hidden, including its directory snapshot.
          invalidateHistoryState();
          $("#messageList").innerHTML = '<div class="loading-row message-read-status"><span>正在读取消息…</span><small>若长时间未读到记录，点击刷新。</small></div>';
          await loadConversations({latest: true, forceRefresh: true});
        },
      });
    });
    $("#checkUpdate").addEventListener("click", () => refreshUpdate(true));
    $("#modalCancel").addEventListener("click", () => modalResolve?.(false));
    window.addEventListener("beforeunload", (event) => { const pending = managerCloseState(); if (pending.dirty || pending.busy || pending.updating) { event.preventDefault(); event.returnValue = ""; } });
    window.addEventListener("focus", () => { refreshVisibleFeatureState().catch(reportError); });
    window.addEventListener("focus", () => { refreshVisibleChatData().catch(reportError); });
    document.addEventListener("visibilitychange", () => {
      syncGroupPolicyPolling();
      if (document.visibilityState === "visible") refreshVisibleChatData().catch(reportError);
    });
    $("#modalBackdrop").addEventListener("keydown", (event) => {
      if (event.key !== "Tab") return;
      const targets = $$("button:not(:disabled), input:not(:disabled), select:not(:disabled), [tabindex='0']", $("#modalBackdrop"));
      const first = targets[0], last = targets[targets.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    });
    $("#modalConfirm").addEventListener("click", () => modalResolve?.(true));
    $("#modalBackdrop").addEventListener("click", (event) => { if (event.target === event.currentTarget) modalResolve?.(false, {implicit: true}); });
    document.addEventListener("keydown", (event) => { if (event.key === "Escape" && !$("#modalBackdrop").hidden) modalResolve?.(false, {implicit: true}); });
    $("#onboardingRecommended").addEventListener("click", () => closeOnboarding(false));
    $("#onboardingConfigure").addEventListener("click", () => closeOnboarding(true));
    $("#onboardingBackdrop").addEventListener("keydown", (event) => {
      if (event.key !== "Tab") return;
      const targets = $$('button:not(:disabled)', $("#onboardingBackdrop"));
      const first = targets[0], last = targets[targets.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    });
    $$("[data-action-bound]", document).forEach((button) => { button.disabled = false; });
  }

  function showStartupFailure() {
    $("#stateTitle").textContent = "软件未能完成初始化";
    $("#stateMessage").textContent = "请重新打开软件；若问题持续，请联系技术支持。 ";
    $("#globalStatus").className = "status-badge error";
    $("#globalStatus").innerHTML = "<span></span>初始化失败";
    $("#sideHealthDot").className = "health-dot error";
    $("#sideHealthText").textContent = "初始化失败";
    $("#homeStatusIcon").className = "home-status-icon problem";
    $("#homeStatusIcon").textContent = "!";
    $("#primaryAction").disabled = true;
  }

  let startupFailure = false;
  function createPageController(name, helpers) {
    try {
      if (typeof window[name] !== "function") throw new Error("主界面资源缺失，请修复安装。");
      return window[name](helpers);
    } catch (error) {
      startupFailure = true;
      reportError(error);
      showStartupFailure();
      return {};
    }
  }

  async function initialize() {
    try {
      initializeControllers();
      bindEvents();
      await initializeSkins();
      setSettingsSection("model");
      state.bootstrap = await api("bootstrap");
      fillSettings(state.bootstrap);
      await subscription.initialize();
      if (!state.status) renderStatus(state.bootstrap.status);
      const previewParams = new URLSearchParams(window.location.search);
      if (subscription.needsEntry() || (previewParams.has("preview") && previewParams.get("demo") === "subscription")) {
        await navigate("subscription");
      } else if (previewParams.has("preview") && (previewParams.get("demo") === "model-services" || previewParams.get("demo") === "thinking-mode")) {
        state.bootstrap.experience.onboarding_complete = true;
        await navigate("settings");
      } else {
        await showOnboarding();
      }
      window.setInterval(refreshStatus, 1500);
      window.setInterval(pollUpdateStatus, 1200);
      window.setInterval(pollHistory, 1500);
      void loadRuntimeAlerts();
      window.setInterval(pollRuntimeAlerts, 15000);
      if (state.bootstrap.update?.enabled) scheduleAutomaticUpdateCheck(1800);
    } catch (error) {
      reportError(error);
      showStartupFailure();
    }
  }

  async function refreshRestoredSettings() {
    state.featuresLoad += 1;
    state.featureLoad += 1;
    state.featurePrefetch += 1;
    state.featurePageLoad += 1;
    state.featuresLoaded = false;
    state.features = [];
    state.selectedFeature = null;
    state.featureDetail = null;
    state.featureDetails = {};
    $("#featureDetail").innerHTML = '<div class="loading-row">配置已恢复，请重新读取功能设置。</div>';
    $("#featurePageFrame")?.removeAttribute("src");
    state.webSearch = null;
    state.webSearchUnconfirmed = false;
    $("#webSearchForm").elements.key.value = "";
    clearProviderModels();
    clearProviderTest();
    coreSettings.invalidate(true);
    invalidateHistoryState();
    invalidateScheduledContext({clearEditor: true});
    invalidateChatManagementContext();
    const data = await api("bootstrap");
    state.bootstrap = data;
    fillSettings(data);
    renderStatus(data.status);
  }

  // Assemble existing page controllers before attaching the application lifecycle.
  const { configFromForm, discardFeatureChanges, growTextarea, loadFeatures, openFeature, refreshFeatures, refreshVisibleFeatureState, renderFeatureList, renderHelp, schemaMarkup } = createPageController("createFeatureController", {
    $,
    $$,
    api: (...args) => api(...args),
    confirmAction: (...args) => confirmAction(...args),
    escapeHtml,
    guardProviderDraft: (...args) => guardProviderDraft(...args),
    icon: (...args) => icon(...args),
    loadGroups: (...args) => loadGroups(...args),
    navigate: (...args) => navigate(...args),
    openModelServicesForKind: (...args) => openModelServicesForKind(...args),
    openScheduledFromFeature: (...args) => openScheduledFromFeature(...args),
    reportError: (...args) => reportError(...args),
    setSettingsSection: (...args) => setSettingsSection(...args),
    showProviderOverview: (...args) => showProviderOverview(...args),
    state,
    syncEmbeddedTheme: (...args) => syncEmbeddedTheme(...args),
    toast: (...args) => toast(...args),
    getCoreSettings: () => coreSettings,
  });

  const moments = createPageController("createMoments", {
    $, $$, state, api, toast, escapeHtml, icon, avatarMarkup, bindAvatarFallbacks, openModelSettings,
  });

  const contactProfile = createPageController("createContactProfile", {
    api: (...args) => api(...args), avatarMarkup, bindAvatarFallbacks, copyText, escapeHtml, state,
  });

  const { clearPendingGroupMemberLoading, hasChatDrafts, isPrivatePolicySaving, invalidateChatManagementContext, loadContacts, loadGroups, renderContacts, renderGroupInspector, renderGroups, selectChatManagementTab, selectContact, selectGroup, syncGroupPolicyPolling, updateChatManagementAccount } = createPageController("createChatManagement", {
    $,
    $$,
    CONTACT_PAGE_SIZE,
    GROUP_DIRECTORY_RETRY_DELAYS_MS,
    GROUP_MEMBER_COUNTS_STORAGE_PREFIX,
    GROUP_MEMBER_REQUEST_CONCURRENCY,
    GROUP_MEMBER_RETRY_DELAYS_MS,
    openContactProfile: (...args) => contactProfile.open(...args),
    contactFactsMarkup: (...args) => contactProfile.factsMarkup(...args),
    api: (...args) => api(...args),
    avatarMarkup: (...args) => avatarMarkup(...args),
    bindAvatarFallbacks: (...args) => bindAvatarFallbacks(...args),
    confirmAction: (...args) => confirmAction(...args),
    copyText: (...args) => copyText(...args),
    escapeHtml,
    fullTime: (...args) => fullTime(...args),
    icon: (...args) => icon(...args),
    openCoreTemplates: async () => {
      await navigate("settings");
      if (state.activePage !== "settings") return;
      selectSettingsSection("core");
      if (state.settingsSection !== "core") return;
      $("#coreTemplates").open = true;
      $("#coreTemplates").scrollIntoView({block: "nearest"});
    },
    openScheduledForChat: (...args) => openScheduledForChat(...args),
    readHomeSetupAlertDismissals: (...args) => readHomeSetupAlertDismissals(...args),
    reportError: (...args) => reportError(...args),
    state,
    toast: (...args) => toast(...args),
    updatePolicyToggle: (...args) => updatePolicyToggle(...args),
  });

  const { canEditHistory, handleHistoryActionDenied, invalidateHistoryState, loadConversations, loadOlderMessages, pollHistory, refreshHistoryRecords, renderHistoryAccountGate, selectConversation, setHistoryActionsEnabled, suspendHistoryReads, updateHistoryMessageScrollPosition } = createPageController("createMessageHistory", {
    $,
    $$,
    HISTORY_MESSAGE_CACHE_LIMIT,
    HISTORY_MESSAGE_CACHE_TTL_MS,
    HISTORY_MESSAGE_WINDOW_LIMIT,
    HISTORY_PAGE_SIZE,
    HISTORY_PRELOAD_THRESHOLD,
    openChatRules: async (item) => {
      if (!item?.conversation_id) return;
      await navigate("groups");
      if (state.activePage !== "groups") return;
      if (item.type === "private") {
        await selectChatManagementTab("private");
        if (!state.contactsLoaded) await loadContacts(false);
        if (state.contacts.some((contact) => contact.user_id === item.conversation_id)) {
          await selectContact(item.conversation_id);
        }
      } else {
        await selectChatManagementTab("groups");
        if (!state.groupsLoaded) await loadGroups(true);
        if (state.groups.some((group) => group.group_id === item.conversation_id)) {
          selectGroup(item.conversation_id);
        }
      }
    },
    openCoreTemplates: async () => {
      await navigate("settings");
      if (state.activePage !== "settings") return;
      selectSettingsSection("core");
      if (state.settingsSection !== "core") return;
      $("#coreTemplates").open = true;
      $("#coreTemplates").scrollIntoView({block: "nearest"});
    },
    openScheduledForChat: (...args) => openScheduledForChat(...args),
    openContactProfile: (...args) => contactProfile.open(...args),
    api: (...args) => api(...args),
    avatarMarkup: (...args) => avatarMarkup(...args),
    bindAvatarFallbacks: (...args) => bindAvatarFallbacks(...args),
    confirmAction: (...args) => confirmAction(...args),
    copyText: (...args) => copyText(...args),
    escapeHtml,
    fullTime: (...args) => fullTime(...args),
    icon: (...args) => icon(...args),
    navigate: (...args) => navigate(...args),
    reportError: (...args) => reportError(...args),
    state,
    toast: (...args) => toast(...args),
    updatePolicyToggle: (...args) => updatePolicyToggle(...args),
  });

  const { SCHEDULED_ACTIONS, guardScheduledDraft, invalidateScheduledContext, invalidateAgentSchedules, loadSchedules, openScheduledEditor, openScheduledForChat, openScheduledFromFeature, renderScheduledEditor, renderScheduledTasks, scheduledTimeText } = createPageController("createScheduledTasks", {
    $,
    $$,
    api: (...args) => api(...args),
    confirmAction: (...args) => confirmAction(...args),
    debounce: (...args) => debounce(...args),
    discardFeatureChanges: (...args) => discardFeatureChanges(...args),
    escapeHtml,
    icon: (...args) => icon(...args),
    navigate: (...args) => navigate(...args),
    openFeature: (...args) => openFeature(...args),
    reportError: (...args) => reportError(...args),
    shortTime: (...args) => shortTime(...args),
    state,
    toast: (...args) => toast(...args),
  });

  const { addFreeModel, applyProviderPreset, beginNewProvider, beginNewProviderForKind, bindProviderModelCombobox, clearProviderModels, clearProviderTest, deleteProvider, deleteSelectedProvider, discoverProviderModels, editProvider, guardProviderDraft, inferProviderModalities, isProviderSaving, loadFreeImageCatalog, openModelServicesForKind, openProviderPortal, providerCapabilityLabel, providerThinkingSupported, reloadProviderServices, renderProviderServices, requestProviderOverview, saveProvider, selectProviderKind, setProviderDefault, setProviderFilter, setProviderThinking, showProviderOverview, syncProviderServiceKind, syncProviderThinkingControl, testSelectedProvider, testProviderCard, testAllProviders, setDefaultEmbeddingProvider, updateProviderDirty } = createPageController("createModelServices", {
    $,
    $$,
    api: (...args) => api(...args),
    confirmAction: (...args) => confirmAction(...args),
    escapeHtml,
    icon: (...args) => icon(...args),
    renderHomeSetupAlerts: (...args) => renderHomeSetupAlerts(...args),
    reportError: (...args) => reportError(...args),
    requiredValues: (...args) => requiredValues(...args),
    state,
    toast: (...args) => toast(...args),
    getCoreSettings: () => coreSettings,
  });

  const { chooseRestoreBackup, closeOnboarding, createBackup, exportDiagnostics, fillSettings, formatBytes, initializeSkins, openMemoryManager, reloadWebSearchSettings, saveWebSearchSettings, selectSettingsSection, setSettingsSection, showOnboarding, updateWebSearchProviderCopy } = createPageController("createManagerSettings", {
    $,
    $$,
    SETTINGS_SECTIONS,
    api: (...args) => api(...args),
    applyBrand: (...args) => applyBrand(...args),
    clearProviderModels: (...args) => clearProviderModels(...args),
    clearProviderTest: (...args) => clearProviderTest(...args),
    confirmAction: (...args) => confirmAction(...args),
    escapeHtml,
    fullTime: (...args) => fullTime(...args),
    guardProviderDraft: (...args) => guardProviderDraft(...args),
    loadFeatures: (...args) => loadFeatures(...args),
    managerCloseState,
    navigate: (...args) => navigate(...args),
    openFeature: (...args) => openFeature(...args),
    openModelSettings: (...args) => openModelSettings(...args),
    renderProviderServices: (...args) => renderProviderServices(...args),
    reportError: (...args) => reportError(...args),
    refreshRestoredSettings,
    safeImageUrl: (...args) => safeImageUrl(...args),
    showProviderOverview: (...args) => showProviderOverview(...args),
    state,
    syncShellInteractivity,
    toast: (...args) => toast(...args),
    updateToggleCopy: (...args) => updateToggleCopy(...args),
    getCoreSettings: () => coreSettings,
  });

  const { generateResponseTrace, loadActivity } = createPageController("createActivityView", {
    $,
    api: (...args) => api(...args),
    copyText: (...args) => copyText(...args),
    escapeHtml,
    fullTime: (...args) => fullTime(...args),
    reportError: (...args) => reportError(...args),
    state,
  });

  const { renderRuntimeEnvironment } = createPageController("createRuntimeEnvironment", {
    $, api: (...args) => api(...args), formatBytes: (...args) => formatBytes(...args),
    refreshStatus: (...args) => refreshStatus(...args), reportError: (...args) => reportError(...args),
  });

  const { loadRuntimeAlerts, pollRuntimeAlerts } = createPageController("createRuntimeAlerts", {
    $,
    api: (...args) => api(...args),
    confirmAction: (...args) => confirmAction(...args),
    copyText: (...args) => copyText(...args),
    escapeHtml,
    navigate: (...args) => navigate(...args),
    openModels,
    refreshRuntime: (...args) => refreshStatus(...args),
    reportError: (...args) => reportError(...args),
    state,
  });

  const { pollUpdateStatus, refreshUpdate, scheduleAutomaticUpdateCheck } = createPageController("createUpdateNotifications", {
    $,
    api: (...args) => api(...args),
    confirmAction: (...args) => confirmAction(...args),
    formatBytes: (...args) => formatBytes(...args),
    managerCloseState,
    renderStatus: (status) => renderStatus(status, {optimistic: true}),
    reportError: (...args) => reportError(...args),
    state,
    syncShellInteractivity,
    toast: (...args) => toast(...args),
  });

  const { previewApi } = createPageController("createPreviewApi", {
    $,
    HISTORY_PAGE_SIZE,
    SCHEDULED_ACTIONS,
    api: (...args) => api(...args),
    inferProviderModalities: (...args) => inferProviderModalities(...args),
    providerCapabilityLabel: (...args) => providerCapabilityLabel(...args),
    providerThinkingSupported: (...args) => providerThinkingSupported(...args),
    scheduledTimeText: (...args) => scheduledTimeText(...args),
    state,
  });

  if (startupFailure) return;

  if (new URLSearchParams(window.location.search).has("preview")) {
    window.pywebview = {api: previewApi()};
    window.addEventListener("DOMContentLoaded", initialize, {once: true});
  } else {
    window.addEventListener("pywebviewready", initialize, {once: true});
  }
})();
