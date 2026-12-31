/* Message history controller; the shell supplies shared services explicitly. */
window.createMessageHistory = function (helpers) {
  "use strict";
  const {
    $,
    $$,
    HISTORY_MESSAGE_CACHE_LIMIT,
    HISTORY_MESSAGE_CACHE_TTL_MS,
    HISTORY_MESSAGE_WINDOW_LIMIT,
    HISTORY_PAGE_SIZE,
    HISTORY_PRELOAD_THRESHOLD,
    api: requestApi,
    avatarMarkup,
    bindAvatarFallbacks,
    confirmAction,
    copyText,
    escapeHtml,
    fullTime,
    icon,
    navigate,
    openChatRules,
    openContactProfile,
    openCoreTemplates,
    openScheduledForChat,
    reportError,
    state,
    toast,
    updatePolicyToggle,
  } = helpers;

  const COMPOSER_EMOJIS = [
    "😊", "😂", "🤣", "🥰", "😍", "🤔", "😅", "😭",
    "🙏", "👍", "👏", "🔥", "🎉", "❤️", "✨", "🤝",
    "💯", "🚀", "🎂", "☕", "🌧️", "☀️", "👀", "🙌",
    "🥳", "😎", "🫡", "😴", "🍉", "🎁", "📌", "✅",
  ];
  const historyChatProfiles = typeof window !== "undefined" && typeof window.createChatProfiles === "function"
    ? window.createChatProfiles({
      api,
      escapeHtml,
      confirmAction,
      openCoreTemplates: (...args) => openCoreTemplates?.(...args),
      state,
      readService: () => api("request_robot_core", "GET", "service"),
    })
    : null;
  let historyDrawerPolicies = new Map();
  let historyDrawerDrafts = new Map();
  let historyDrawerMembers = new Map();
  let historyDrawerMembersExpanded = new Set();
  let historyDrawerMemberSearch = new Map();
  let historyDrawerPolicySaving = new Set();
  let historySenderProfileCache = new Map();
  let historyDrawerCloseTimer = 0;
  let historyContextMenu = null;
  let senderProfileCard = null;
  let senderProfileGeneration = 0;
  let senderProfileAnchor = null;
  let historyComposerSending = false;
  let historyComposerComposing = false;
  let historyComposerMentions = new Map();
  let historyUiBound = false;

  function formatChatTimestamp(value, nowMs = Date.now()) {
    if (!value) return "";
    const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    const now = new Date(nowMs);
    const hh = String(date.getHours()).padStart(2, "0");
    const mm = String(date.getMinutes()).padStart(2, "0");
    const clock = `${hh}:${mm}`;
    const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    const msgStart = new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
    const dayDiff = Math.round((todayStart - msgStart) / 86400000);
    if (dayDiff === 0) return clock;
    if (dayDiff === 1) return `昨天 ${clock}`;
    if (dayDiff === 2) return `前天 ${clock}`;
    if (date.getFullYear() === now.getFullYear()) {
      return `${date.getMonth() + 1}月${date.getDate()}日 ${clock}`;
    }
    return `${date.getFullYear()}年${date.getMonth() + 1}月${date.getDate()}日 ${clock}`;
  }

  function formatConversationTime(value, nowMs = Date.now()) {
    if (!value) return "—";
    const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
    if (Number.isNaN(date.getTime())) return "—";
    const now = new Date(nowMs);
    const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    const msgStart = new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
    const dayDiff = Math.round((todayStart - msgStart) / 86400000);
    if (dayDiff === 0) {
      return `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
    }
    if (dayDiff === 1) return "昨天";
    if (dayDiff === 2) return "前天";
    if (date.getFullYear() === now.getFullYear()) {
      return `${String(date.getMonth() + 1).padStart(2, "0")}/${String(date.getDate()).padStart(2, "0")}`;
    }
    return `${date.getFullYear()}/${String(date.getMonth() + 1).padStart(2, "0")}/${String(date.getDate()).padStart(2, "0")}`;
  }

  function shouldShowTimeDivider(message, previous) {
    if (!message?.timestamp) return false;
    if (!previous?.timestamp) return true;
    const currentSec = Number(message.timestamp);
    const prevSec = Number(previous.timestamp);
    if (!Number.isFinite(currentSec) || !Number.isFinite(prevSec)) return false;
    if (Math.abs(currentSec - prevSec) >= 300) return true;
    const a = new Date(currentSec * 1000);
    const b = new Date(prevSec * 1000);
    return a.getFullYear() !== b.getFullYear() || a.getMonth() !== b.getMonth() || a.getDate() !== b.getDate();
  }

  function closeHistoryContextMenu() {
    if (historyContextMenu) {
      historyContextMenu.hidden = true;
      historyContextMenu.replaceChildren();
    }
  }

  function openHistoryContextMenu(x, y, items) {
    closeHistoryContextMenu();
    if (!items?.length) return;
    if (!historyContextMenu) {
      historyContextMenu = document.createElement("div");
      historyContextMenu.id = "historyContextMenu";
      historyContextMenu.className = "wechat-context-menu";
      historyContextMenu.setAttribute("role", "menu");
      historyContextMenu.hidden = true;
      document.body.append(historyContextMenu);
    }
    historyContextMenu.innerHTML = items.map((entry, idx) => {
      if (entry.divider) return '<div class="wechat-context-divider" role="separator"></div>';
      return `<button type="button" class="wechat-context-item${entry.danger ? " danger" : ""}" role="menuitem" data-menu-idx="${idx}">${entry.icon ? icon(entry.icon) : ""}<span>${escapeHtml(entry.label)}</span></button>`;
    }).join("");
    historyContextMenu.hidden = false;
    $$(".wechat-context-item", historyContextMenu).forEach(btn => items[Number(btn.dataset.menuIdx)]?.bind?.(btn));
    historyContextMenu.style.left = "0px";
    historyContextMenu.style.top = "0px";
    const rect = historyContextMenu.getBoundingClientRect();
    const left = Math.max(8, Math.min(x, window.innerWidth - rect.width - 8));
    const top = Math.max(8, Math.min(y, window.innerHeight - rect.height - 8));
    historyContextMenu.style.left = `${left}px`;
    historyContextMenu.style.top = `${top}px`;
    $$(".wechat-context-item", historyContextMenu).forEach((btn) => {
      btn.addEventListener("click", (event) => {
        event.stopPropagation();
        const entry = items[Number(btn.dataset.menuIdx)];
        closeHistoryContextMenu();
        entry?.onSelect?.();
      });
    });
  }

  function trustedAvatar(value) {
    const raw = String(value || "").trim();
    if (!raw) return "";
    try {
      const url = new URL(raw, window.location.href);
      if (url.protocol === "http:" && url.hostname.toLowerCase() === "wx.qlogo.cn"
          && !url.username && !url.password && (url.port === "" || url.port === "80")) {
        url.protocol = "https:";
        url.port = "";
        return url.href;
      }
    } catch (_error) {}
    return raw;
  }

  function closeSenderProfileCard() {
    senderProfileGeneration += 1;
    // Closing the card also clears the visual selection; sender identity is
    // retained for the inspector summary and the next click replaces it.
    state.selectedSenderMessageKey = "";
    updateSelectedSenderButtons();
    saveSelectedHistoryMessages();
    if (senderProfileCard) {
      const restore = senderProfileCard.contains(document.activeElement);
      senderProfileCard.hidden = true;
      senderProfileCard.replaceChildren();
      if (restore && senderProfileAnchor?.isConnected) senderProfileAnchor.focus({preventScroll:true});
      senderProfileAnchor = null;
    }
  }

  function renderSenderProfileCardBody(card, info, options = {}) {
    const {loading = false, isGroup = false} = options;
    const displayName = String(
      info.remark || info.group_nickname || info.nickname || info.name || info.wechat_id || info.user_id || "联系人"
    ).trim();
    const alias = String(info.alias || (info.wechat_id && info.wechat_id !== info.user_id ? info.wechat_id : "") || "").trim();
    const userId = String(info.user_id || info.sender_id || "").trim();
    const region = [info.country, info.province, info.city].map((v) => String(v || "").trim()).filter(Boolean).join(" ");
    const genderText = String(info.gender || "").trim();
    const genderBadge = genderText === "女"
      ? '<span class="profile-gender female" title="女" aria-label="女">♀</span>'
      : genderText === "男"
        ? '<span class="profile-gender male" title="男" aria-label="男">♂</span>'
        : "";
    const subLines = [];
    if (alias) subLines.push(`微信号：${alias}`);
    else if (userId) subLines.push(`微信标识：${userId}`);
    if (region) subLines.push(`地区：${region}`);

    const facts = [];
    const pushFact = (label, raw, mono = false) => {
      const value = String(raw || "").trim();
      if (!value) return;
      facts.push([label, value, mono]);
    };
    if (info.remark && info.remark !== displayName) pushFact("备注", info.remark);
    if (info.nickname && info.nickname !== displayName) pushFact("昵称", info.nickname);
    if (info.group_nickname && info.group_nickname !== displayName) pushFact("群昵称", info.group_nickname);
    if (alias && userId && alias !== userId) pushFact("微信标识", userId, true);
    if (info.signature) pushFact("个性签名", info.signature);

    const mentionLabel = String(info.group_nickname || info.nickname || info.name || displayName).trim();
    const copyValue = alias || userId;
    const copyTitle = alias ? "微信号" : "微信标识";
    const canMention = isGroup && Boolean(userId || mentionLabel);
    const canChat = Boolean(userId && userId !== "bot" && userId !== state.historyAccount);

    card.innerHTML = `
      <div class="sender-card-head">
        ${avatarMarkup("sender-card-avatar", displayName, trustedAvatar(info.avatar))}
        <div class="sender-card-identity">
          <div class="sender-card-name-row">
            <strong>${escapeHtml(displayName)}</strong>${genderBadge}
          </div>
          ${subLines.map((line) => `<p class="sender-card-sub">${escapeHtml(line)}</p>`).join("")}
        </div>
        <button type="button" class="sender-card-close" data-card-close aria-label="关闭资料卡片" title="关闭">${icon("i-close")}</button>
      </div>
      ${facts.length ? `<dl class="sender-card-facts">${facts.map(([label, val, mono]) => `<div><dt>${escapeHtml(label)}</dt><dd>${mono ? `<code>${escapeHtml(val)}</code>` : escapeHtml(val)}</dd></div>`).join("")}</dl>` : ""}
      ${loading ? '<div class="sender-card-loading" role="status">正在同步更多资料…</div>' : ""}
      <div class="sender-card-actions">
        ${canMention ? `<button type="button" class="sender-card-action" data-card-action="mention">${icon("i-at")}<span>@ 他</span></button>` : ""}
        ${canChat ? `<button type="button" class="sender-card-action" data-card-action="chat">${icon("i-chat")}<span>私聊配置</span></button>` : ""}
        ${copyValue ? `<button type="button" class="sender-card-action" data-card-action="copy">${icon("i-copy")}<span>复制${escapeHtml(copyTitle)}</span></button>` : ""}
      </div>`;
    bindAvatarFallbacks(card);
    if (isGroup && canChat) social?.attachProfile(card, userId, displayName);
    $("[data-card-close]", card)?.addEventListener("click", closeSenderProfileCard);
    $('[data-card-action="mention"]', card)?.addEventListener("click", () => {
      insertMentionIntoComposer(userId, mentionLabel);
      closeSenderProfileCard();
    });
    $('[data-card-action="chat"]', card)?.addEventListener("click", () => {
      closeSenderProfileCard();
      void openChatRules?.({type: "private", conversation_id: userId, display_name: displayName});
    });
    $('[data-card-action="copy"]', card)?.addEventListener("click", () => {
      void copyText(copyValue, copyTitle);
    });
  }

  function positionFloatingCard(card, anchorEl) {
    card.style.left = "0px";
    card.style.top = "0px";
    const cardRect = card.getBoundingClientRect();
    const anchorRect = anchorEl?.getBoundingClientRect?.();
    let left = anchorRect ? anchorRect.right + 10 : Math.round((window.innerWidth - cardRect.width) / 2);
    let top = anchorRect ? anchorRect.top : Math.round((window.innerHeight - cardRect.height) / 2);
    if (left + cardRect.width > window.innerWidth - 12) {
      left = anchorRect ? anchorRect.left - cardRect.width - 10 : window.innerWidth - cardRect.width - 12;
    }
    left = Math.max(12, Math.min(left, window.innerWidth - cardRect.width - 12));
    top = Math.max(12, Math.min(top, window.innerHeight - cardRect.height - 12));
    card.style.left = `${Math.round(left)}px`;
    card.style.top = `${Math.round(top)}px`;
  }

  async function openSenderProfileCard(senderInfo, anchorEl) {
    // Moments can be the first page opened, before the chat canvas is bound.
    ensureHistoryUiBound();
    senderProfileAnchor = anchorEl;
    closeHistoryContextMenu();
    closeComposerPopovers();
    if (!senderProfileCard) {
      senderProfileCard = document.createElement("div");
      senderProfileCard.id = "senderProfileCard";
      senderProfileCard.tabIndex = -1;
      senderProfileCard.className = "sender-profile-card";
      senderProfileCard.setAttribute("role", "dialog");
      senderProfileCard.setAttribute("aria-label", "联系人资料");
      senderProfileCard.hidden = true;
      document.body.append(senderProfileCard);
    }
    const accountId = state.historyAccount;
    const isGroup = state.activePage === "history" && state.selectedConversation?.type === "group";
    const userId = String(senderInfo.user_id || senderInfo.sender_id || "").trim();
    const key = JSON.stringify([accountId, userId]);
    const cachedContact = state.contactAccount === accountId
      ? (state.contacts || []).find((c) => c.user_id === userId) || {} : {};
    const groupEntry = isGroup && state.selectedConversation?.conversation_id
      ? historyDrawerMembers.get(drawerKey(accountId, state.selectedConversation.conversation_id))
      : null;
    const cachedMember = (groupEntry?.items || []).find((m) => m.user_id === userId) || {};
    const profileCache = historySenderProfileCache.get(key);
    const freshRemote = profileCache && profileCache.expires > Date.now() ? profileCache.item : null;

    const mergedBase = {
      ...cachedContact,
      ...cachedMember,
      ...senderInfo,
      ...(freshRemote || {}),
      user_id: userId || senderInfo.wechat_id || "",
      avatar: trustedAvatar(freshRemote?.avatar || senderInfo.avatar || cachedMember.avatar || cachedContact.avatar || ""),
      group_nickname: senderInfo.group_nickname || cachedMember.group_nickname || "",
    };
    const canFetchRemote = Boolean(
      !freshRemote && accountId && userId && userId !== "bot" && userId !== accountId && canReadHistory()
    );
    const requestGen = ++senderProfileGeneration;
    senderProfileCard.hidden = false;
    renderSenderProfileCardBody(senderProfileCard, mergedBase, {loading: canFetchRemote, isGroup});
    positionFloatingCard(senderProfileCard, anchorEl);
    senderProfileCard.focus({preventScroll:true});
    if (!canFetchRemote) return;
    try {
      const result = await api("get_contact_network_profile", accountId, userId);
      if (requestGen !== senderProfileGeneration || senderProfileCard.hidden || accountId !== state.historyAccount) return;
      const item = result?.account_id === accountId && result?.item?.user_id === userId ? result.item : null;
      if (item) {
        historySenderProfileCache.set(key, {item, expires: Date.now() + 5 * 60 * 1000});
        while (historySenderProfileCache.size > 64) {
          historySenderProfileCache.delete(historySenderProfileCache.keys().next().value);
        }
      }
      renderSenderProfileCardBody(
        senderProfileCard,
        {
          ...mergedBase,
          ...(item || {}),
          avatar: trustedAvatar(item?.avatar || mergedBase.avatar || ""),
          group_nickname: mergedBase.group_nickname || "",
        },
        {loading: false, isGroup},
      );
      positionFloatingCard(senderProfileCard, anchorEl);
    } catch (_error) {
      if (requestGen !== senderProfileGeneration || senderProfileCard.hidden) return;
      renderSenderProfileCardBody(senderProfileCard, mergedBase, {loading: false, isGroup});
    }
  }

  function canReadHistory() {
    return Boolean(state.historyAccount && state.status?.runtime?.account_status_available !== false);
  }

  async function api(...args) {
    if (!canReadHistory()) throw new Error("正在确认微信连接，当前聊天记录已保留，请连接恢复后重试。");
    return requestApi(...args);
  }

  async function requestHistoryRead(request) {
    let timer;
    try {
      return await Promise.race([
        request,
        new Promise((_, reject) => {
          timer = window.setTimeout(() => reject(new Error("读取记录超时，请点击刷新。")), 20000);
        }),
      ]);
    } finally { window.clearTimeout(timer); }
  }

  async function refreshHistoryRecords() {
    if (!canReadHistory() || state.historyManualRefresh) return;
    state.historyManualRefresh = true;
    state.historyQrCache?.clear();
    clearHistoryMessageCache();
    state.messageLoad += 1;
    state.historyOlderLoad += 1;
    state.historyLoadingOlder = false;
    $("#olderMessagesStatus").hidden = true;
    $("#messageList").removeAttribute("aria-busy");
    setHistoryActionsEnabled(false);
    try {
      await loadConversations({forceRefresh: true, refreshGroups: true, latest: true});
    } finally {
      state.historyManualRefresh = false;
      setHistoryActionsEnabled(state.historyReadyAccount === state.historyAccount);
    }
  }

  async function loadConversations(options = {}) {
    if (state.status?.runtime?.account_status_available === false) return;
    const silent = options?.silent === true;
    const requestAccount = state.historyAccount;
    if (!requestAccount) {
      invalidateHistoryState();
      renderHistoryAccountGate("");
      return;
    }
    const filters = historyFilters();
    const query = JSON.stringify([requestAccount, filters]);
    const kind = state.historyKind;
    const snapshotKey = JSON.stringify([query, kind]);
    const cached = options.localFilter && state.historyConversationSnapshots?.get(snapshotKey)
      || state.historyConversationSnapshot;
    const compatible = cached?.query === query && (cached.kind === kind || (cached.kind === "all" && !cached.data.has_more));
    const reuse = options?.localFilter === true && compatible;
    const append = options?.append === true && cached?.query === query && cached.kind === kind && cached.data.has_more;
    if (options?.append && (!append || state.historyConversationsLoading)) return;
    const load = ++state.historyLoad;
    state.historyConversationsLoading = true;
    try {
      let data = reuse ? cached.data : null;
      if (!data) {
        let items = append ? [...cached.data.items] : [];
        let cursor = append ? cached.data.next_cursor : null;
        const desired = append ? items.length + 200 : (compatible && !options.localFilter ? cached.data.items.length : 200);
        do {
          const page = await requestHistoryRead(api("get_conversations", {
            account_id: requestAccount, kind, ...filters, page_size: 200, cursor,
            refresh_groups: !cursor && options?.refreshGroups === true,
          }));
          if (load !== state.historyLoad || requestAccount !== state.historyAccount || !canReadHistory()) return;
          if (page.requires_login || page.account_changed || page.account_id !== requestAccount) { data = page; break; }
          const merged = new Map(items.map(item => [JSON.stringify([item.type, item.conversation_id]), item]));
          for (const item of page.items || []) merged.set(JSON.stringify([item.type, item.conversation_id]), item);
          items = [...merged.values()];
          data = {...page, items};
          if (!page.has_more || !page.next_cursor || JSON.stringify(page.next_cursor) === JSON.stringify(cursor)) break;
          cursor = page.next_cursor;
        } while (items.length < desired);
      }
      if (load !== state.historyLoad || requestAccount !== state.historyAccount || !canReadHistory()) return;
      if (data.requires_login || data.account_changed || data.account_id !== requestAccount) {
        invalidateHistoryState();
        renderHistoryAccountGate(data.requires_login ? "" : state.historyAccount);
        return;
      }
      saveSelectedHistoryMessages();
      state.historyActionNotice = null;
      state.historyConversationSnapshot = {query, kind: reuse ? cached.kind : kind, data};
      const snapshots = state.historyConversationSnapshots ||= new Map();
      snapshots.delete(snapshotKey);
      snapshots.set(snapshotKey, state.historyConversationSnapshot);
      while (snapshots.size > 6) snapshots.delete(snapshots.keys().next().value);
      state.conversations = (data.items || []).filter((item) => state.historyKind === "all" || item.type === state.historyKind);
      state.historyReadyAccount = requestAccount;
      setHistoryActionsEnabled(state.status?.runtime?.account_status_available !== false);
      const selectionKey = JSON.stringify([requestAccount, query, state.historyKind]);
      const remembered = state.historyKindSelections?.get(selectionKey);
      const selectedId = options.localFilter && remembered
        ? remembered : state.selectedConversation?.conversation_id;
      const selected = state.conversations.find((item) => item.conversation_id === selectedId);
      const summary = data.summary || {};
      const visible = state.conversations.length;
      const privateMessages = kind === "group" ? 0 : (summary.private_messages ?? state.conversations.filter(item => item.type === "private").reduce((sum, item) => sum + (item.message_count || 0), 0));
      const groupMessages = kind === "private" ? 0 : (summary.group_messages ?? state.conversations.filter(item => item.type === "group").reduce((sum, item) => sum + (item.message_count || 0), 0));
      const totalMessages = kind === "private" ? privateMessages : kind === "group" ? groupMessages : (summary.messages ?? privateMessages + groupMessages);
      $("#historySummary").textContent = `${data.has_more ? "已显示 " : ""}${visible} 个聊天 · ${totalMessages} 条消息 · 个人消息 ${privateMessages} · 群聊消息 ${groupMessages} · 群目录 ${summary.directory_groups || 0}${data.sync_pending ? " · 正在补录历史消息…" : ""}`;
      renderConversations();
      if (selected) {
        await selectConversation(selected.conversation_id, {silent, cachedOnly: reuse, latest: options.latest, forceRefresh: options.forceRefresh});
      } else if (state.conversations.length) {
        await selectConversation(state.conversations[0].conversation_id, {silent: true, cachedOnly: reuse, latest: options.latest, forceRefresh: options.forceRefresh});
      } else {
        state.selectedConversation = null;
        ++state.messageLoad;
        state.historyMessagesLoading = false;
        state.historyOlderLoad += 1;
        state.historyHasMore = false;
        state.historyLoadingOlder = false;
        state.historyMessageQuery = "";
        state.selectedMessages = [];
        state.selectedSenderKey = "";
        state.selectedSenderMessageKey = "";
        const headerInfo = $("#conversationHeaderInfo");
        (headerInfo?.isConnected ? headerInfo : $("#conversationHeader")).textContent = "没有匹配的聊天";
        $("#messageList").removeAttribute("aria-busy");
        $("#messageList").innerHTML = '<div class="wechat-empty-canvas"><svg aria-hidden="true"><use href="#i-wechat-empty"/></svg><span class="visually-hidden">没有找到匹配消息</span></div>';
        $("#olderMessagesStatus").hidden = true;
        $("#conversationInspector").innerHTML = '<span class="eyebrow">聊天信息</span><p class="subtle">当前筛选没有匹配的聊天。</p>';
        $("#newMessageButton").hidden = true;
        if (typeof syncEmptyMessagePane === "function") syncEmptyMessagePane();
        if (typeof syncComposerState === "function") syncComposerState();
      }
      if (options.animate && load === state.historyLoad && requestAccount === state.historyAccount) {
        window.managerMotion?.enter($(".history-layout"));
      }
    } catch (error) { if (!silent) reportError(error); }
    finally {
      if (load === state.historyLoad) state.historyConversationsLoading = false;
    }
  }

  function canEditHistory(accountId = state.historyAccount) {
    const runtime = state.status?.runtime || {};
    return Boolean(accountId && accountId === state.historyAccount && accountId === state.historyReadyAccount
      && runtime.account_status_available !== false
      && String(runtime.wechat_identity || "").trim() === accountId);
  }

  function setHistoryActionsEnabled(enabled) {
    enabled = Boolean(enabled && state.historyAccount && state.historyReadyAccount === state.historyAccount
      && state.status?.runtime?.account_status_available !== false);
    const exportButton = $("#exportHistory");
    if (exportButton) {
      exportButton.disabled = !enabled || state.historyExporting;
      if (state.historyExporting) exportButton.setAttribute("aria-busy", "true");
      else exportButton.removeAttribute("aria-busy");
    }
    for (const id of ["#cleanHistory", "#deleteConversation"]) {
      const button = $(id);
      if (button) button.disabled = !enabled || !canEditHistory();
    }
    const refreshButton = $("#refreshHistory");
    if (refreshButton) {
      refreshButton.disabled = !state.historyAccount || state.status?.runtime?.account_status_available === false || state.historyManualRefresh;
      const sr = refreshButton.querySelector?.(".header-btn-sr");
      if (sr) sr.textContent = state.historyManualRefresh ? "刷新中…" : "刷新";
      else refreshButton.textContent = state.historyManualRefresh ? "刷新中…" : "刷新";
      refreshButton.classList?.toggle("is-busy", Boolean(state.historyManualRefresh));
    }
    for (const selector of ["#historySearch", "#historyDateRange"]) {
      const control = $(selector);
      if (control) control.disabled = !canReadHistory();
    }
    for (const selector of ["#historyKinds", "#historySearchBox", "#historyDateDialog"]) {
      const control = $(selector);
      if (control) control.inert = !canReadHistory();
    }
    if (typeof syncComposerState === "function") syncComposerState();
  }

  function suspendHistoryReads() {
    // Discard responses started before uncertainty, even if they return after
    // the same account recovers. Keep the verified cache and DOM untouched.
    state.historyMessageCacheEpoch += 1;
    state.historyMessageRequests.clear();
    state.historyLoad += 1;
    state.historyConversationsLoading = false;
    state.messageLoad += 1;
    state.historyMessagesLoading = false;
    state.historyOlderLoad += 1;
    state.historyLoadingOlder = false;
    $("#olderMessagesStatus").hidden = true;
    $("#messageList").removeAttribute("aria-busy");
  }

  function invalidateHistoryState() {
    social?.reset();
    suspendHistoryReads();
    state.historyMessageCache.clear();
    state.historyMessageDom = null;
    state.historyKindSelections = new Map();
    state.historyRenderedPanels?.clear();
    state.historyQrCache?.clear();
    window.closeMessageImagePreview?.();
    state.conversations = [];
    state.selectedConversation = null;
    state.selectedMessages = [];
    state.selectedSenderKey = "";
    state.selectedSenderMessageKey = "";
    state.historyHasMore = false;
    state.historyHasNewer = false;
    state.historyLoadingOlder = false;
    state.historyMessageQuery = "";
    state.historyReadyAccount = "";
    state.historyConversationSnapshot = null;
    state.historyConversationSnapshots?.clear();
    if (typeof syncEmptyMessagePane === "function") syncEmptyMessagePane();
    if (typeof resetHistoryDrawerState === "function") resetHistoryDrawerState();
  }

  function renderHistoryAccountGate(accountId) {
    const pending = Boolean(String(accountId || "").trim());
    const notice = state.historyActionNotice;
    const title = notice?.title || (pending ? "正在确认当前微信账号" : "授权并登录后查看聊天记录");
    const message = notice?.message || (pending
      ? "账号切换完成后，将只显示这个机器人微信号的聊天记录。"
      : "请先完成订阅授权，并登录授权绑定的机器人微信账号。");
    $("#historySummary").textContent = notice?.message || (pending ? "正在读取当前账号的聊天记录…" : "请先完成授权并登录微信");
    const itemsTarget = $("#conversationListItems")?.isConnected ? $("#conversationListItems") : $("#conversationList");
    itemsTarget.innerHTML = `<div class="empty-state compact"><div class="empty-symbol">空</div><h2>${title}</h2><p>${message}</p></div>`;
    const headerInfo = $("#conversationHeaderInfo")?.isConnected ? $("#conversationHeaderInfo") : $("#conversationHeader");
    headerInfo.textContent = notice || !pending ? "消息记录暂不可用" : "正在读取聊天记录…";
    $("#messageList").removeAttribute("aria-busy");
    const recovery = notice || !pending ? `<div class="button-row wechat-empty-actions"><button class="button secondary small" type="button" data-history-recovery="home">查看登录状态</button><button class="button ghost small" type="button" data-history-recovery="subscription">查看授权</button></div>` : "";
    $("#messageList").innerHTML = `<div class="wechat-empty-canvas"><svg aria-hidden="true"><use href="#i-wechat-empty"/></svg><span class="visually-hidden">${escapeHtml(title)} ${escapeHtml(message)}</span>${recovery}</div>`;
    $$('[data-history-recovery]', $("#messageList")).forEach((button) => button.addEventListener("click", () => {
      void navigate(button.dataset.historyRecovery).catch(reportError);
    }));
    $("#olderMessagesStatus").hidden = true;
    $("#conversationInspector").innerHTML = `<span class="eyebrow">聊天信息</span><p class="subtle">${message}</p>`;
    $("#newMessageButton").hidden = true;
    if (typeof syncEmptyMessagePane === "function") syncEmptyMessagePane();
    setHistoryActionsEnabled(false);
  }

  function handleHistoryActionDenied(result, accountId, action) {
    if (!result && accountId === state.historyAccount && !canReadHistory()) {
      throw new Error(`正在确认微信连接，本次${action}未执行，当前聊天记录已保留。`);
    }
    const denied = !result || result.requires_login || result.account_changed;
    if (!denied && accountId === state.historyAccount) return !canReadHistory();
    invalidateHistoryState();
    state.historyActionNotice = {
      title: "请检查微信登录与授权",
      message: denied
        ? `微信登录或授权状态已变化，本次${action}未执行。请检查后刷新消息中心再试。`
        : "操作期间微信账号已变化，请核对操作结果，检查当前账号后刷新消息中心。",
    };
    renderHistoryAccountGate(result?.requires_login ? "" : state.historyAccount);
    toast(state.historyActionNotice.message, "error");
    return true;
  }

  function historyFilters() {
    return {
      search: $("#historySearch").value,
      start: $("#historyStart").value,
      end: $("#historyEnd").value,
    };
  }

  function pagedHistoryFilters(before = null) {
    return {
      account_id: state.historyAccount,
      ...historyFilters(),
      paged: true,
      page_size: HISTORY_PAGE_SIZE,
      ...(before ? {before: {id: before.id, timestamp: before.timestamp}} : {}),
    };
  }

  function normalizeMessagePage(value) {
    if (Array.isArray(value)) {
      return {items: value.slice(-HISTORY_PAGE_SIZE), has_more: value.length > HISTORY_PAGE_SIZE, account_id: ""};
    }
    return {
      items: Array.isArray(value?.items) ? value.items : [],
      has_more: Boolean(value?.has_more),
      account_id: String(value?.account_id || "").trim(),
      requires_login: Boolean(value?.requires_login),
      account_changed: Boolean(value?.account_changed),
    };
  }

  function mergeMessages(...pages) {
    const messages = new Map();
    pages.flat().forEach((message) => messages.set(String(message.id), message));
    return [...messages.values()].sort((left, right) => (
      Number(left.timestamp || 0) - Number(right.timestamp || 0)
      || Number(left.id || 0) - Number(right.id || 0)
    ));
  }

  function historyMessageCacheKey(accountId, conversationId, query) {
    return JSON.stringify([String(accountId || ""), String(conversationId || ""), String(query || "")]);
  }

  function getHistoryMessageCacheEntry(key) {
    const entry = state.historyMessageCache.get(key);
    if (!entry) return null;
    state.historyMessageCache.delete(key);
    state.historyMessageCache.set(key, entry);
    return entry;
  }

  function setHistoryMessageCacheEntry(key, entry) {
    state.historyMessageCache.delete(key);
    state.historyMessageCache.set(key, entry);
    while (state.historyMessageCache.size > HISTORY_MESSAGE_CACHE_LIMIT) {
      const oldest = state.historyMessageCache.keys().next().value;
      state.historyMessageCache.delete(oldest);
    }
  }

  function saveSelectedHistoryMessages() {
    const selected = state.selectedConversation;
    if (!selected || !state.historyAccount || !state.historyMessageQuery) return;
    const key = historyMessageCacheKey(state.historyAccount, selected.conversation_id, state.historyMessageQuery);
    const previous = state.historyMessageCache.get(key);
    if (!previous && !state.selectedMessages.length) return;
    setHistoryMessageCacheEntry(key, {
      accountId: state.historyAccount,
      conversationId: selected.conversation_id,
      query: state.historyMessageQuery,
      messages: state.selectedMessages.slice(),
      hasMore: state.historyHasMore,
      hasNewer: state.historyHasNewer,
      scrollTop: $("#messageList").scrollTop,
      senderKey: state.selectedSenderKey,
      senderMessageKey: state.selectedSenderMessageKey,
      fetchedAt: previous?.fetchedAt || 0,
      revision: previous?.revision || "",
    });
  }

  function updateHistoryMessageScrollPosition() {
    const selected = state.selectedConversation;
    if (!selected || !state.historyAccount || !state.historyMessageQuery) return;
    const key = historyMessageCacheKey(state.historyAccount, selected.conversation_id, state.historyMessageQuery);
    const entry = state.historyMessageCache.get(key);
    if (entry) entry.scrollTop = $("#messageList").scrollTop;
  }

  function clearHistoryMessageCache() {
    state.historyMessageCacheEpoch += 1;
    state.historyMessageCache.clear();
    state.historyMessageRequests.clear();
  }

  function showHistoryNewerMessages() {
    const button = $("#newMessageButton");
    button.textContent = "回到最新消息";
    button.hidden = false;
  }

  function requestHistoryMessagePage(key, conversationId, filters) {
    const pending = state.historyMessageRequests.get(key);
    if (pending) return pending;
    const request = requestHistoryRead(api("get_messages", conversationId, filters)).then(normalizeMessagePage);
    state.historyMessageRequests.set(key, request);
    request.then(
      () => { if (state.historyMessageRequests.get(key) === request) state.historyMessageRequests.delete(key); },
      () => { if (state.historyMessageRequests.get(key) === request) state.historyMessageRequests.delete(key); },
    );
    return request;
  }

  function renderHistoryPanel(panel, markup, context = "") {
    const panels = state.historyRenderedPanels ||= new Map();
    const previous = panels.get(panel);
    if (previous?.account === state.historyAccount && previous.markup === markup
        && previous.context === context && previous.node === panel.firstElementChild) return false;
    panel.innerHTML = markup;
    panels.set(panel, {account: state.historyAccount, markup, context, node: panel.firstElementChild});
    return true;
  }

  function renderConversations() {
    const list = $("#conversationList");
    const container = $("#conversationListItems") || list;
    const previousScroll = list.scrollTop;
    const {normal, folded, expanded} = social?.order(state.conversations) || {normal:state.conversations,folded:[],expanded:false};
    const rows = items => items.map((item) => `
      <button class="conversation-item ${state.selectedConversation?.conversation_id === item.conversation_id ? "active" : ""}" data-conversation="${escapeHtml(item.conversation_id)}" data-type="${escapeHtml(item.type)}" title="${escapeHtml(item.display_name)}${item.conversation_id ? ` (${escapeHtml(item.conversation_id)})` : ""}">
        ${avatarMarkup("conversation-avatar", item.display_name, item.avatar)}
        <span class="conversation-main"><span class="conversation-line"><strong>${escapeHtml(item.display_name)}</strong><time>${escapeHtml(formatConversationTime(item.last_timestamp))}</time></span><small class="conversation-id">${escapeHtml(item.conversation_id)}</small><small class="conversation-preview"><span class="conversation-preview-text">${escapeHtml(item.last_content ? displayMessageContent(item.last_content) : (item.message_count ? `${item.message_count} 条本机消息` : "暂无本机消息"))}</span>${item.type === "group" && item.group_membership === "left" ? '<span class="conversation-left-group" role="img" aria-label="已退群，当前机器人已不在此群，历史消息仍可查看" title="已退群，当前机器人已不在此群，历史消息仍可查看"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10 4H5v16h5M10 12h11m-4-4 4 4-4 4"/></svg></span>' : ""}</small></span>
      </button>`).join("");
    const foldedGroup = folded.length ? `<button type="button" class="social-folded" aria-expanded="${expanded}" data-folded-chats>${icon('i-archive')}折叠的聊天（${folded.length}）${icon(expanded?'i-chevron-down':'i-chevron-right')}</button>${expanded?rows(folded):""}` : "";
    let markup = state.conversations.length ? rows(normal) + foldedGroup : '<div class="empty-state compact"><div class="empty-symbol">空</div><h2>没有找到聊天记录</h2><p>调整筛选条件或启动机器人接收新消息。</p></div>';
    if (state.historyConversationSnapshot?.data.has_more) {
      markup += '<button type="button" class="row-action" data-more-conversations>加载更多聊天</button>';
    }
    if (!renderHistoryPanel(container, markup)) return;
    container.querySelector("[data-folded-chats]")?.addEventListener("click", () => social?.toggleFolded());
    container.querySelector("[data-more-conversations]")?.addEventListener("click", async event => {
      const button = event.currentTarget;
      button.disabled = true;
      button.textContent = "正在读取…";
      try { await loadConversations({append: true}); }
      finally { button.disabled = false; button.textContent = "加载更多聊天"; }
    });
    $$(".conversation-item", container).forEach((button) => {
      button.addEventListener("click", () => selectConversation(button.dataset.conversation));
      button.addEventListener("contextmenu", (event) => {
        event.preventDefault();
        const convId = button.dataset.conversation || "";
        const item = state.conversations.find((entry) => entry.conversation_id === convId);
        if (!item) return;
        const isGroup = item.type === "group";
        const account = state.historyAccount;
        const menuItems = [
          ...(social?.sessionActions(item) || []),
          {
            label: isGroup ? "前往群聊配置" : "前往私聊配置",
            icon: "i-sliders",
            onSelect: () => { void openChatRules?.(item); },
          },
          {
            label: isGroup ? "本群定时任务" : "该联系人的定时任务",
            icon: "i-clock",
            onSelect: () => { void openScheduledForChat?.({type: item.type, id: item.conversation_id, name: item.display_name}, account); },
          },
          {
            label: isGroup ? "聊天信息与群规则" : "聊天信息与私聊规则",
            icon: "i-more",
            onSelect: async () => {
              if (state.selectedConversation?.conversation_id !== item.conversation_id) {
                await selectConversation(item.conversation_id);
              }
              setHistoryInspectorOpen(true);
            },
          },
          {divider: true},
          {
            label: isGroup ? "复制群标识" : "复制微信号",
            icon: "i-copy",
            onSelect: () => { void copyText(item.conversation_id, isGroup ? "群标识" : "微信号"); },
          },
        ];
        openHistoryContextMenu(event.clientX, event.clientY, menuItems);
      });
    });
    bindAvatarFallbacks(container);
    list.scrollTop = previousScroll;
  }

  function syncEmptyMessagePane() {
    const pane = $("#page-history .message-pane");
    if (!pane) return;
    pane.classList.toggle("is-empty", !state.selectedConversation?.conversation_id);
  }

  function renderConversationHeader(item) {
    ensureHistoryUiBound();
    syncEmptyMessagePane();
    const memberSuffix = item.type === "group" && Number.isInteger(item.member_count) && item.member_count > 0
      ? ` (${item.member_count})` : "";
    const headerInfo = $("#conversationHeaderInfo") || $("#conversationHeader");
    const policyEntry = historyDrawerPolicies.get(drawerKey(state.historyAccount, item.conversation_id));
    const policy = policyEntry?.data?.policy;
    let statusTone = "online";
    let statusLabel = `${item.message_count} 条消息`;
    if (policy) {
      if (policy.bot_enabled === false) {
        statusTone = "paused";
        statusLabel = "机器人已停用";
      } else if (item.type === "group") {
        const modeText = policy.reply_mode === "natural" ? "自然参与" : policy.reply_mode === "off" ? "仅功能响应" : "仅@回复";
        statusLabel = `机器人已开启 · ${modeText}`;
      } else {
        statusLabel = "机器人已开启 · 私聊回复";
      }
    }
    const updated = renderHistoryPanel(
      headerInfo,
      `<div class="conversation-header-main"><div class="conversation-header-title-row"><strong>${escapeHtml(item.display_name)}${escapeHtml(memberSuffix)}</strong><span class="status-badge ${statusTone} header-policy-pill"><span></span>${escapeHtml(statusLabel)}</span></div><span class="conversation-header-id visually-hidden">${escapeHtml(item.conversation_id)}</span></div>`,
    );
    syncInspectorToggleAria();
    syncComposerState();
    if (!updated) return;
    bindAvatarFallbacks(headerInfo);
  }

  function messagesSignature(messages) {
    return JSON.stringify(messages.map((message) => [
      message.id, message.timestamp, message.role, message.sender_id,
      message.sender_name, message.group_nickname, message.wechat_name, message.wechat_id,
      message.avatar, message.content, message.message_kind,
      message.quote_sender, message.quote_content, message.media_previews,
    ]));
  }

  function xmlFragment(content, tag) {
    const match = content.match(new RegExp(`<${tag}\\b[^>]*>([\\s\\S]*?)<\\/${tag}>`, "i"));
    return match ? match[1] : "";
  }

  function xmlText(content, tag, limit = 80) {
    let text = xmlFragment(content, tag).trim();
    if (text.startsWith("<![CDATA[") && text.endsWith("]]>")) text = text.slice(9, -3);
    if (/[<>]/.test(text)) return "";
    const decoded = text
      .replace(/&amp;/gi, "&")
      .replace(/&quot;/gi, '"')
      .replace(/&apos;/gi, "'");
    return /[<>]/.test(decoded) ? "" : decoded.replace(/\s+/g, " ").trim().slice(0, limit);
  }

  function quotedMessageContent(refermsg) {
    const labels = {3: "[图片]", 34: "[语音]", 42: "[名片]", 43: "[视频]", 47: "[表情]", 48: "[位置]", 49: "[卡片消息]"};
    const quoteType = xmlText(refermsg, "type");
    return labels[quoteType] || xmlText(refermsg, "content", 160) || "原消息不可用";
  }

  function rawMessagePresentation(value) {
    const content = String(value ?? "");
    const structuredXml = /^\s*(?:<\?xml[^>]*>\s*)?<(?:msg|appmsg|sysmsg)\b/i;
    const plain = {content, messageKind: "", quoteSender: "", quoteContent: "", preview: content};
    if (!structuredXml.test(content)) {
      if (/^\s*\[链接卡片\]/.test(content)) {
        const readable = content.replace(/https?:\/\/\S+/gi, "").replace(/\s*[·|]\s*$/g, "").replace(/\s+/g, " ").trim();
        return {...plain, content: readable || "[链接卡片]", preview: readable || "[链接卡片]"};
      }
      return plain;
    }
    const folded = content.toLowerCase();
    const summary = (text) => ({...plain, content: text, preview: text});
    if (/<revokemsg\b/i.test(content)) {
      const notice = xmlText(content, "replacemsg", 160) || "消息已撤回";
      return {...plain, content: notice, messageKind: "revoke", preview: `[撤回] ${notice}`};
    }
    if (/<appmsg\b/i.test(content)) {
      const withTitle = (label) => {
        const title = xmlText(content, "title");
        return summary(title ? `${label} ${title}` : label);
      };
      const appType = xmlText(content, "type");
      if (appType === "57" || folded.includes("<refermsg")) {
        const reply = xmlText(content, "title", 160) || "回复了一条消息";
        const refermsg = xmlFragment(content, "refermsg");
        const quoteSender = xmlText(refermsg, "displayname");
        const quoteContent = quotedMessageContent(refermsg);
        const attribution = quoteSender ? `引用 ${quoteSender}` : "引用消息";
        return {content: reply, messageKind: "quote", quoteSender, quoteContent, preview: `${reply} · ${attribution}：${quoteContent}`};
      }
      if (appType === "6") return withTitle("[文件]");
      if (appType === "5") return withTitle("[链接卡片]");
      if (["33", "36"].includes(appType)) return withTitle("[小程序]");
      if (appType === "19" || folded.includes("<recorditem")) return withTitle("[聊天记录]");
      return withTitle("[卡片消息]");
    }
    if (/<emoji\b/i.test(content)) return summary("[表情]");
    if (/<img\b/i.test(content)) return summary("[图片]");
    if (/<voicemsg\b/i.test(content)) return summary("[语音]");
    if (/<videomsg\b/i.test(content)) return summary("[视频]");
    if (/<location\b/i.test(content)) return summary("[位置]");
    return summary("[特殊消息]");
  }

  function messagePresentation(message) {
    if (message?.message_kind === "quote") {
      const content = String(message.content || "").trim() || "回复了一条消息";
      const quoteSender = String(message.quote_sender || "").trim();
      const quoteContent = String(message.quote_content || "").trim() || "原消息不可用";
      const attribution = quoteSender ? `引用 ${quoteSender}` : "引用消息";
      return {content, messageKind: "quote", quoteSender, quoteContent, preview: `${content} · ${attribution}：${quoteContent}`};
    }
    if (message?.message_kind === "revoke") {
      const content = String(message.content || "").trim() || "消息已撤回";
      return {content, messageKind: "revoke", quoteSender: "", quoteContent: "", preview: `[撤回] ${content}`};
    }
    return rawMessagePresentation(message?.content);
  }

  function displayMessageContent(value) {
    return rawMessagePresentation(value).preview;
  }

  function messageSenderKey(message) {
    if (!message || message.role === "assistant") return "";
    return String(message.sender_id || message.wechat_id || message.sender_name || message.group_nickname || "").trim();
  }

  function messageSenderName(message) {
    return message?.group_nickname || message?.wechat_name || message?.sender_name || message?.sender_id || "用户";
  }

  // A sender can have several visible messages. Selection is per message, not
  // per sender, so clicking one avatar never highlights the whole conversation.
  function messageSelectionKey(message) {
    const sender = messageSenderKey(message);
    if (!sender) return "";
    const identity = String(message?.id ?? "").trim()
      || `${String(message?.timestamp ?? "").trim()}::${String(message?.content ?? "").slice(0, 160)}`;
    return `${sender}::${identity}`;
  }

  function messageSenderIdentity(message) {
    return message?.wechat_id || message?.sender_id || "";
  }

  function messageBubbleMarkup(message) {
    const presentation = messagePresentation(message);
    if (presentation.messageKind === "quote") {
      const attribution = presentation.quoteSender ? `引用 · ${presentation.quoteSender}` : "引用消息";
      return `<div class="message-bubble message-bubble-quote"><p>${escapeHtml(presentation.content)}</p><blockquote><strong>${escapeHtml(attribution)}</strong><span>${escapeHtml(presentation.quoteContent)}</span></blockquote></div>`;
    }
    if (presentation.messageKind === "revoke") {
      const detail = presentation.content === "消息已撤回" ? "" : `<span>${escapeHtml(presentation.content)}</span>`;
      return `<div class="message-bubble message-bubble-notice" role="note"><strong>消息已撤回</strong>${detail}</div>`;
    }
    const previews = (Array.isArray(message.media_previews) ? message.media_previews : [])
      .slice(0, 4).filter((value) => typeof value === "string" && value.length <= 88000 && /^data:image\/webp;base64,[A-Za-z0-9+/=]+$/.test(value));
    const media = previews.length ? `<div class="message-media">${previews.map((src, index) => `<button class="message-image-preview" type="button" data-message-id="${escapeHtml(String(message.id ?? ""))}" data-image-index="${index}" aria-label="放大查看${presentation.content.includes("表情") ? "表情首帧" : "消息图片"}"><img src="${escapeHtml(src)}" alt="${presentation.content.includes("表情") ? "表情首帧" : "消息图片"}" loading="lazy" decoding="async"></button>`).join("")}</div>` : "";
    const caption = media && /^\[(图片|表情)\](\n\[(图片|表情)\])*$/.test(presentation.content) ? "" : escapeHtml(presentation.content);
    const bubble = caption || !media ? `<div class="message-bubble">${caption}</div>` : "";
    return `${media}${bubble}`;
  }

  function messageMarkup(message, {showDivider = false} = {}) {
    const assistant = message.role === "assistant";
    const name = assistant ? (message.sender_name || "机器人") : messageSenderName(message);
    const senderKey = messageSenderKey(message);
    const senderMessageKey = messageSelectionKey(message);
    const selected = !assistant && senderMessageKey && senderMessageKey === state.selectedSenderMessageKey;
    const relativeTime = formatChatTimestamp(message.timestamp);
    const exactTime = fullTime(message.timestamp);
    const dividerHtml = showDivider && relativeTime
      ? `<div class="message-time-divider" aria-hidden="true"><span>${escapeHtml(relativeTime)}</span></div>`
      : "";
    const avatar = assistant || !senderKey
      ? avatarMarkup("message-avatar", name, message.avatar)
      : `<button class="message-avatar-button${selected ? " selected" : ""}" type="button" data-sender-key="${escapeHtml(senderKey)}" data-sender-message-key="${escapeHtml(senderMessageKey)}" aria-label="选中消息发送者：${escapeHtml(name)}" aria-pressed="${selected ? "true" : "false"}">${avatarMarkup("message-avatar", name, message.avatar)}</button>`;
    const authorHtml = assistant || !senderKey
      ? `<span class="message-author-name">${escapeHtml(name)}</span>`
      : `<button type="button" class="message-author-name message-author-trigger" data-sender-key="${escapeHtml(senderKey)}" data-sender-message-key="${escapeHtml(senderMessageKey)}">${escapeHtml(name)}</button>`;
    return `<article class="message ${assistant ? "assistant" : ""}${dividerHtml ? " has-time-divider" : ""}">${dividerHtml}${avatar}<div class="message-content"><div class="message-meta"><span class="message-author">${authorHtml}</span><time title="${escapeHtml(exactTime)}">${escapeHtml(relativeTime)}</time></div>${messageBubbleMarkup(message)}</div></article>`;
  }

  function updateSelectedSenderButtons() {
    $$(".message-avatar-button", $("#messageList")).forEach((button) => {
      const selected = Boolean(state.selectedSenderMessageKey
        && button.dataset.senderMessageKey === state.selectedSenderMessageKey);
      button.classList.toggle("selected", selected);
      button.setAttribute("aria-pressed", String(selected));
    });
  }

  function findSenderMessage(senderKey, senderMessageKey = "") {
    if (!senderKey) return null;
    const messages = [...state.selectedMessages].reverse();
    return messages.find((message) => senderMessageKey && messageSelectionKey(message) === senderMessageKey)
      || messages.find((message) => messageSenderKey(message) === senderKey)
      || null;
  }

  function selectMessageSender(senderKey, {anchorEl = null, showCard = true, senderMessageKey = ""} = {}) {
    if (!senderKey) return;
    const sender = findSenderMessage(senderKey, senderMessageKey);
    if (!sender) return;
    state.selectedSenderKey = senderKey;
    state.selectedSenderMessageKey = senderMessageKey || messageSelectionKey(sender);
    saveSelectedHistoryMessages();
    updateSelectedSenderButtons();
    if (state.selectedConversation) renderDrawerSenderSlot(state.selectedConversation);
    if (showCard) {
      void openSenderProfileCard({
        user_id: sender.sender_id || "",
        wechat_id: sender.wechat_id || "",
        nickname: sender.wechat_name || sender.sender_name || "",
        group_nickname: sender.group_nickname || "",
        name: messageSenderName(sender),
        avatar: sender.avatar || "",
      }, anchorEl);
    }
  }

  function openSenderContextMenu(event, senderKey, anchorEl, senderMessageKey = "") {
    event.preventDefault();
    const sender = findSenderMessage(senderKey, senderMessageKey);
    if (!sender) return;
    const name = messageSenderName(sender);
    const userId = String(sender.sender_id || "").trim();
    const copyId = String(sender.wechat_id || sender.sender_id || "").trim();
    const isGroup = state.selectedConversation?.type === "group";
    const items = [];
    if (isGroup) {
      items.push({
        label: `@ ${name}`,
        icon: "i-at",
        onSelect: () => {
          insertMentionIntoComposer(userId, name);
        },
      });
    }
    const friendAction = isGroup && social?.memberAction(userId, name);
    if (friendAction) items.push(friendAction);
    items.push({
      label: "查看资料卡片",
      icon: "i-user-card",
      onSelect: () => selectMessageSender(senderKey, {anchorEl, showCard: true, senderMessageKey}),
    });
    if (copyId) {
      items.push({divider: true});
      items.push({
        label: sender.wechat_id && sender.wechat_id !== sender.sender_id ? "复制微信号" : "复制微信标识",
        icon: "i-copy",
        onSelect: () => { void copyText(copyId, sender.wechat_id && sender.wechat_id !== sender.sender_id ? "微信号" : "微信标识"); },
      });
    }
    openHistoryContextMenu(event.clientX, event.clientY, items);
  }

  function bindMessageSenderSelection(root = $("#messageList")) {
    $$(".message-media img", root).forEach((image) => {
      if (image.dataset.fallbackBound) return;
      image.dataset.fallbackBound = "true";
      const button = image.closest(".message-image-preview");
      button.addEventListener("click", () => {
        const conversationId = state.selectedConversation?.conversation_id || "";
        const accountId = state.historyAccount || "";
        const messageId = button.dataset.messageId || "";
        const imageIndex = Number.parseInt(button.dataset.imageIndex || "0", 10);
        const isCurrent = () => accountId === state.historyAccount
          && conversationId === state.selectedConversation?.conversation_id;
        const loadOriginal = conversationId && accountId && messageId
          ? async () => {
            const data = await requestHistoryRead(api("get_message_image", conversationId, messageId, imageIndex, accountId));
            if (data?.account_id && data.account_id !== accountId) throw new Error("微信账号已切换，请重新打开图片。");
            return data;
          }
          : null;
        window.openMessageImagePreview(image.src, image.alt, loadOriginal ? {loadOriginal, isCurrent} : {});
      });
      image.addEventListener("error", () => {
        const fallback = document.createElement("span");
        fallback.textContent = `${image.alt}暂不可用`;
        button.replaceWith(fallback);
      }, {once: true});
    });
    $$(".message-avatar-button, .message-author-trigger", root).forEach((button) => {
      if (button.dataset.senderSelectionBound === "true") return;
      button.dataset.senderSelectionBound = "true";
      button.addEventListener("click", (event) => {
        event.stopPropagation();
        selectMessageSender(button.dataset.senderKey || "", {
          anchorEl: button, showCard: true, senderMessageKey: button.dataset.senderMessageKey || "",
        });
      });
      button.addEventListener("contextmenu", (event) => {
        openSenderContextMenu(event, button.dataset.senderKey || "", button,
          button.dataset.senderMessageKey || "");
      });
    });
  }

  function renderMessages(messages, {forceBottom = false, nearBottom = true, restoreScrollTop = null} = {}) {
    const list = $("#messageList");
    const previousIds = new Set(state.selectedMessages.map((message) => message.id));
    const added = messages.filter((message) => !previousIds.has(message.id)).length;
    const previousScroll = list.scrollTop;
    // Reconcile within the exact account/conversation/filter context. Keep
    // existing media and avatar nodes alive when only newer messages arrive.
    const context = historyMessageCacheKey(state.historyAccount,
      state.selectedConversation?.conversation_id, state.historyMessageQuery);
    const previous = state.historyMessageDom;
    const rows = previous?.context === context ? previous.rows : new Map();
    const nextRows = new Map();
    let cursor = list.firstChild;
    for (let index = 0; index < messages.length; index += 1) {
      const message = messages[index];
      const showDivider = shouldShowTimeDivider(message, index > 0 ? messages[index - 1] : null);
      const key = String(message.id);
      const signature = `${messagesSignature([message])}:${showDivider ? 1 : 0}`;
      let row = rows.get(key);
      if (!row || row.signature !== signature) {
        const template = document.createElement("template");
        template.innerHTML = messageMarkup(message, {showDivider});
        row = {node: template.content.firstElementChild, signature};
      }
      if (row.node !== cursor) list.insertBefore(row.node, cursor);
      cursor = row.node.nextSibling;
      nextRows.set(key, row);
    }
    while (cursor) { const next = cursor.nextSibling; cursor.remove(); cursor = next; }
    if (!messages.length) list.innerHTML = '<div class="empty-state compact"><p>这个聊天暂无消息；群聊仍会保留在左侧目录中。</p></div>';
    state.historyMessageDom = {context, rows: nextRows};
    bindAvatarFallbacks(list);
    state.selectedMessages = messages;
    if (state.selectedSenderMessageKey
        && !messages.some((message) => messageSelectionKey(message) === state.selectedSenderMessageKey)) {
      state.selectedSenderMessageKey = "";
      saveSelectedHistoryMessages();
    }
    bindMessageSenderSelection(list);
    updateSelectedSenderButtons();
    const newButton = $("#newMessageButton");
    if (restoreScrollTop !== null && restoreScrollTop !== undefined) {
      list.scrollTop = Math.max(0, Math.min(Number(restoreScrollTop) || 0, list.scrollHeight - list.clientHeight));
      newButton.hidden = true;
    } else if (forceBottom || nearBottom) {
      list.scrollTop = list.scrollHeight;
      newButton.hidden = true;
    } else {
      list.scrollTop = previousScroll;
      if (added > 0) {
        newButton.textContent = `${added} 条新消息 · 查看`;
        newButton.hidden = false;
      }
    }
  }

  function prependOlderMessages(messages) {
    const existing = new Set(state.selectedMessages.map((message) => String(message.id)));
    const older = messages.filter((message) => !existing.has(String(message.id)));
    if (!older.length) return;
    const list = $("#messageList");
    const previousHeight = list.scrollHeight;
    const previousScroll = list.scrollTop;
    const olderHtml = older.map((msg, idx) => messageMarkup(msg, {
      showDivider: typeof shouldShowTimeDivider === "function" && shouldShowTimeDivider(msg, idx > 0 ? older[idx - 1] : null),
    })).join("");
    list.insertAdjacentHTML("afterbegin", olderHtml);
    bindAvatarFallbacks(list);
    list.scrollTop = previousScroll + (list.scrollHeight - previousHeight);
    state.selectedMessages = mergeMessages(older, state.selectedMessages);
    if (state.selectedMessages.length > HISTORY_MESSAGE_WINDOW_LIMIT) {
      state.selectedMessages = state.selectedMessages.slice(0, HISTORY_MESSAGE_WINDOW_LIMIT);
      while (list.children.length > HISTORY_MESSAGE_WINDOW_LIMIT) list.lastElementChild.remove();
      state.historyHasNewer = true;
      showHistoryNewerMessages();
    }
    if (state.historyMessageDom) {
      state.historyMessageDom.rows = new Map(state.selectedMessages.map((message, index) => [
        String(message.id), {
          node: list.children[index],
          signature: `${messagesSignature([message])}:${typeof shouldShowTimeDivider === "function" && shouldShowTimeDivider(message, index > 0 ? state.selectedMessages[index - 1] : null) ? 1 : 0}`,
        },
      ]));
    }
    bindMessageSenderSelection(list);
    updateSelectedSenderButtons();
    saveSelectedHistoryMessages();
  }

  async function selectConversation(conversationId, options = {}) {
    if (!canReadHistory()) return;
    const item = state.conversations.find((value) => value.conversation_id === conversationId);
    if (!item) return;
    const silent = options?.silent === true;
    const latest = options?.latest === true;
    const query = JSON.stringify(historyFilters());
    const changed = state.selectedConversation?.conversation_id !== conversationId || state.historyMessageQuery !== query;
    const list = $("#messageList");
    if (changed) saveSelectedHistoryMessages();
    state.selectedConversation = item;
    const selections = state.historyKindSelections ||= new Map();
    const selectionKey = JSON.stringify([state.historyAccount, JSON.stringify([state.historyAccount, historyFilters()]), state.historyKind]);
    selections.delete(selectionKey);
    selections.set(selectionKey, conversationId);
    while (selections.size > HISTORY_MESSAGE_CACHE_LIMIT) selections.delete(selections.keys().next().value);
    const requestAccount = state.historyAccount;
    const key = historyMessageCacheKey(requestAccount, conversationId, query);
    const cacheEntry = getHistoryMessageCacheEntry(key);
    if (changed) {
      state.selectedMessages = cacheEntry?.messages.slice() || [];
      state.selectedSenderKey = cacheEntry?.senderKey || "";
      state.selectedSenderMessageKey = cacheEntry?.senderMessageKey || "";
      state.historyHasMore = cacheEntry?.hasMore || false;
      state.historyHasNewer = cacheEntry?.hasNewer || false;
      state.historyLoadingOlder = false;
      state.historyMessageQuery = query;
      state.historyOlderLoad += 1;
      list.removeAttribute("aria-busy");
      $("#olderMessagesStatus").hidden = true;
      if (typeof closeComposerPopovers === "function") closeComposerPopovers();
      if (typeof clearComposerMentions === "function") clearComposerMentions();
    }
    renderConversations();
    renderConversationHeader(item);
    if (typeof loadDrawerPolicy === "function") void loadDrawerPolicy(item);
    // A directory poll can finish after upward paging has already started.
    // Keep that page's generation and reading position until it completes.
    if (!changed && !latest && state.historyLoadingOlder) {
      renderConversationInspector(item);
      return;
    }
    $("#newMessageButton").hidden = true;
    if (changed && cacheEntry) {
      renderMessages(state.selectedMessages, {restoreScrollTop: cacheEntry.scrollTop});
      renderConversationInspector(item);
    } else if (changed) {
      list.innerHTML = '<div class="loading-row message-read-status"><span>正在读取消息…</span><small>若长时间未读到记录，点击刷新。</small></div>';
      renderConversationInspector(item);
    }
    const load = ++state.messageLoad;
    const revision = JSON.stringify([item.message_count, item.last_timestamp]);
    const fresh = cacheEntry && Date.now() - cacheEntry.fetchedAt < HISTORY_MESSAGE_CACHE_TTL_MS
      && cacheEntry.revision === revision;
    if (!latest && (state.historyHasNewer || (options.cachedOnly && (cacheEntry || !changed))
        || (fresh && !options.forceRefresh))) {
      state.historyMessagesLoading = false;
      renderConversationInspector(item);
      if (state.historyHasNewer) showHistoryNewerMessages();
      return;
    }
    state.historyMessagesLoading = true;
    const cacheEpoch = state.historyMessageCacheEpoch;
    const filters = pagedHistoryFilters();
    try {
      const page = await requestHistoryMessagePage(key, conversationId, filters);
      if (requestAccount !== state.historyAccount || cacheEpoch !== state.historyMessageCacheEpoch || !canReadHistory()) return;
      if (page.requires_login || page.account_changed || page.account_id !== requestAccount) {
        invalidateHistoryState();
        renderHistoryAccountGate(page.requires_login ? "" : state.historyAccount);
        return;
      }
      const previous = getHistoryMessageCacheEntry(key);
      const current = load === state.messageLoad
        && state.selectedConversation?.conversation_id === conversationId
        && state.historyMessageQuery === query;
      const priorMessages = previous?.messages || (current ? state.selectedMessages : []);
      const nearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 80;
      const overlaps = !priorMessages.length || page.items.some((message) => priorMessages.some((prior) => prior.id === message.id));
      let messages = latest || !overlaps ? page.items : mergeMessages(priorMessages, page.items);
      let hasMore = latest || !overlaps || priorMessages.length <= page.items.length ? page.has_more : (previous?.hasMore ?? state.historyHasMore);
      // Returning from the tray must retain the visible window even when it was
      // at the bottom: a disconnected latest page would discard unread history.
      if (current && !latest && priorMessages.length && page.items.length
          && (!overlaps || (!nearBottom && messages.length > HISTORY_MESSAGE_WINDOW_LIMIT))) {
        state.historyHasNewer = true;
        saveSelectedHistoryMessages();
        showHistoryNewerMessages();
        return;
      }
      if (messages.length > HISTORY_MESSAGE_WINDOW_LIMIT) {
        messages = messages.slice(-HISTORY_MESSAGE_WINDOW_LIMIT);
        hasMore = true;
      }
      const scrollTop = current ? list.scrollTop : (previous?.scrollTop || cacheEntry?.scrollTop || 0);
      const senderKey = current ? state.selectedSenderKey : (previous?.senderKey || cacheEntry?.senderKey || "");
      const senderMessageKey = current
        ? state.selectedSenderMessageKey
        : (previous?.senderMessageKey || cacheEntry?.senderMessageKey || "");
      setHistoryMessageCacheEntry(key, {
        accountId: requestAccount,
        conversationId,
        query,
        messages,
        hasMore,
        hasNewer: false,
        scrollTop,
        senderKey,
        senderMessageKey,
        fetchedAt: Date.now(),
        revision,
      });
      if (current) {
        state.historyHasMore = hasMore;
        state.historyHasNewer = false;
        if (latest || (changed && !cacheEntry) || messagesSignature(messages) !== messagesSignature(state.selectedMessages)) {
          renderMessages(messages, {nearBottom, forceBottom: latest});
        }
        renderConversationInspector(item);
      }
    } catch (error) {
      if (canReadHistory() && changed && !cacheEntry && load === state.messageLoad && requestAccount === state.historyAccount
          && state.selectedConversation?.conversation_id === conversationId) {
        list.removeAttribute("aria-busy");
        list.innerHTML = '<div class="empty-state compact"><h2>暂时无法读取消息</h2><p>请点击刷新重试。</p></div>';
      }
      if (!silent && !cacheEntry && load === state.messageLoad) reportError(error);
    } finally {
      if (load === state.messageLoad) {
        state.historyMessagesLoading = false;
        if (state.historyHasNewer) showHistoryNewerMessages();
      }
    }
  }

  async function loadOlderMessages() {
    if (!canReadHistory()) return;
    const list = $("#messageList");
    const selected = state.selectedConversation;
    const oldest = state.selectedMessages[0];
    if (!selected || !oldest || !state.historyHasMore || state.historyLoadingOlder || state.historyMessagesLoading || list.scrollTop > HISTORY_PRELOAD_THRESHOLD) return;
    state.historyLoadingOlder = true;
    const request = ++state.historyOlderLoad;
    const messageGeneration = state.messageLoad;
    const requestAccount = state.historyAccount;
    const status = $("#olderMessagesStatus");
    list.setAttribute("aria-busy", "true");
    const feedbackTimer = window.setTimeout(() => {
      if (request === state.historyOlderLoad) status.hidden = false;
    }, 300);
    try {
      const page = normalizeMessagePage(await requestHistoryRead(api("get_messages", selected.conversation_id, pagedHistoryFilters(oldest))));
      if (request !== state.historyOlderLoad || messageGeneration !== state.messageLoad || requestAccount !== state.historyAccount
          || state.selectedConversation?.conversation_id !== selected.conversation_id || !canReadHistory()) return;
      if (page.requires_login || page.account_changed || page.account_id !== requestAccount) {
        invalidateHistoryState();
        renderHistoryAccountGate(page.requires_login ? "" : state.historyAccount);
        return;
      }
      state.historyHasMore = page.has_more;
      prependOlderMessages(page.items);
    } catch (error) {
      if (request === state.historyOlderLoad) reportError(error);
    } finally {
      window.clearTimeout(feedbackTimer);
      if (request === state.historyOlderLoad) {
        state.historyLoadingOlder = false;
        status.hidden = true;
        list.removeAttribute("aria-busy");
      }
    }
  }

  async function pollHistory() {
    if (document.visibilityState === "hidden" || state.activePage !== "history" || state.historyPolling || state.historyLoadingOlder
        || state.historyConversationsLoading || state.historyMessagesLoading
        || !state.historyAccount || state.status?.runtime?.account_status_available === false) return;
    state.historyPolling = true;
    try {
      await loadConversations({silent: true});
    } finally { state.historyPolling = false; }
  }

  async function loadGroupQrCode(item, button, {refresh = false, restoreFocus = false} = {}) {
    const account = state.historyAccount;
    const epoch = state.historyMessageCacheEpoch;
    const key = JSON.stringify([account, item.conversation_id]);
    button.dataset.qrKey = key;
    const cache = state.historyQrCache ||= new Map();
    button.disabled = true;
    button.textContent = "加载中";
    if (!account || state.status?.runtime?.account_status_available === false) {
      button.textContent = "未连接";
      button.title = "连接微信后可查看群二维码";
      return;
    }
    let entry = cache.get(key);
    if (refresh || !entry || entry.expires <= Date.now()) {
      entry = {expires: Infinity};
      entry.request = requestHistoryRead(api("get_group_qrcode", account, item.conversation_id)).then((data) => {
        if (data.account_id !== account || data.group_id !== item.conversation_id) throw new Error("微信账号或群聊已变化，请重新选择。");
        const src = data.image_data_url;
        if (typeof src !== "string" || src.length > 2 * 1024 * 1024 + 64
            || !/^data:image\/(jpeg|png);base64,[A-Za-z0-9+/=]+$/.test(src)) throw new Error("群二维码图片格式不正确。");
        entry.src = src;
        entry.expires = Date.now() + 5 * 60 * 1000;
      }).catch((error) => {
        entry.error = error.message || "群二维码暂不可用";
        entry.expires = error.product?.retryable === false ? Infinity : Date.now() + 15000;
      });
      cache.set(key, entry);
      while (cache.size > 32) cache.delete(cache.keys().next().value);
    }
    await entry.request;
    if (!button.isConnected || account !== state.historyAccount || epoch !== state.historyMessageCacheEpoch
        || state.selectedConversation?.conversation_id !== item.conversation_id) return;
    button.disabled = false;
    if (entry.src) {
      button.innerHTML = `<img src="${escapeHtml(entry.src)}" alt="${escapeHtml(item.display_name)}的群二维码">`;
      button.title = "点击放大群二维码，放大后右键复制图片";
      button.setAttribute("aria-label", "放大查看群二维码");
      button.onclick = () => window.openGroupQrPreview(entry.src, `${item.display_name} · 群二维码`);
      button.querySelector("img").addEventListener("error", () => {
        cache.delete(key);
        button.textContent = "重试";
        button.title = "群二维码图片加载失败，点击重试";
        button.setAttribute("aria-label", "重新获取群二维码");
        button.onclick = () => loadGroupQrCode(item, button, {refresh: true});
      }, {once: true});
    } else {
      button.textContent = "重试";
      button.title = entry.error;
      button.setAttribute("aria-label", "重新获取群二维码");
      button.onclick = () => loadGroupQrCode(item, button, {refresh: true});
    }
    if (restoreFocus && document.activeElement === document.body) button.focus();
  }

  function drawerKey(accountId, conversationId) {
    return JSON.stringify([String(accountId || ""), String(conversationId || "")]);
  }

  function resetHistoryDrawerState() {
    historyDrawerPolicies = new Map();
    historyDrawerDrafts = new Map();
    historyDrawerMembers = new Map();
    historyDrawerMembersExpanded = new Set();
    historyDrawerMemberSearch = new Map();
    historyDrawerPolicySaving = new Set();
    historySenderProfileCache = new Map();
    historyChatProfiles?.invalidate?.();
    clearComposerMentions();
    closeComposerPopovers();
    closeHistoryContextMenu();
    closeSenderProfileCard();
    syncComposerState();
  }

  function isHistoryInspectorOpen() {
    const layout = $(".history-layout");
    if (!layout) return false;
    return window.innerWidth <= 1220
      ? layout.classList.contains("inspector-drawer-open") && !layout.classList.contains("inspector-animating-out")
      : !layout.classList.contains("inspector-collapsed") && !layout.classList.contains("inspector-animating-out");
  }

  function syncInspectorToggleAria() {
    const toggle = $("#toggleHistoryInspector");
    if (toggle) toggle.setAttribute("aria-expanded", String(isHistoryInspectorOpen()));
  }

  function setHistoryInspectorOpen(open) {
    const layout = $(".history-layout");
    if (!layout) return;
    window.clearTimeout(historyDrawerCloseTimer);
    historyDrawerCloseTimer = 0;
    const reducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
    const narrow = window.innerWidth <= 1220;
    const wasOpen = narrow
      ? layout.classList.contains("inspector-drawer-open") && !layout.classList.contains("inspector-animating-out")
      : !layout.classList.contains("inspector-collapsed") && !layout.classList.contains("inspector-animating-out");
    if (open) {
      layout.classList.remove("inspector-animating-out");
      if (narrow) layout.classList.add("inspector-drawer-open");
      else layout.classList.remove("inspector-collapsed");
      if (!wasOpen && !reducedMotion) {
        layout.classList.remove("inspector-animating-in");
        void layout.offsetWidth;
        layout.classList.add("inspector-animating-in");
        historyDrawerCloseTimer = window.setTimeout(() => {
          historyDrawerCloseTimer = 0;
          layout.classList.remove("inspector-animating-in");
        }, 240);
      }
    } else {
      layout.classList.remove("inspector-animating-in");
      if (wasOpen) {
        if (reducedMotion) {
          if (narrow) layout.classList.remove("inspector-drawer-open");
          else layout.classList.add("inspector-collapsed");
        } else {
          layout.classList.add("inspector-animating-out");
          historyDrawerCloseTimer = window.setTimeout(() => {
            historyDrawerCloseTimer = 0;
            if (narrow) layout.classList.remove("inspector-drawer-open");
            else layout.classList.add("inspector-collapsed");
            layout.classList.remove("inspector-animating-out");
            syncInspectorToggleAria();
          }, 190);
        }
      } else {
        if (narrow) layout.classList.remove("inspector-drawer-open");
        else layout.classList.add("inspector-collapsed");
        layout.classList.remove("inspector-animating-out");
      }
    }
    syncInspectorToggleAria();
    if (open && state.selectedConversation) {
      void social?.showRoom(true);
      const item = state.selectedConversation;
      void loadDrawerPolicy(item);
      if (item.type === "group") void loadDrawerMembers(item.conversation_id);
    }
  }

  function closeComposerPopovers() {
    const emojiPop = $("#composerEmojiPopover");
    const atPop = $("#composerAtPopover");
    if (emojiPop) emojiPop.hidden = true;
    if (atPop) atPop.hidden = true;
    $("#composerEmojiBtn")?.setAttribute("aria-expanded", "false");
    $("#composerAtBtn")?.setAttribute("aria-expanded", "false");
  }

  function clearComposerMentions() {
    historyComposerMentions = new Map();
  }

  function canSendChatMessage() {
    const runtime = state.status?.runtime || {};
    const online = Boolean(state.status?.online || (runtime.connection_ready && runtime.hook_ready));
    return Boolean(
      canEditHistory()
      && state.selectedConversation?.conversation_id
      && online
      && !historyComposerSending
    );
  }

  function syncComposerState() {
    const input = $("#historyComposerInput");
    const sendBtn = $("#historySendBtn");
    const hint = $("#historyComposerHint");
    const atBtn = $("#composerAtBtn");
    if (!input || !sendBtn) return;
    const item = state.selectedConversation;
    const isGroup = item?.type === "group";
    if (atBtn) atBtn.hidden = !isGroup;
    const ready = canSendChatMessage();
    const hasAccount = canEditHistory();
    const runtime = state.status?.runtime || {};
    const online = Boolean(state.status?.online || (runtime.connection_ready && runtime.hook_ready));
    const canType = Boolean(hasAccount && item?.conversation_id);
    input.disabled = !canType || historyComposerSending;
    input.placeholder = !item
      ? "选择左侧会话后可发送消息"
      : isGroup
        ? "以机器人身份发送消息到本群（Enter 发送，Shift+Enter 换行）"
        : "以机器人身份发送消息给该联系人（Enter 发送，Shift+Enter 换行）";
    for (const selector of ["#composerEmojiBtn", "#composerImageBtn", "#composerFileBtn", "#composerAtBtn"]) {
      const btn = $(selector);
      if (btn) btn.disabled = !ready;
    }
    const hasText = Boolean(input.value.trim());
    sendBtn.disabled = !ready || !hasText;
    sendBtn.classList.toggle("ready", ready && hasText);
    sendBtn.textContent = historyComposerSending ? "发送中…" : "发送";
    if (hint) {
      if (!state.historyAccount) {
        hint.textContent = "请先授权并登录绑定的微信账号";
      } else if (!online) {
        hint.textContent = "机器人未在线，请在运行中心启动机器人后发送消息";
      } else if (!item) {
        hint.textContent = `当前账号：${state.historyAccount}`;
      } else if (item.type === "group" && item.group_membership === "left") {
        hint.textContent = "当前账号已不在该群中，仅可查看本机历史副本";
      } else {
        hint.textContent = `当前账号：${state.historyAccount} · 本机消息副本自动归档`;
      }
    }
  }

  function insertTextIntoComposer(snippet) {
    const input = $("#historyComposerInput");
    if (!input || input.disabled) return;
    const start = input.selectionStart ?? input.value.length;
    const end = input.selectionEnd ?? input.value.length;
    input.value = input.value.slice(0, start) + snippet + input.value.slice(end);
    const nextPos = start + snippet.length;
    input.selectionStart = nextPos;
    input.selectionEnd = nextPos;
    input.focus();
    syncComposerState();
  }

  function insertMentionIntoComposer(userId, displayName) {
    const cleanName = String(displayName || userId || "").trim();
    if (!cleanName) return;
    const token = `@${cleanName} `;
    if (userId) historyComposerMentions.set(cleanName, userId);
    insertTextIntoComposer(token);
  }

  function activeComposerAtList(text) {
    const ids = [];
    for (const [label, userId] of historyComposerMentions.entries()) {
      if (text.includes(`@${label}`) && !ids.includes(userId)) ids.push(userId);
    }
    return ids;
  }

  async function sendComposerPayload(payload) {
    const item = state.selectedConversation;
    const accountId = state.historyAccount;
    if (!item?.conversation_id || !canSendChatMessage()) return;
    if (item.type === "group" && item.group_membership === "left") {
      toast("当前账号已不在该群中，无法发送消息。", "error");
      return;
    }
    historyComposerSending = true;
    closeComposerPopovers();
    syncComposerState();
    try {
      const result = await api("send_chat_message", item.conversation_id, payload, accountId);
      if (result?.requires_login || result?.account_changed) {
        handleHistoryActionDenied(result, accountId, "发送消息");
        return;
      }
      if (payload.kind === "text") {
        const input = $("#historyComposerInput");
        if (input) input.value = "";
        clearComposerMentions();
      }
      clearHistoryMessageCache();
      await loadConversations({silent: true, latest: true, forceRefresh: true});
    } catch (error) {
      reportError(error);
    } finally {
      historyComposerSending = false;
      syncComposerState();
      $("#historyComposerInput")?.focus();
    }
  }

  async function sendComposerText() {
    const input = $("#historyComposerInput");
    if (!input) return;
    const text = input.value.trim();
    if (!text) return;
    const isGroup = state.selectedConversation?.type === "group";
    const atList = isGroup ? activeComposerAtList(text) : [];
    const payload = atList.length ? {kind: "text", text, at_list: atList} : {kind: "text", text};
    await sendComposerPayload(payload);
  }

  async function sendComposerAttachment(kind) {
    const accountId = state.historyAccount;
    if (!canSendChatMessage()) return;
    closeComposerPopovers();
    try {
      const picked = await api("pick_chat_attachment", kind, accountId);
      if (picked?.requires_login || picked?.account_changed) {
        handleHistoryActionDenied(picked, accountId, "选择文件");
        return;
      }
      if (!picked || picked.cancelled) {
        if (picked?.preview) toast("预览模式不弹出系统文件框，正式客户端可直接选择并发送。");
        return;
      }
      await sendComposerPayload({kind, file_path: picked.path, file_name: picked.name});
    } catch (error) {
      reportError(error);
    }
  }

  function renderAtPopover() {
    const popover = $("#composerAtPopover");
    const item = state.selectedConversation;
    if (!popover || !item || item.type !== "group") return;
    const key = drawerKey(state.historyAccount, item.conversation_id);
    const entry = historyDrawerMembers.get(key);
    const members = entry?.items || [];
    const header = `<div class="at-popover-head"><strong>选择要 @ 的群成员</strong><input type="search" class="at-popover-search" id="composerAtSearch" placeholder="筛选成员…" autocomplete="off"></div>`;
    const listHtml = entry?.loading
      ? '<div class="at-popover-empty">正在读取群成员…</div>'
      : `<div class="at-popover-list" id="composerAtList">
          <button type="button" class="at-popover-item" data-at-id="notify@all" data-at-name="所有人"><span class="at-badge">@</span><strong>所有人</strong></button>
          ${members.slice(0, 60).map((member) => {
            const label = member.group_nickname || member.name || member.wechat_id || member.user_id || "群成员";
            return `<button type="button" class="at-popover-item" data-at-id="${escapeHtml(member.user_id || "")}" data-at-name="${escapeHtml(label)}">${avatarMarkup("at-mini-avatar", label, member.avatar)}<span><strong>${escapeHtml(label)}</strong>${member.wechat_id ? `<small>${escapeHtml(member.wechat_id)}</small>` : ""}</span></button>`;
          }).join("")}
        </div>`;
    popover.innerHTML = `${header}${listHtml}`;
    bindAvatarFallbacks(popover);
    const search = $("#composerAtSearch", popover);
    search?.addEventListener("input", () => {
      const kw = search.value.trim().toLocaleLowerCase("zh-CN");
      $$(".at-popover-item", popover).forEach((btn) => {
        const text = `${btn.dataset.atName || ""} ${btn.dataset.atId || ""}`.toLocaleLowerCase("zh-CN");
        btn.hidden = Boolean(kw && !text.includes(kw));
      });
    });
    $$(".at-popover-item", popover).forEach((btn) => btn.addEventListener("click", () => {
      insertMentionIntoComposer(btn.dataset.atId || "", btn.dataset.atName || "");
      closeComposerPopovers();
    }));
  }

  function ensureHistoryUiBound() {
    if (historyUiBound) return;
    historyUiBound = true;
    $("#toggleHistoryInspector")?.addEventListener("click", () => {
      setHistoryInspectorOpen(!isHistoryInspectorOpen());
    });
    window.addEventListener("resize", syncInspectorToggleAria);
    // Scope dismissal to the chat canvas. The drawer, its controls and detached
    // popovers keep their normal clicks; unsaved policy drafts are retained.
    $("#page-history")?.addEventListener("click", (event) => {
      if (!isHistoryInspectorOpen() || !event.target?.closest) return;
      if (event.target.closest("#conversationInspector, #toggleHistoryInspector, #historyContextMenu, #senderProfileCard, [role=dialog], button, input, select, textarea, a")) return;
      setHistoryInspectorOpen(false);
    });
    const emojiPop = $("#composerEmojiPopover");
    if (emojiPop) {
      emojiPop.innerHTML = `<div class="emoji-grid">${COMPOSER_EMOJIS.map((ch) => `<button type="button" class="emoji-cell" data-emoji="${ch}" aria-label="插入表情 ${ch}">${ch}</button>`).join("")}</div>`;
      $$(".emoji-cell", emojiPop).forEach((btn) => btn.addEventListener("click", () => {
        insertTextIntoComposer(btn.dataset.emoji || "");
        closeComposerPopovers();
      }));
    }
    $("#composerEmojiBtn")?.addEventListener("click", (event) => {
      event.stopPropagation();
      const pop = $("#composerEmojiPopover");
      if (!pop) return;
      const next = pop.hidden;
      closeComposerPopovers();
      pop.hidden = !next;
      $("#composerEmojiBtn")?.setAttribute("aria-expanded", String(next));
    });
    $("#composerImageBtn")?.addEventListener("click", () => { void sendComposerAttachment("image"); });
    $("#composerFileBtn")?.addEventListener("click", () => { void sendComposerAttachment("file"); });
    $("#composerAtBtn")?.addEventListener("click", async (event) => {
      event.stopPropagation();
      const pop = $("#composerAtPopover");
      const item = state.selectedConversation;
      if (!pop || !item || item.type !== "group") return;
      const next = pop.hidden;
      closeComposerPopovers();
      pop.hidden = !next;
      $("#composerAtBtn")?.setAttribute("aria-expanded", String(next));
      if (next) {
        renderAtPopover();
        await loadDrawerMembers(item.conversation_id);
        if (!pop.hidden) {
          renderAtPopover();
          $("#composerAtSearch", pop)?.focus();
        }
      }
    });
    const input = $("#historyComposerInput");
    input?.addEventListener("compositionstart", () => { historyComposerComposing = true; });
    input?.addEventListener("compositionend", () => { historyComposerComposing = false; syncComposerState(); });
    input?.addEventListener("input", () => syncComposerState());
    input?.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey && !historyComposerComposing && !event.isComposing) {
        event.preventDefault();
        if (canSendChatMessage() && input.value.trim()) void sendComposerText();
      } else if (event.key === "Escape") {
        closeComposerPopovers();
      }
    });
    $("#historySendBtn")?.addEventListener("click", () => { void sendComposerText(); });
    document.addEventListener("click", (event) => {
      if (!event.target?.closest?.(".composer-toolbar")) closeComposerPopovers();
      if (!event.target?.closest?.("#historyContextMenu")) closeHistoryContextMenu();
      if (!event.target?.closest?.("#senderProfileCard") && !event.target?.closest?.(".message-avatar-button, .message-author-trigger")) {
        closeSenderProfileCard();
      }
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        closeHistoryContextMenu();
        closeSenderProfileCard();
      }
    });
    window.addEventListener("blur", closeHistoryContextMenu);
    $("#conversationList")?.addEventListener("scroll", closeHistoryContextMenu, {passive: true});
    $("#messageList")?.addEventListener("scroll", () => {
      closeHistoryContextMenu();
    }, {passive: true});
    syncInspectorToggleAria();
    syncComposerState();
  }

  async function loadDrawerMembers(groupId, force = false) {
    const account = state.historyAccount;
    if (!canReadHistory() || !account || !groupId) return;
    const key = drawerKey(account, groupId);
    const existing = historyDrawerMembers.get(key);
    if (existing?.loading || (!force && existing && !existing.error)) return;
    historyDrawerMembers.set(key, {loading: true, items: existing?.items || [], total: existing?.total || 0});
    renderDrawerMembersSlot();
    try {
      const data = await requestHistoryRead(api("get_group_members", groupId));
      if (account !== state.historyAccount) return;
      const items = Array.isArray(data?.items) ? data.items : [];
      const total = Number.isSafeInteger(data?.total) ? data.total : items.length;
      historyDrawerMembers.set(key, {loading: false, items, total, truncated: Boolean(data?.truncated)});
    } catch (error) {
      if (account !== state.historyAccount) return;
      historyDrawerMembers.set(key, {loading: false, items: [], total: 0, error: error?.message || "成员暂不可读"});
    }
    renderDrawerMembersSlot();
  }

  async function loadDrawerPolicy(item, force = false) {
    const account = state.historyAccount;
    if (!canReadHistory() || !account || !item?.conversation_id) return;
    const key = drawerKey(account, item.conversation_id);
    const existing = historyDrawerPolicies.get(key);
    if (existing?.loading || (!force && existing && !existing.error)) return;
    historyDrawerPolicies.set(key, {loading: true, data: existing?.data || null});
    renderDrawerPolicySlot();
    try {
      const method = item.type === "group" ? "get_group_policy" : "get_private_policy";
      const data = await requestHistoryRead(api(method, account, item.conversation_id));
      if (account !== state.historyAccount) return;
      historyDrawerPolicies.set(key, {loading: false, data});
      if (force) historyDrawerDrafts.delete(key);
    } catch (error) {
      if (account !== state.historyAccount) return;
      historyDrawerPolicies.set(key, {loading: false, error: error?.message || "规则暂时无法读取。"});
    }
    if (state.selectedConversation?.conversation_id === item.conversation_id) {
      renderConversationHeader(item);
      renderDrawerPolicySlot();
    }
  }

  function renderDrawerMembersGrid(container, item, entry, key) {
    const total = entry?.total || item.member_count || entry?.items?.length || 0;
    const expanded = historyDrawerMembersExpanded.has(key);
    const query = String(historyDrawerMemberSearch.get(key) || "").trim();
    const keyword = query.toLocaleLowerCase("zh-CN");
    const items = entry?.items || [];
    const filtered = keyword
      ? items.filter((member) => [member.group_nickname, member.name, member.wechat_id, member.user_id]
        .some((field) => String(field || "").toLocaleLowerCase("zh-CN").includes(keyword)))
      : items;
    const visible = keyword ? filtered.slice(0, 60) : (expanded ? filtered.slice(0, 49) : filtered.slice(0, 9));
    const remaining = keyword ? Math.max(0, filtered.length - visible.length) : Math.max(0, total - visible.length);

    if (!entry || entry.loading) {
      container.innerHTML = '<div class="drawer-muted-note">正在读取群成员…</div>';
      return;
    }
    if (entry.error) {
      container.innerHTML = `<div class="drawer-muted-note">${escapeHtml(entry.error)} <button type="button" class="drawer-inline-link" id="retryDrawerMembers">重试</button></div>`;
      $("#retryDrawerMembers", container)?.addEventListener("click", () => { void loadDrawerMembers(item.conversation_id, true); });
      return;
    }
    if (!items.length) {
      container.innerHTML = '<div class="drawer-muted-note">当前缓存暂无群成员明细</div>';
      return;
    }
    if (keyword && !filtered.length) {
      container.innerHTML = '<div class="drawer-muted-note">未找到匹配的群成员</div>';
      return;
    }
    const filterMeta = keyword ? `<div class="drawer-member-filter-meta">匹配 ${filtered.length} / ${items.length} 人</div>` : "";
    const moreTile = keyword
      ? (remaining > 0 ? `<div class="drawer-muted-note">仅显示前 60 位匹配成员，请继续输入缩小范围</div>` : "")
      : remaining > 0
        ? `<button type="button" class="drawer-member-tile drawer-member-more" id="toggleDrawerMembersMore" aria-expanded="${expanded}"><span class="drawer-member-plus">+</span><span>${expanded ? "收起" : `+${remaining}`}</span></button>`
        : expanded && items.length > 9
          ? `<button type="button" class="drawer-member-tile drawer-member-more" id="toggleDrawerMembersMore" aria-expanded="true"><span class="drawer-member-plus">−</span><span>收起</span></button>`
          : "";
    container.innerHTML = `${filterMeta}<div class="drawer-member-grid">${visible.map((member) => {
      const name = member.group_nickname || member.name || member.wechat_id || member.user_id || "成员";
      const subId = member.wechat_id || member.user_id || "";
      return `<button type="button" class="drawer-member-tile" data-member-id="${escapeHtml(member.user_id || "")}" data-member-name="${escapeHtml(name)}" title="${escapeHtml(name)}${subId ? ` (${escapeHtml(subId)})` : ""} · 左键查看资料，右键更多操作">${avatarMarkup("drawer-member-avatar", name, member.avatar)}<span>${escapeHtml(name)}</span></button>`;
    }).join("")}${!keyword ? moreTile : ""}</div>${keyword ? moreTile : ""}`;
    bindAvatarFallbacks(container);
    $("#toggleDrawerMembersMore", container)?.addEventListener("click", () => {
      if (historyDrawerMembersExpanded.has(key)) historyDrawerMembersExpanded.delete(key);
      else historyDrawerMembersExpanded.add(key);
      renderDrawerMembersGrid(container, item, entry, key);
    });
    $$(".drawer-member-tile[data-member-id]", container).forEach((btn) => {
      const memberId = btn.dataset.memberId || "";
      const memberName = btn.dataset.memberName || "";
      const memberObj = items.find((m) => m.user_id === memberId) || {user_id: memberId, name: memberName};
      btn.addEventListener("click", (event) => {
        event.stopPropagation();
        void openSenderProfileCard(memberObj, btn);
      });
      btn.addEventListener("contextmenu", (event) => {
        event.preventDefault();
        openHistoryContextMenu(event.clientX, event.clientY, [
          {label: `@ ${memberName}`, icon: "i-at", onSelect: () => insertMentionIntoComposer(memberId, memberName)},
          ...[social?.memberAction(memberId,memberName)].filter(Boolean),
          {label: "查看资料卡片", icon: "i-user-card", onSelect: () => { void openSenderProfileCard(memberObj, btn); }},
          ...(memberObj.wechat_id || memberId ? [
            {divider: true},
            {label: memberObj.wechat_id ? "复制微信号" : "复制微信标识", icon: "i-copy", onSelect: () => { void copyText(memberObj.wechat_id || memberId, memberObj.wechat_id ? "微信号" : "微信标识"); }},
          ] : []),
        ]);
      });
    });
  }

  function renderDrawerMembersSlot() {
    const slot = $("#drawerMembersSection");
    const item = state.selectedConversation;
    if (!slot || !item || item.type !== "group") return;
    const key = drawerKey(state.historyAccount, item.conversation_id);
    const entry = historyDrawerMembers.get(key);
    const total = entry?.total || item.member_count || entry?.items?.length || 0;
    const query = String(historyDrawerMemberSearch.get(key) || "");
    const existingInput = $("#drawerMemberSearch", slot);
    const existingGrid = $("#drawerMemberGridBody", slot);
    if (existingInput && existingGrid && slot.dataset.memberKey === key) {
      const headLabel = $("#drawerMembersTitle", slot);
      if (headLabel) headLabel.textContent = `群成员${total ? ` (${total})` : ""}`;
      const refreshBtn = $("#refreshDrawerMembers", slot);
      if (refreshBtn) refreshBtn.disabled = Boolean(entry?.loading);
      renderDrawerMembersGrid(existingGrid, item, entry, key);
      return;
    }
    slot.dataset.memberKey = key;
    slot.innerHTML = `
      <div class="drawer-section-head"><span id="drawerMembersTitle">群成员${total ? ` (${total})` : ""}</span><button type="button" class="drawer-inline-link" id="refreshDrawerMembers"${entry?.loading ? " disabled" : ""}>刷新</button></div>
      <label class="drawer-member-search" aria-label="搜索群成员">
        ${icon("i-search")}
        <input type="search" id="drawerMemberSearch" placeholder="搜索昵称或 wxid" autocomplete="off" value="${escapeHtml(query)}">
        <button type="button" class="drawer-member-search-clear" id="clearDrawerMemberSearch" aria-label="清空成员搜索"${query ? "" : " hidden"}>×</button>
      </label>
      <div id="drawerMemberGridBody"></div>`;
    const gridHost = $("#drawerMemberGridBody", slot);
    const searchInput = $("#drawerMemberSearch", slot);
    const clearBtn = $("#clearDrawerMemberSearch", slot);
    renderDrawerMembersGrid(gridHost, item, entry, key);
    $("#refreshDrawerMembers", slot)?.addEventListener("click", () => { void loadDrawerMembers(item.conversation_id, true); });
    const onSearchChange = () => {
      const value = searchInput.value;
      historyDrawerMemberSearch.set(key, value);
      if (clearBtn) clearBtn.hidden = !value;
      renderDrawerMembersGrid(gridHost, item, historyDrawerMembers.get(key), key);
    };
    searchInput?.addEventListener("input", onSearchChange);
    clearBtn?.addEventListener("click", () => {
      searchInput.value = "";
      onSearchChange();
      searchInput.focus();
    });
  }

  function drawerPolicyDraft(key, data) {
    const existing = historyDrawerDrafts.get(key);
    if (existing) return existing;
    const policy = data?.policy || {};
    const quiet = policy.quiet_hours || {};
    return {
      bot_enabled: policy.bot_enabled !== false,
      reply_mode: policy.reply_mode || "mention",
      scheduled_enabled: policy.scheduled_enabled !== false,
      auto_red_packet: policy.auto_red_packet === true,
      auto_transfer: policy.auto_transfer === true,
      quiet_enabled: Boolean(quiet.enabled),
      quiet_start: quiet.start || "22:00",
      quiet_end: quiet.end || "08:00",
      daily_limit: Number.isFinite(Number(policy.daily_limit)) ? Number(policy.daily_limit) : 3,
      allowed_features: [...(policy.allowed_features || [])],
      dirty: false,
    };
  }

  function renderDrawerPolicySlot() {
    const slot = $("#drawerPolicySection");
    const item = state.selectedConversation;
    if (!slot || !item?.conversation_id) return;
    const account = state.historyAccount;
    const key = drawerKey(account, item.conversation_id);
    const entry = historyDrawerPolicies.get(key);
    const isGroup = item.type === "group";
    const sectionTitle = isGroup ? "本群机器人策略" : "私聊机器人策略";
    const headerTools = `<div class="drawer-section-tools"><button type="button" class="drawer-inline-link" id="drawerRefreshPolicy"${entry?.loading ? " disabled" : ""}>重新读取</button>${typeof openScheduledForChat === "function" ? '<button type="button" class="drawer-inline-link" id="drawerOpenSchedules">定时任务</button>' : ""}</div>`;
    if (!entry || entry.loading) {
      slot.innerHTML = `<div class="drawer-section-head"><span>${sectionTitle}</span>${headerTools}</div><div class="drawer-muted-note">正在读取机器人规则…</div>`;
      $("#drawerOpenSchedules", slot)?.addEventListener("click", () => openScheduledForChat({type: item.type, id: item.conversation_id, name: item.display_name}, account));
      return;
    }
    if (entry.error || !entry.data?.policy) {
      slot.innerHTML = `<div class="drawer-section-head"><span>${sectionTitle}</span>${headerTools}</div><div class="drawer-muted-note">${escapeHtml(entry.error || "规则暂不可用")}</div>`;
      $("#drawerRefreshPolicy", slot)?.addEventListener("click", () => { void loadDrawerPolicy(item, true); });
      $("#drawerOpenSchedules", slot)?.addEventListener("click", () => openScheduledForChat({type: item.type, id: item.conversation_id, name: item.display_name}, account));
      return;
    }
    const data = entry.data;
    const draft = drawerPolicyDraft(key, data);
    const packetLabel = isGroup ? "群红包自动抢" : "私聊红包自动领";
    const supportedChat = isGroup || !["公众号", "系统联系人"].includes(item.contact_type);
    const canClaim = isGroup || (supportedChat && data.policy.auto_red_packet_supported === true);
    const canCollect = supportedChat && data.policy.auto_transfer_supported === true;
    const features = Array.isArray(data.features) ? data.features : [];
    const allowedSet = new Set(draft.allowed_features || []);
    const enabledCount = features.filter((f) => allowedSet.has(f.id)).length;
    const saving = historyDrawerPolicySaving.has(key);
    const isWechatTeam = !isGroup && String(item.conversation_id).trim().toLowerCase() === "weixin";
    slot.innerHTML = `
      <div class="drawer-section-head"><span>${sectionTitle}</span>${headerTools}</div>
      <form class="drawer-policy-form" id="drawerPolicyForm" novalidate>
        <div class="drawer-setting-row">
          <span class="drawer-setting-label">启用机器人</span>
          <label class="wechat-switch"><input type="checkbox" name="bot_enabled" aria-label="启用机器人" ${draft.bot_enabled ? "checked" : ""}><span class="wechat-switch-track"></span></label>
        </div>
        ${isGroup ? `<div class="drawer-setting-row">
          <span class="drawer-setting-label">回复方式</span>
          <select class="drawer-select" name="reply_mode" aria-label="回复方式">
            <option value="mention" ${draft.reply_mode === "mention" ? "selected" : ""}>仅被 @ 时回复</option>
            <option value="natural" ${draft.reply_mode === "natural" ? "selected" : ""}>自然参与话题</option>
            <option value="off" ${draft.reply_mode === "off" ? "selected" : ""}>不回复</option>
          </select>
        </div>` : isWechatTeam ? `<div class="drawer-setting-row"><span class="drawer-setting-label">模型回复（微信团队）</span><span class="drawer-setting-val">已关闭</span></div>` : ""}
        <div class="drawer-setting-row">
          <span class="drawer-setting-label">接收定时推送</span>
          <label class="wechat-switch"><input type="checkbox" name="scheduled_enabled" aria-label="接收定时推送" ${draft.scheduled_enabled ? "checked" : ""}><span class="wechat-switch-track"></span></label>
        </div>
        ${canClaim ? `<div class="drawer-setting-row">
          <div><span class="drawer-setting-label">${packetLabel}</span>
            ${data.red_packet_status ? `<div class="drawer-muted-note">${escapeHtml(data.red_packet_status)}</div>` : ""}
          </div>
          <label class="wechat-switch"><input type="checkbox" name="auto_red_packet" aria-label="${packetLabel}" ${draft.auto_red_packet ? "checked" : ""} ${saving ? "disabled" : ""}><span class="wechat-switch-track"></span></label>
        </div>` : ""}
        ${canCollect ? `<div class="drawer-setting-row">
          <div><span class="drawer-setting-label">转账自动收款</span>
            ${data.transfer_status ? `<div class="drawer-muted-note">${escapeHtml(data.transfer_status)}</div>` : ""}
          </div>
          <label class="wechat-switch"><input type="checkbox" name="auto_transfer" autocomplete="off" aria-label="转账自动收款" ${draft.auto_transfer ? "checked" : ""} ${saving ? "disabled" : ""}><span class="wechat-switch-track"></span></label>
        </div>` : ""}
        <div class="drawer-setting-row">
          <span class="drawer-setting-label">安静时段</span>
          <div class="drawer-quiet-inline">
            <button type="button" class="drawer-quiet-trigger" id="drawerQuietToggleBtn" aria-expanded="false" title="点击修改安静时段起止时间">${draft.quiet_enabled ? `${escapeHtml(draft.quiet_start)} - ${escapeHtml(draft.quiet_end)}` : "已关闭"}</button>
            <label class="wechat-switch"><input type="checkbox" name="quiet_enabled" aria-label="安静时段" ${draft.quiet_enabled ? "checked" : ""}><span class="wechat-switch-track"></span></label>
          </div>
        </div>
        <div class="drawer-quiet-editor" id="drawerQuietEditor" hidden>
          <label><span>开始</span><input type="time" name="quiet_start" value="${escapeHtml(draft.quiet_start)}"></label>
          <label><span>结束</span><input type="time" name="quiet_end" value="${escapeHtml(draft.quiet_end)}"></label>
        </div>
        <div class="drawer-setting-row">
          <span class="drawer-setting-label">每日定时上限</span>
          <input type="number" class="drawer-number-input" name="daily_limit" min="0" max="100" aria-label="每日定时上限" value="${escapeHtml(draft.daily_limit)}">
        </div>
        <div class="drawer-features-block">
          <div class="drawer-features-head"><span>允许使用的功能 (<em id="drawerFeatureCount">${enabledCount}</em> / ${features.length})</span><small>点击高亮启用</small></div>
          <div class="drawer-feature-chips" role="group" aria-label="允许使用的功能">
            ${features.length ? features.map((feature) => {
              const selected = allowedSet.has(feature.id);
              return `<button type="button" class="drawer-feature-chip${selected ? " selected" : ""}" data-feature-id="${escapeHtml(feature.id)}" aria-pressed="${selected}">${escapeHtml(feature.name)}</button>`;
            }).join("") : '<span class="drawer-muted-note">当前没有可分配的功能</span>'}
          </div>
        </div>
        <div class="drawer-policy-savebar">
          <span class="drawer-policy-note" id="drawerPolicyNote" role="status">${saving ? "正在保存…" : draft.dirty ? "有未保存修改" : "保存后立即生效"}</span>
          <button type="submit" class="drawer-save-btn${draft.dirty ? " dirty" : ""}" id="drawerSavePolicy" ${saving || !canEditHistory() ? "disabled" : ""}>${saving ? "保存中…" : "保存规则"}</button>
        </div>
      </form>`;
    $("#drawerRefreshPolicy", slot)?.addEventListener("click", () => { void loadDrawerPolicy(item, true); });
    $("#drawerOpenSchedules", slot)?.addEventListener("click", () => openScheduledForChat({type: item.type, id: item.conversation_id, name: item.display_name}, account));
    const form = $("#drawerPolicyForm", slot);
    const updateDraftFromForm = () => {
      const next = {
        ...drawerPolicyDraft(key, data),
        bot_enabled: Boolean(form.elements.bot_enabled?.checked),
        reply_mode: form.elements.reply_mode ? form.elements.reply_mode.value : draft.reply_mode,
        scheduled_enabled: Boolean(form.elements.scheduled_enabled?.checked),
        ...(form.elements.auto_red_packet ? {auto_red_packet: form.elements.auto_red_packet.checked} : {}),
        ...(form.elements.auto_transfer ? {auto_transfer: form.elements.auto_transfer.checked} : {}),
        quiet_enabled: Boolean(form.elements.quiet_enabled?.checked),
        quiet_start: form.elements.quiet_start?.value || "22:00",
        quiet_end: form.elements.quiet_end?.value || "08:00",
        daily_limit: Number(form.elements.daily_limit?.value ?? 3),
        dirty: true,
      };
      historyDrawerDrafts.set(key, next);
      const quietEditor = $("#drawerQuietEditor", form);
      const quietTrigger = $("#drawerQuietToggleBtn", form);
      if (quietEditor && !next.quiet_enabled) {
        quietEditor.hidden = true;
        quietTrigger?.setAttribute("aria-expanded", "false");
      }
      if (quietTrigger) quietTrigger.textContent = next.quiet_enabled ? `${next.quiet_start} - ${next.quiet_end}` : "已关闭";
      const note = $("#drawerPolicyNote", form);
      if (note) note.textContent = "有未保存修改";
      $("#drawerSavePolicy", form)?.classList.add("dirty");
    };
    $("#drawerQuietToggleBtn", form)?.addEventListener("click", () => {
      const quietEditor = $("#drawerQuietEditor", form);
      if (!quietEditor) return;
      if (!form.elements.quiet_enabled?.checked) {
        form.elements.quiet_enabled.checked = true;
        updateDraftFromForm();
      }
      quietEditor.hidden = !quietEditor.hidden;
      $("#drawerQuietToggleBtn", form)?.setAttribute("aria-expanded", String(!quietEditor.hidden));
    });
    const currentForm = () => form.isConnected && canEditHistory(account) && account === state.historyAccount
      && item.conversation_id === state.selectedConversation?.conversation_id
      && historyDrawerPolicies.get(key) === entry && !historyDrawerPolicySaving.has(key);
    const source = `「${item.display_name || item.conversation_id}」（${item.conversation_id}）`;
    const bindPayment = (input, label, message) => {
      input?.addEventListener("click", (event) => {
        if (!input.checked) return;
        event.preventDefault();
        confirmAction({
          title: `开启${label}？`, message, confirmText: "确认开启", intent: "primary",
          onConfirm: () => {
            if (!currentForm() || !isHistoryInspectorOpen()) {
              throw new Error("账号或会话已变化，请重新选择。");
            }
            input.checked = true;
            updateDraftFromForm();
          },
        });
      });
    };
    bindPayment(form.elements.auto_red_packet, packetLabel,
      `保存后，微信账号 ${account} 将自动领取${source}新收到的红包，不补领历史红包。停用机器人后暂停领取。`);
    bindPayment(form.elements.auto_transfer, "转账自动收款",
      `保存后，微信账号 ${account} 将自动收取${source}中新转给本账号的款项，不再逐笔确认。不会收取历史转账，停用机器人后暂停收款。`);
    form.addEventListener("change", updateDraftFromForm);
    form.addEventListener("input", updateDraftFromForm);
    $$(".drawer-feature-chip", form).forEach((chip) => chip.addEventListener("click", () => {
      const currentDraft = drawerPolicyDraft(key, data);
      const featureId = chip.dataset.featureId;
      const nextAllowed = new Set(currentDraft.allowed_features || []);
      if (nextAllowed.has(featureId)) nextAllowed.delete(featureId);
      else nextAllowed.add(featureId);
      const selected = nextAllowed.has(featureId);
      chip.classList.toggle("selected", selected);
      chip.setAttribute("aria-pressed", String(selected));
      historyDrawerDrafts.set(key, {...currentDraft, allowed_features: [...nextAllowed], dirty: true});
      const countEl = $("#drawerFeatureCount", form);
      if (countEl) countEl.textContent = String(features.filter((f) => nextAllowed.has(f.id)).length);
      const note = $("#drawerPolicyNote", form);
      if (note) note.textContent = "有未保存修改";
      $("#drawerSavePolicy", form)?.classList.add("dirty");
    }));
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!currentForm()) return;
      const currentDraft = drawerPolicyDraft(key, data);
      const limit = Number(form.elements.daily_limit?.value ?? currentDraft.daily_limit);
      if (!Number.isFinite(limit) || limit < 0 || limit > 100) {
        toast("每日定时上限请填写 0 到 100 之间的数字。", "error");
        return;
      }
      const values = {
        bot_enabled: Boolean(form.elements.bot_enabled?.checked),
        scheduled_enabled: Boolean(form.elements.scheduled_enabled?.checked),
        ...(form.elements.auto_red_packet ? {auto_red_packet: form.elements.auto_red_packet.checked} : {}),
        ...(form.elements.auto_transfer ? {auto_transfer: form.elements.auto_transfer.checked} : {}),
        allowed_features: [...(currentDraft.allowed_features || [])],
        quiet_hours: {
          enabled: Boolean(form.elements.quiet_enabled?.checked),
          start: form.elements.quiet_start?.value || "22:00",
          end: form.elements.quiet_end?.value || "08:00",
          timezone: "Asia/Shanghai",
        },
        daily_limit: limit,
        ...(isGroup ? {reply_mode: form.elements.reply_mode?.value || "mention"} : {}),
      };
      const revision = data.policy.revision || "";
      historyDrawerPolicySaving.add(key);
      renderDrawerPolicySlot();
      try {
        const method = isGroup ? "save_group_policy" : "save_private_policy";
        const saved = await api(method, account, item.conversation_id, values, revision);
        if (account !== state.historyAccount) return;
        const updatedFeatures = features.map((f) => ({...f, allowed: (saved.allowed_features || []).includes(f.id)}));
        const updatedData = {...data, policy: saved, features: updatedFeatures};
        historyDrawerPolicies.set(key, {loading: false, data: updatedData});
        historyDrawerDrafts.delete(key);
        if (isGroup && state.groupPolicies?.[item.conversation_id]) {
          state.groupPolicies[item.conversation_id] = {...state.groupPolicies[item.conversation_id], policy: saved, features: updatedFeatures};
        } else if (!isGroup && state.privatePolicies?.[item.conversation_id]) {
          state.privatePolicies[item.conversation_id] = {...state.privatePolicies[item.conversation_id], policy: saved, features: updatedFeatures};
        }
        toast(isGroup ? "群聊规则已保存并立即生效。" : "私聊规则已保存并立即生效。");
      } catch (error) {
        reportError(error);
      } finally {
        historyDrawerPolicySaving.delete(key);
        if (state.selectedConversation?.conversation_id === item.conversation_id) {
          renderConversationHeader(item);
          renderDrawerPolicySlot();
        }
      }
    });
  }

  function renderDrawerSenderSlot(item) {
    const slot = $("#drawerSenderSlot");
    if (!slot) return;
    const latestSender = [...state.selectedMessages].reverse().find((message) => message.role !== "assistant");
    const selectedSender = state.selectedSenderKey
      ? [...state.selectedMessages].reverse().find((message) => messageSenderKey(message) === state.selectedSenderKey)
      : null;
    const currentSender = selectedSender || latestSender;
    const senderName = currentSender ? messageSenderName(currentSender) : "尚无发送者";
    const senderId = currentSender ? (messageSenderIdentity(currentSender) || "标识未提供") : "标识未提供";
    const profileContactId = item.type === "private" ? item.conversation_id
      : currentSender?.role !== "assistant" && currentSender?.sender_id
        && !["bot", state.historyAccount].includes(currentSender.sender_id) ? currentSender.sender_id : "";
    const copyLabel = currentSender?.wechat_id && currentSender.wechat_id !== currentSender.sender_id ? "微信号" : "微信标识";
    const senderMarkup = `<section class="current-sender"><span>当前消息发送者</span><div>${avatarMarkup("message-avatar", senderName, currentSender?.avatar)}<div><strong>${escapeHtml(senderName)}</strong><small>${escapeHtml(senderId)}</small></div><div class="sender-profile-actions"><button class="row-action" type="button" id="copySenderId">复制${copyLabel}</button>${profileContactId ? `<button class="row-action" type="button" data-contact-profile="${escapeHtml(profileContactId)}">查询好友资料</button>` : ""}</div></div></section><dl class="inspector-list drawer-compact-stats"><div><dt>本会话消息</dt><dd>${item.message_count} 条</dd></div><div><dt>最近活跃</dt><dd>${escapeHtml(fullTime(currentSender?.sender_last_timestamp || item.last_timestamp))}</dd></div></dl>`;
    if (!renderHistoryPanel(slot, senderMarkup, JSON.stringify([item.type, profileContactId]))) return;
    bindAvatarFallbacks(slot);
    $("#copySenderId", slot)?.addEventListener("click", () => copyText(senderId, copyLabel));
    const profileBtn = $("[data-contact-profile]", slot);
    if (profileBtn && profileContactId) {
      const accountId = state.historyAccount;
      profileBtn.addEventListener("click", () => openContactProfile({accountId, contactId: profileContactId, name: item.type === "private" ? item.display_name : senderName}));
    }
  }

  function renderConversationInspector(item) {
    ensureHistoryUiBound();
    const focusedQr = document.activeElement?.classList.contains("group-qrcode")
      ? document.activeElement.dataset.qrKey : "";
    const inspector = $("#conversationInspector");
    const isGroup = item.type === "group";
    const skeletonContext = JSON.stringify([state.historyAccount, item.conversation_id, item.type]);
    const skeleton = `
      <div class="drawer-header">
        <h2>${isGroup ? "聊天信息与群规则" : "聊天信息与私聊规则"}</h2>
        <button class="drawer-close-btn" id="closeHistoryInspector" type="button" aria-label="关闭聊天信息抽屉" title="关闭"><svg aria-hidden="true"><use href="#i-close"/></svg></button>
      </div>
      <div class="drawer-scroll">
        <div class="inspector-conversation-title${isGroup ? " has-group-qrcode" : ""}">
          ${avatarMarkup("conversation-avatar", item.display_name, item.avatar)}
          <div><h2 title="${escapeHtml(item.display_name)}">${escapeHtml(item.display_name)}</h2><p title="${escapeHtml(item.conversation_id)}">${escapeHtml(item.conversation_id)}</p></div>
          ${isGroup ? '<button class="group-qrcode" type="button" aria-label="群二维码" disabled>加载中</button>' : ""}
        </div>
        ${isGroup ? '<section class="drawer-section drawer-members-section" id="drawerMembersSection"></section>' : ""}
        ${isGroup ? '<section class="drawer-section" id="socialRoom"></section>' : ""}
        <section class="drawer-section drawer-profile-section" id="drawerProfileSection">
          <div class="drawer-section-head"><span>配置方案与人格</span>${typeof openCoreTemplates === "function" ? '<button type="button" class="drawer-inline-link" id="drawerManageTemplates">管理模板</button>' : ""}</div>
          <div id="drawerChatProfile" class="chat-profile"></div>
        </section>
        <section class="drawer-section drawer-policy-section" id="drawerPolicySection"></section>
        <section class="drawer-section drawer-sender-section" id="drawerSenderSlot"></section>
      </div>
      <footer class="drawer-footer">
        <button class="drawer-action-btn" id="drawerExportHistory" type="button">${isGroup ? "导出本群聊天记录" : "导出聊天记录"}</button>
        <button class="drawer-action-btn danger" id="deleteConversation" type="button">删除本机聊天副本</button>
      </footer>`;
    const updated = renderHistoryPanel(inspector, skeleton, skeletonContext);
    if (isGroup) {
      const qrBtn = $(".group-qrcode", inspector);
      const key = JSON.stringify([state.historyAccount, item.conversation_id]);
      const entry = state.historyQrCache?.get(key);
      if (qrBtn && (updated || !entry || entry.expires <= Date.now())) {
        loadGroupQrCode(item, qrBtn, {restoreFocus: focusedQr === key});
      }
    }
    if (isGroup && isHistoryInspectorOpen()) void social?.showRoom();
    renderDrawerSenderSlot(item);
    const deleteBtn = $("#deleteConversation", inspector);
    if (deleteBtn) {
      deleteBtn.hidden = !item.message_count;
      deleteBtn.disabled = !canEditHistory();
    }
    const exportBtn = $("#drawerExportHistory", inspector);
    if (exportBtn) exportBtn.disabled = !canEditHistory() || state.historyExporting;
    if (!updated) return;
    bindAvatarFallbacks(inspector);
    $("#closeHistoryInspector", inspector)?.addEventListener("click", () => setHistoryInspectorOpen(false));
    $("#drawerManageTemplates", inspector)?.addEventListener("click", () => { void openCoreTemplates?.(); });
    $("#drawerExportHistory", inspector)?.addEventListener("click", () => { $("#exportHistory")?.click(); });
    deleteBtn?.addEventListener("click", () => {
      const accountId = state.historyAccount;
      if (!canEditHistory(accountId)) return;
      confirmAction({
        title: "删除这段聊天记录？", message: "仅删除管理软件中的本机副本，不会影响微信原始聊天，也不会损伤机器人的记忆数据。", confirmText: "删除记录",
        onConfirm: async () => {
          if (!canEditHistory(accountId)) { handleHistoryActionDenied(null, accountId, "删除"); return; }
          const result = await api("delete_conversation", item.conversation_id, accountId);
          if (handleHistoryActionDenied(result, accountId, "删除")) return;
          clearHistoryMessageCache();
          state.messageLoad += 1;
          state.historyMessagesLoading = false;
          state.historyOlderLoad += 1;
          state.historyHasMore = false;
          state.historyLoadingOlder = false;
          state.historyMessageQuery = "";
          state.selectedMessages = [];
          state.selectedConversation = null;
          state.selectedSenderKey = "";
          state.selectedSenderMessageKey = "";
          $("#messageList").innerHTML = '<div class="empty-state compact"><p>请选择聊天记录</p></div>';
          $("#conversationInspector").innerHTML = '<span class="eyebrow">聊天信息</span><h2>尚未选择</h2>';
          await loadConversations(); toast("聊天记录副本已删除。 ");
        },
      });
    });
    const account = state.historyAccount;
    const convId = item.conversation_id;
    const profileHost = $("#drawerChatProfile", inspector);
    if (profileHost && historyChatProfiles) {
      void historyChatProfiles.mount(profileHost, convId, item.type, account, {
        isCurrent: () => state.historyAccount === account && state.selectedConversation?.conversation_id === convId,
      });
    }
    renderDrawerPolicySlot();
    void loadDrawerPolicy(item);
    if (isGroup) {
      renderDrawerMembersSlot();
      if (isHistoryInspectorOpen()) void loadDrawerMembers(convId);
    }
  }

  const social = typeof window !== "undefined" && window.createSocialChat?.({
    ...helpers, api, openHistoryContextMenu, insertMentionIntoComposer, openSenderProfileCard,
    selectConversation, closeHistoryContextMenu, closeSenderProfileCard, setHistoryInspectorOpen, loadConversations,
    renderConversations,
  });

  return {
    canEditHistory,
    openSenderProfileCard,
    closeSenderProfileCard,
    clearHistoryMessageCache,
    handleHistoryActionDenied,
    invalidateHistoryState,
    loadConversations,
    loadOlderMessages,
    pollHistory,
    refreshHistoryRecords,
    renderHistoryAccountGate,
    selectConversation,
    setHistoryActionsEnabled,
    suspendHistoryReads,
    updateHistoryMessageScrollPosition,
  };
};
