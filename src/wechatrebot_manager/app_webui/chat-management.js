/* Chat management controller; the shell supplies shared services explicitly. */
window.createChatManagement = function (helpers) {
  "use strict";
  window.document?.addEventListener("click", (event) => {
    const action = event.target?.closest?.("[data-grant-links]");
    const form = action?.closest("form");
    if (!form) return;
    if (action.closest("summary")) event.preventDefault();
    for (const input of form.querySelectorAll('input[name="allowed_features"]')) {
      if (["astrbot_plugin_parser","astrbot_plugin_twitter","jiang_bili"].includes(input.value) && !input.disabled && !input.checked) {
        input.checked = true;
        input.dispatchEvent(new Event("change", {bubbles: true}));
      }
    }
  });
  const {
    $,
    $$,
    CONTACT_PAGE_SIZE,
    GROUP_DIRECTORY_RETRY_DELAYS_MS,
    GROUP_MEMBER_COUNTS_STORAGE_PREFIX,
    GROUP_MEMBER_REQUEST_CONCURRENCY,
    GROUP_MEMBER_RETRY_DELAYS_MS,
    api: requestApi,
    avatarMarkup,
    bindAvatarFallbacks,
    confirmAction,
    copyText,
    contactFactsMarkup,
    escapeHtml,
    fullTime,
    icon,
    openScheduledForChat,
    openContactProfile,
    openCoreTemplates,
    readHomeSetupAlertDismissals,
    reportError,
    state,
    toast,
    updatePolicyToggle,
  } = helpers;

  function canUseChatAccount() {
    return state.status?.runtime?.account_status_available !== false && state.chatManagementAccount !== "";
  }

  // Include confirmation callbacks and profile bindings in the same guard.
  // Keeping an old form visible must never grant access to an unknown account.
  async function api(...args) {
    if (!canUseChatAccount()) throw new Error("微信连接状态尚未确认，请连接恢复后重试；未保存修改已保留。");
    return requestApi(...args);
  }

  const chatProfiles = window.createChatProfiles({api, escapeHtml, confirmAction, openCoreTemplates, state,
    readService: () => api("request_robot_core", "GET", "service")});

  let groupDrafts = {};
  let privateDrafts = {};
  let privatePolicySaves = new Set();
  let chatContextGeneration = 0;
  const loginSession = () => JSON.stringify([state.status?.runtime?.account_session || "", state.historySession || ""]);
  let policySession = loginSession();
  let groupMemberRequestsActive = 0;
  const groupMemberRequestQueue = [];
  const groupMemberLoadsInFlight = new Set();
  let groupPolicyPollBusy = false;
  let groupPolicyPollTimer = 0;
  const groupPolicySaves = new Set();
  state.dismissedHomeSetupAlerts = readHomeSetupAlertDismissals();

  function shouldPollGroupPolicy() {
    const groupId = state.selectedGroup;
    return Boolean(
      state.activePage === "groups"
      && state.chatManagementTab === "groups"
      && !window.document?.hidden
      && canUseChatAccount()
      && groupId
      && state.groupAccount
      && state.groupPolicies[groupId]?.policy
      && !groupPolicySaves.has(groupId)
      && $("#modalBackdrop")?.hidden !== false
    );
  }

  function stopGroupPolicyPolling() {
    if (!groupPolicyPollTimer) return;
    window.clearTimeout(groupPolicyPollTimer);
    groupPolicyPollTimer = 0;
  }

  function syncGroupPolicyPolling() {
    if (groupPolicyPollBusy || !shouldPollGroupPolicy()) {
      stopGroupPolicyPolling();
      return;
    }
    if (!groupPolicyPollTimer) {
      groupPolicyPollTimer = window.setTimeout(pollSelectedGroupPolicy, 4000);
    }
  }

  function groupPolicyNote(groupId) {
    if (groupDrafts[groupId]?.policyConflict) return "本群功能或规则已在机器人对话中修改；未保存的修改已保留，请重新读取规则后核对再保存。";
    return groupDrafts[groupId] ? "有未保存修改，切换群聊会保留。" : "在线保存会立即应用到当前群。";
  }

  function syncReplyModeSegmented(form, modeValue) {
    if (!form) return;
    const value = modeValue || form.elements?.reply_mode?.value || "mention";
    for (const btn of $$("[data-reply-mode]", form)) {
      const active = btn.dataset.replyMode === value;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-checked", String(active));
    }
  }

  function refreshFeatureMatrixUi(form) {
    if (!form) return;
    const chips = $$(".policy-feature-chip", form);
    const total = chips.length;
    let checked = 0;
    const activeFilter = form.dataset.featureFilter || "all";
    const searchInput = $("[data-feature-search]", form);
    const keyword = (searchInput?.value || "").trim().toLocaleLowerCase("zh-CN");
    const clearBtn = $("[data-feature-search-clear]", form);
    if (clearBtn) clearBtn.hidden = !keyword;
    let visibleCount = 0;
    for (const chip of chips) {
      const input = chip.querySelector?.('input[name="allowed_features"]');
      const isChecked = Boolean(input?.checked);
      if (isChecked) checked += 1;
      chip.classList.toggle("is-checked", isChecked);
      const nameText = (chip.dataset.featureName || chip.textContent || "").toLocaleLowerCase("zh-CN");
      const matchesFilter = activeFilter === "all"
        || (activeFilter === "enabled" && isChecked)
        || (activeFilter === "disabled" && !isChecked);
      const matchesKeyword = !keyword || nameText.includes(keyword);
      const show = matchesFilter && matchesKeyword;
      chip.hidden = !show;
      if (show) visibleCount += 1;
    }
    const counter = $("[data-feature-counter]", form);
    if (counter) counter.textContent = `${checked} / ${total} 已开启`;
    const allBtn = $('[data-feature-filter="all"]', form);
    const enabledBtn = $('[data-feature-filter="enabled"]', form);
    const disabledBtn = $('[data-feature-filter="disabled"]', form);
    if (allBtn) { allBtn.textContent = `全部 (${total})`; allBtn.classList.toggle("active", activeFilter === "all"); allBtn.setAttribute("aria-pressed", String(activeFilter === "all")); }
    if (enabledBtn) { enabledBtn.textContent = `已开启 (${checked})`; enabledBtn.classList.toggle("active", activeFilter === "enabled"); enabledBtn.setAttribute("aria-pressed", String(activeFilter === "enabled")); }
    if (disabledBtn) { disabledBtn.textContent = `未开启 (${total - checked})`; disabledBtn.classList.toggle("active", activeFilter === "disabled"); disabledBtn.setAttribute("aria-pressed", String(activeFilter === "disabled")); }
    const emptyEl = $("[data-feature-empty]", form);
    if (emptyEl) emptyEl.hidden = total === 0 || visibleCount > 0;
    const scrollWrap = $(".policy-feature-scroll-wrap", form);
    const grid = $(".policy-feature-grid", form);
    if (scrollWrap && grid) {
      const overflowing = !scrollWrap.classList.contains("is-expanded") && grid.scrollHeight > grid.clientHeight + 4;
      scrollWrap.classList.toggle("has-overflow", overflowing);
    }
  }

  function updateInspectorStatusPill(panel, enabled) {
    const pill = $(".inspector-status-pill", panel);
    if (!pill) return;
    pill.classList.toggle("is-on", Boolean(enabled));
    pill.classList.toggle("is-off", !enabled);
    pill.innerHTML = `<i aria-hidden="true"></i>${enabled ? "机器人运行中" : "机器人已停用"}`;
  }

  function updateInspectorDirtyUi(panel, noteSelector, discardSelector, isDirty, noteText) {
    const note = $(noteSelector, panel);
    if (note) {
      note.textContent = noteText;
      note.classList.toggle("is-dirty", Boolean(isDirty));
    }
    const discard = $(discardSelector, panel);
    if (discard) discard.hidden = !isDirty;
  }

  function bindFeatureMatrixEvents(form) {
    if (!form) return;
    form.dataset.featureFilter = form.dataset.featureFilter || "all";
    $$("[data-feature-filter]", form).forEach((btn) => btn.addEventListener("click", (event) => {
      event.preventDefault();
      form.dataset.featureFilter = btn.dataset.featureFilter || "all";
      refreshFeatureMatrixUi(form);
    }));
    const searchInput = $("[data-feature-search]", form);
    if (searchInput) {
      searchInput.addEventListener("input", () => refreshFeatureMatrixUi(form));
    }
    const clearBtn = $("[data-feature-search-clear]", form);
    if (clearBtn) {
      clearBtn.addEventListener("click", () => {
        if (searchInput) { searchInput.value = ""; searchInput.focus(); }
        refreshFeatureMatrixUi(form);
      });
    }
    $$("[data-feature-bulk]", form).forEach((btn) => btn.addEventListener("click", (event) => {
      event.preventDefault();
      const targetChecked = btn.dataset.featureBulk === "all";
      for (const input of $$('input[name="allowed_features"]', form)) {
        if (!input.disabled && input.checked !== targetChecked) {
          input.checked = targetChecked;
          input.dispatchEvent(new Event("change", {bubbles: true}));
        }
      }
      refreshFeatureMatrixUi(form);
    }));
    const expandBtn = $("[data-feature-expand]", form);
    if (expandBtn) {
      expandBtn.addEventListener("click", (event) => {
        event.preventDefault();
        const wrap = $(".policy-feature-scroll-wrap", form);
        if (!wrap) return;
        const expanded = wrap.classList.toggle("is-expanded");
        expandBtn.setAttribute("aria-expanded", String(expanded));
        expandBtn.textContent = expanded ? "收起列表 ⤡" : "展开全览 ⤢";
        refreshFeatureMatrixUi(form);
      });
    }
    const grid = $(".policy-feature-grid", form);
    if (grid) {
      grid.addEventListener("scroll", () => {
        const wrap = $(".policy-feature-scroll-wrap", form);
        if (!wrap || wrap.classList.contains("is-expanded")) return;
        const atBottom = grid.scrollTop + grid.clientHeight >= grid.scrollHeight - 6;
        wrap.classList.toggle("has-overflow", !atBottom && grid.scrollHeight > grid.clientHeight + 4);
      });
    }
    refreshFeatureMatrixUi(form);
  }

  const packetNote = (data) => data.red_packet_status || "仅领取新收到的红包，停用机器人后暂停";
  const transferNote = (data) => data.transfer_status || "仅收取新转给本账号的款项，停用机器人后暂停";

  function paymentMarkup(data, scope) {
    const group = scope === "group";
    const row = (key, id, label, noteAttr, note) => {
      const enabled = data.policy?.[key] === true;
      return `<div class="policy-subcard toggle-line">
        <div class="policy-row-copy"><strong>${label}</strong><small ${noteAttr}>${escapeHtml(note)}</small></div>
        <span class="toggle"><input id="${id}" name="${key}" autocomplete="off" type="checkbox" ${enabled ? "checked" : ""}><label class="toggle-track" for="${id}" aria-label="${label}"></label><span>${enabled ? "已启用" : "已关闭"}</span></span>
      </div>`;
    };
    const packet = group || data.policy?.auto_red_packet_supported === true
      ? row("auto_red_packet", `${scope}AutoRedPacket`, group ? "群红包自动抢" : "私聊红包自动领", "data-red-packet-note", packetNote(data)) : "";
    const transfer = data.policy?.auto_transfer_supported === true
      ? row("auto_transfer", `${scope}AutoTransfer`, "转账自动收款", "data-transfer-note", transferNote(data)) : "";
    return packet + transfer;
  }

  function bindPolicyForm(form, account, id, name, isGroup) {
    const generation = chatContextGeneration;
    const session = policySession;
    const sameLogin = () => generation === chatContextGeneration && session === policySession
      && session === loginSession() && state.chatManagementAccount === account
      && (isGroup ? state.groupAccount : state.contactAccount) === account;
    const current = () => form.isConnected && canUseChatAccount() && sameLogin()
      && (isGroup ? state.selectedGroup : state.selectedContact) === id
      && (!state.chatManagementTab || state.chatManagementTab === (isGroup ? "groups" : "private"));
    const save = isGroup ? saveGroupPolicy : savePrivatePolicy;
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (current()) void save(form, account, id, current, sameLogin);
    });
    const source = `「${name || id}」（${id}）`;
    const bind = (input, title, message) => {
      input?.addEventListener("click", (event) => {
        if (!input.checked) return;
        event.preventDefault();
        const revision = form.dataset.revision;
        confirmAction({
          title, message, confirmText: "确认开启", intent: "primary",
          onConfirm: () => {
            if (!input.isConnected || !current() || form.dataset.revision !== revision) {
              throw new Error("账号、会话或规则已变化，请重新选择。");
            }
            input.checked = true;
            input.dispatchEvent(new Event("change", {bubbles: true}));
          },
        });
      });
    };
    bind(form.elements.auto_red_packet, isGroup ? "开启群红包自动抢？" : "开启私聊红包自动领？",
      `保存后，微信账号 ${account} 将自动领取${source}新收到的红包，不补领历史红包。停用机器人后暂停领取。`);
    bind(form.elements.auto_transfer, "开启转账自动收款？",
      `保存后，微信账号 ${account} 将自动收取${source}中新转给本账号的款项，不再逐笔确认。不会收取历史转账，停用机器人后暂停收款。`);
  }

  function syncGroupPolicyForm(form, data, preserveOtherFields) {
    const policy = data.policy;
    const allowed = new Set(policy.allowed_features || []);
    for (const input of $$('input[name="allowed_features"]', form)) {
      input.checked = allowed.has(input.value);
    }
    form.dataset.revision = policy.revision;
    refreshFeatureMatrixUi(form);
    if (preserveOtherFields) return;
    for (const key of ["auto_red_packet", "auto_transfer"]) {
      if (!form.elements[key]) continue;
      form.elements[key].checked = policy[key] === true;
      updatePolicyToggle({currentTarget: form.elements[key]});
    }
    for (const name of ["bot_enabled", "scheduled_enabled", "quiet_enabled"]) {
      const input = form.elements[name];
      input.checked = name === "quiet_enabled" ? Boolean(policy.quiet_hours?.enabled) : policy[name] !== false;
      updatePolicyToggle({currentTarget: input});
    }
    for (const [name, value] of Object.entries({reply_mode: policy.reply_mode, daily_limit: policy.daily_limit,
      quiet_start: policy.quiet_hours?.start, quiet_end: policy.quiet_hours?.end})) {
      if (value !== undefined) form.elements[name].value = value;
    }
    syncReplyModeSegmented(form, policy.reply_mode);
    updateInspectorStatusPill($("#groupInspector"), Boolean(policy.bot_enabled));
  }

  async function pollSelectedGroupPolicy() {
    groupPolicyPollTimer = 0;
    if (groupPolicyPollBusy) return;
    groupPolicyPollBusy = true;
    try {
      const groupId = state.selectedGroup, account = state.groupAccount;
      const policies = state.groupPolicies;
      if (!shouldPollGroupPolicy() || !$("#groupPolicyForm")) return;
      const generation = chatContextGeneration;
      const result = await api("get_group_policy", account, groupId, true);
      if (generation !== chatContextGeneration || state.groupAccount !== account || state.groupPolicies !== policies
          || state.selectedGroup !== groupId || state.chatManagementTab !== "groups" || groupPolicySaves.has(groupId)
          || $("#modalBackdrop")?.hidden === false || !result?.policy?.revision
          || result.policy.account_id !== account || result.policy.group_id !== groupId
          || !Array.isArray(result.policy.allowed_features) || !Array.isArray(result.features)) return;
      const previous = policies[groupId];
      const draft = groupDrafts[groupId];
      for (const [key, selector, format] of [
        ["red_packet_status", "[data-red-packet-note]", packetNote],
        ["transfer_status", "[data-transfer-note]", transferNote],
      ]) {
        if (typeof result[key] !== "string") continue;
        previous[key] = result[key];
        if (draft) draft[key] = result[key];
        const note = $(`#groupPolicyForm ${selector}`);
        if (note) note.textContent = format(result);
      }
      if (previous?.policy?.revision === result.policy.revision) return;
      const otherFieldsChanged = ["bot_enabled", "reply_mode", "scheduled_enabled", "auto_red_packet", "auto_transfer", "quiet_hours", "daily_limit"]
        .some((key) => JSON.stringify(previous.policy[key]) !== JSON.stringify(result.policy[key]));
      policies[groupId] = {...previous, ...result};
      if (draft && (draft.policyConflict || draft.featureDirty || otherFieldsChanged)) {
        draft.policyConflict = true;
      } else {
        if (draft) groupDrafts[groupId] = {...draft, features: result.features, policy: {...draft.policy,
          allowed_features: [...result.policy.allowed_features], revision: result.policy.revision}};
        const form = $("#groupPolicyForm");
        if (form) syncGroupPolicyForm(form, result, Boolean(draft));
      }
      const note = $("#groupPolicyNote");
      if (note) note.textContent = groupDrafts[groupId]?.policyConflict ? groupPolicyNote(groupId)
        : draft ? "本群功能已同步；其他未保存修改已保留。" : "本群功能已从机器人对话同步。";
      const button = $('button[form="groupPolicyForm"]');
      if (button) button.disabled = Boolean(groupDrafts[groupId]?.policyConflict);
    } catch (_error) {
      // A background read never discards edits or interrupts the current form.
      return false;
    } finally {
      groupPolicyPollBusy = false;
      syncGroupPolicyPolling();
    }
  }
  function hasGroupMemberCount(value) {
    return Number.isSafeInteger(value) && value > 0;
  }

  function readGroupMemberCounts(accountId) {
    if (!accountId) return {};
    try {
      const saved = JSON.parse(window.localStorage.getItem(
        `${GROUP_MEMBER_COUNTS_STORAGE_PREFIX}${encodeURIComponent(accountId)}`,
      ) || "{}");
      if (!saved || typeof saved !== "object" || Array.isArray(saved)) return {};
      return Object.fromEntries(Object.entries(saved).filter(([groupId, count]) =>
        groupId.endsWith("@chatroom") && hasGroupMemberCount(count)));
    } catch (_error) {
      return {};
    }
  }

  function persistGroupMemberCounts() {
    if (!state.groupAccount) return;
    try {
      window.localStorage.setItem(
        `${GROUP_MEMBER_COUNTS_STORAGE_PREFIX}${encodeURIComponent(state.groupAccount)}`,
        JSON.stringify(state.groupMemberCounts),
      );
    } catch (_error) { /* The live page cache still works when storage is unavailable. */ }
  }

  function rememberGroupMemberCount(groupId, count) {
    if (!groupId || !hasGroupMemberCount(count)) return false;
    state.groupMemberCounts[groupId] = count;
    const group = state.groups.find((item) => item.group_id === groupId);
    if (group) group.member_count = count;
    persistGroupMemberCounts();
    return true;
  }

  async function selectChatManagementTab(tab, focus = false) {
    if (!new Set(["groups", "private"]).has(tab)) return;
    const changed = state.chatManagementTab !== tab;
    state.chatManagementTab = tab;
    const pageRoot = $("#page-groups");
    if (pageRoot?.dataset) pageRoot.dataset.activeTab = tab;
    $$('[data-chat-management-tab]').forEach((button) => {
      const active = button.dataset.chatManagementTab === tab;
      button.classList.toggle("active", active);
      button.setAttribute("aria-selected", String(active));
      button.tabIndex = active ? 0 : -1;
      if (active && focus) button.focus();
    });
    $("#groupManagementPanel").hidden = tab !== "groups";
    $("#privateManagementPanel").hidden = tab !== "private";
    $("#groupSearchBox").hidden = tab !== "groups";
    $("#contactSearchBox").hidden = tab !== "private";
    $("#refreshGroups").hidden = tab !== "groups";
    $("#refreshContacts").hidden = tab !== "private";
    if (tab === "groups" && !state.groupsLoaded) await loadGroups(true);
    if (tab === "private" && !state.contactsLoaded) await loadContacts(false);
    if (changed && state.chatManagementTab === tab) {
      window.managerMotion?.enter($(tab === "groups" ? "#groupManagementPanel" : "#privateManagementPanel"));
    }
    syncGroupPolicyPolling();
  }

  function groupDirectoryStatus(data, failed = false) {
    const panel = $("#groupDirectoryStatus");
    const stale = Boolean(data?.stale || failed);
    panel.className = `directory-status ${stale ? "warning" : "success"}`;
    const title = stale
      ? (state.groups.length ? "本次未更新，正在显示上次结果" : "群聊暂时无法读取")
      : "群聊列表已更新";
    const message = data?.message || (failed ? "请确认机器人已连接微信，再重新刷新。" : "查看和刷新不会向任何群发送消息。");
    panel.innerHTML = `<div><strong>${escapeHtml(title)}</strong><span>${escapeHtml(message)}</span></div>`;
  }

  function clearGroupRefreshRetry() {
    window.clearTimeout(state.groupRefreshRetryTimer);
    state.groupRefreshRetryTimer = 0;
  }

  function scheduleGroupRefreshRetry(retryAttempt) {
    if (retryAttempt >= GROUP_DIRECTORY_RETRY_DELAYS_MS.length
        || state.activePage !== "groups" || state.chatManagementTab !== "groups") return;
    clearGroupRefreshRetry();
    state.groupRefreshRetryTimer = window.setTimeout(() => {
      state.groupRefreshRetryTimer = 0;
      if (state.activePage !== "groups" || state.chatManagementTab !== "groups"
          || window.document?.hidden || !canUseChatAccount()) return;
      void loadGroups(true, {background: true, retryAttempt: retryAttempt + 1});
    }, GROUP_DIRECTORY_RETRY_DELAYS_MS[retryAttempt]);
  }

  function clearPendingGroupMemberLoading() {
    let cleared = false;
    Object.entries(state.groupMembers).forEach(([groupId, memberData]) => {
      if (memberData?.loading) {
        delete state.groupMembers[groupId];
        cleared = true;
      }
    });
    if (cleared) {
      renderGroups({preserveInspector: true});
      if (state.groupInspectorView === "members") renderGroupInspector();
    }
  }

  function invalidateChatManagementContext() {
    chatContextGeneration += 1;
    clearGroupRefreshRetry();
    stopGroupPolicyPolling();
    state.groupMemberLoad += 1;
    state.contactLoad += 1;
    state.groupsLoaded = state.contactsLoaded = false;
    state.groupsBusy = state.contactsBusy = false;
    state.groups = [];
    state.contacts = [];
    state.groupAccount = state.contactAccount = "";
    state.groupUpdatedAt = state.contactUpdatedAt = "";
    state.groupStale = state.contactStale = state.contactTruncated = false;
    state.selectedGroup = state.selectedContact = null;
    state.groupMembers = {};
    state.groupPolicies = {};
    state.groupMemberCounts = {};
    state.contactDetails = {};
    state.privatePolicies = {};
    state.contactPage = 1;
    groupDrafts = {};
    privateDrafts = {};
    privatePolicySaves = new Set();
    groupPolicySaves.clear();
    chatProfiles.invalidate();
    for (const [selector, label] of [["#refreshGroups", "刷新群列表"], ["#refreshContacts", "刷新联系人"]]) {
      const button = $(selector);
      button.disabled = false;
      button.removeAttribute("aria-busy");
      button.innerHTML = `${icon("i-refresh")}<span>${label}</span>`;
    }
    renderGroups();
    renderContacts();
  }

  function updateChatManagementAccount(account, unavailable) {
    const changed = !unavailable && state.chatManagementAccount !== account;
    const session = loginSession();
    const newLogin = policySession !== session;
    policySession = session;
    if (changed) {
      state.chatManagementAccount = account;
      invalidateChatManagementContext();
    } else if (newLogin) {
      // Revoke only unsaved opt-ins on same-account relogin. Existing rules,
      // opt-outs and unrelated edits must not be lost or silently re-enabled.
      for (const [drafts, saved] of [[groupDrafts, state.groupPolicies], [privateDrafts, state.privatePolicies]]) {
        for (const [id, draft] of Object.entries(drafts)) {
          for (const field of ["auto_red_packet", "auto_transfer"]) {
            if (draft.policy[field] === true && saved?.[id]?.policy?.[field] !== true) draft.policy[field] = false;
          }
        }
      }
      if ($("#groupPolicyForm")) renderGroupInspector();
      if ($("#privatePolicyForm")) renderContactInspector();
    }
    const blocked = unavailable || !account;
    if (blocked) {
      clearGroupRefreshRetry();
      stopGroupPolicyPolling();
    } else {
      syncGroupPolicyPolling();
    }
    for (const selector of ["#groupManagementPanel", "#privateManagementPanel", "#groupSearchBox", "#contactSearchBox"]) {
      const panel = $(selector);
      panel.inert = blocked;
      panel.setAttribute("aria-disabled", String(blocked));
    }
    $("#groupSearch").disabled = blocked;
    $("#contactSearch").disabled = blocked;
    $("#refreshGroups").disabled = blocked || state.groupsBusy;
    $("#refreshContacts").disabled = blocked || state.contactsBusy;
    return changed;
  }

  async function loadGroups(refresh = false, options = {}) {
    if (state.groupsBusy || !canUseChatAccount()) return;
    const background = options.background === true;
    const retryAttempt = Number.isInteger(options.retryAttempt) ? options.retryAttempt : 0;
    const generation = chatContextGeneration;
    if (refresh && retryAttempt === 0) clearGroupRefreshRetry();
    state.groupsBusy = true;
    const button = $("#refreshGroups");
    if (!background) {
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
      button.innerHTML = `${icon("i-refresh")}<span>${refresh ? "正在刷新…" : "正在读取…"}</span>`;
    }
    if (!state.groupsLoaded) $("#groupRows").innerHTML = '<tr><td colspan="4" class="table-empty">正在读取当前微信的群聊…</td></tr>';
    try {
      const data = await api("get_groups", refresh);
      if (generation !== chatContextGeneration || state.status?.runtime?.account_status_available === false) return;
      const previousAccount = state.groupAccount;
      const previousGroups = JSON.stringify(state.groups);
      const previousStale = state.groupStale;
      const nextGroups = Array.isArray(data.items) ? data.items : [];
      state.groupAccount = data.account_id || "";
      if (previousAccount !== state.groupAccount) {
        state.selectedGroup = null;
        state.groupMembers = {};
        state.groupPolicies = {};
        groupDrafts = {};
        state.groupMemberCounts = readGroupMemberCounts(state.groupAccount);
      }
      let countsChanged = false;
      state.groups = nextGroups.map((item) => {
        const serverCount = item.member_count;
        const memberDataCount = state.groupMembers[item.group_id]?.total;
        const cachedCount = state.groupMemberCounts[item.group_id]
          ?? (hasGroupMemberCount(memberDataCount) ? memberDataCount : null);
        if (hasGroupMemberCount(serverCount)) {
          if (state.groupMemberCounts[item.group_id] !== serverCount) countsChanged = true;
          state.groupMemberCounts[item.group_id] = serverCount;
          return {...item, member_count: serverCount};
        }
        return {...item, member_count: hasGroupMemberCount(cachedCount) ? cachedCount : null};
      });
      const currentGroupIds = new Set(state.groups.map((item) => item.group_id));
      Object.keys(state.groupMemberCounts).forEach((groupId) => {
        if (!currentGroupIds.has(groupId)) {
          delete state.groupMemberCounts[groupId];
          countsChanged = true;
        }
      });
      if (countsChanged) persistGroupMemberCounts();
      state.groupUpdatedAt = data.updated_at || "";
      state.groupStale = Boolean(data.stale);
      if (state.groupStale) scheduleGroupRefreshRetry(retryAttempt);
      else clearGroupRefreshRetry();
      state.groupsLoaded = true;
      state.groupMembers = Object.fromEntries(
        Object.entries(state.groupMembers).filter(([groupId]) => currentGroupIds.has(groupId)),
      );
      if (state.selectedGroup && !state.groups.some((item) => item.group_id === state.selectedGroup)) {
        state.selectedGroup = null;
      }
      const previousMemberLoad = state.groupMemberLoad;
      const memberLoad = background && previousGroups === JSON.stringify(state.groups)
        && previousAccount === state.groupAccount
        ? state.groupMemberLoad : ++state.groupMemberLoad;
      if (memberLoad !== previousMemberLoad) clearPendingGroupMemberLoading();
      const retryMemberCounts = refresh && retryAttempt === 0;
      const groupsNeedingCounts = state.groups.filter((item) =>
        !Number.isInteger(item.member_count)
        && !state.groupMembers[item.group_id]?.loading
        && (!state.groupMembers[item.group_id]?.error || retryMemberCounts));
      groupsNeedingCounts.forEach((item) => {
        const previous = state.groupMembers[item.group_id] || {};
        state.groupMembers[item.group_id] = {
          ...previous,
          loading: true,
          error: "",
          items: Array.isArray(previous.items) ? previous.items : [],
        };
      });
      groupDirectoryStatus(data);
      if (!background || previousGroups !== JSON.stringify(state.groups)
          || previousAccount !== state.groupAccount || previousStale !== state.groupStale
          || groupsNeedingCounts.length) {
        renderGroups({preserveInspector: background});
      } else {
        $("#groupUpdated").textContent = state.groupUpdatedAt
          ? `${state.groupStale ? "上次成功" : "更新于"} ${fullTime(state.groupUpdatedAt)}` : "尚无可用结果";
      }
      if (groupsNeedingCounts.length) {
        void hydrateGroupMemberCounts(groupsNeedingCounts.map((item) => item.group_id), memberLoad, {preMarked: true});
      }
    } catch (error) {
      if (generation !== chatContextGeneration) return;
      state.groupStale = true;
      scheduleGroupRefreshRetry(retryAttempt);
      groupDirectoryStatus({message: error?.message}, true);
      renderGroups({preserveInspector: background});
      if (!background) reportError(error);
    } finally {
      if (generation === chatContextGeneration) {
        state.groupsBusy = false;
        button.disabled = !canUseChatAccount();
      }
      if (!background && generation === chatContextGeneration) {
        button.removeAttribute("aria-busy");
        button.innerHTML = `${icon("i-refresh")}<span>刷新群列表</span>`;
      }
    }
  }

  function groupMemberCountText(group) {
    const memberData = state.groupMembers[group.group_id];
    const count = hasGroupMemberCount(group.member_count) ? group.member_count : memberData?.total;
    return hasGroupMemberCount(count) ? `${count} 人`
      : memberData?.error ? "读取失败" : memberData?.loading ? "读取中" : "待刷新";
  }

  function renderGroups(options = {}) {
    const scroll = $(".group-table-scroll");
    const previousScroll = scroll?.scrollTop || 0;
    const keyword = $("#groupSearch").value.trim().toLocaleLowerCase("zh-CN");
    const items = state.groups.filter((item) => {
      const haystack = `${item.name || ""}\n${item.group_id || ""}`.toLocaleLowerCase("zh-CN");
      return !keyword || haystack.includes(keyword);
    });
    const countUnavailable = state.groupStale && !state.groupUpdatedAt && !state.groups.length;
    $("#groupCount").textContent = countUnavailable
      ? "群聊数量暂不可用"
      : keyword ? `${items.length} / ${state.groups.length} 个群聊` : `${state.groups.length} 个群聊`;
    const groupTabCount = $("#groupTabCount");
    if (groupTabCount) groupTabCount.textContent = state.groups.length ? String(state.groups.length) : "";
    $("#groupUpdated").textContent = state.groupUpdatedAt ? `${state.groupStale ? "上次成功" : "更新于"} ${fullTime(state.groupUpdatedAt)}` : "尚无可用结果";
    const empty = state.groups.length
      ? "没有符合条件的群聊"
      : (state.groupStale ? "尚未读取到群聊，请连接微信后重试" : "当前账号没有可显示的群聊");
    $("#groupRows").innerHTML = items.length ? items.map((item) => {
      const selected = item.group_id === state.selectedGroup;
      const memberData = state.groupMembers[item.group_id];
      const memberCount = `<span class="member-count-state ${memberData?.error ? "error" : memberData?.loading ? "loading" : ""}">${escapeHtml(groupMemberCountText(item))}</span>`;
      const avatarTone = Math.abs([...String(item.group_id || "")].reduce((sum, char) => sum + char.charCodeAt(0), 0)) % 3;
      return `<tr class="group-row ${selected ? "selected" : ""}" data-group-id="${escapeHtml(item.group_id)}" tabindex="0" aria-selected="${selected}">
        <td><span class="group-name-cell">${avatarMarkup(`group-avatar tone-${avatarTone}`, item.name || "群", item.avatar)}<span><strong class="group-name">${escapeHtml(item.name || "未命名群聊")}</strong><small class="group-list-count">${memberCount}</small></span></span></td>
        <td><code class="group-id">${escapeHtml(item.group_id)}</code></td>
        <td>${memberCount}</td>
        <td><div class="row-actions"><button class="row-action copy-group" type="button" data-group-id="${escapeHtml(item.group_id)}">复制</button><button class="row-action inspect-group ${selected ? "active" : ""}" type="button" data-group-id="${escapeHtml(item.group_id)}">${selected ? "正在查看" : "查看"}</button></div></td>
      </tr>`;
    }).join("") : `<tr><td colspan="4" class="table-empty">${escapeHtml(empty)}</td></tr>`;
    $$(".group-row").forEach((row) => {
      const select = () => selectGroup(row.dataset.groupId);
      row.addEventListener("click", (event) => { if (!event.target.closest("button")) select(); });
      row.addEventListener("keydown", (event) => { if (["Enter", " "].includes(event.key)) { event.preventDefault(); select(); } });
    });
    $$(".inspect-group").forEach((button) => button.addEventListener("click", () => selectGroup(button.dataset.groupId)));
    $$(".copy-group").forEach((button) => button.addEventListener("click", () => copyText(button.dataset.groupId)));
    bindAvatarFallbacks($("#groupRows"));
    if (!options.preserveInspector || !state.selectedGroup) renderGroupInspector();
    else {
      const selected = state.groups.find((item) => item.group_id === state.selectedGroup);
      const count = $("#groupInspector .inspector-member-count");
      if (selected && count) count.textContent = groupMemberCountText(selected);
    }
    if (scroll) scroll.scrollTop = previousScroll;
  }

  function selectGroup(groupId) {
    if (state.selectedGroup === groupId) return;
    state.selectedGroup = groupId;
    state.groupInspectorView = "policy";
    renderGroups();
    loadGroupPolicy(groupId);
  }

  async function loadGroupPolicy(groupId, force = false) {
    if (!canUseChatAccount() || !state.groupAccount || !groupId) return;
    const account = state.groupAccount;
    const policies = state.groupPolicies;
    if (policies[groupId]?.loading || (!force && policies[groupId] && !policies[groupId].error)) return;
    policies[groupId] = {loading: true};
    if (state.selectedGroup === groupId) renderGroupInspector();
    try {
      const result = await api("get_group_policy", account, groupId);
      if (state.groupAccount !== account || state.groupPolicies !== policies) return;
      policies[groupId] = result;
    } catch (error) {
      if (state.groupAccount !== account || state.groupPolicies !== policies) return;
      policies[groupId] = {error: error?.message || "群聊规则暂时无法读取。"};
      reportError(error);
    }
    if (state.selectedGroup === groupId) renderGroupInspector();
    return !policies[groupId]?.error;
  }

  function refreshGroupPolicy(groupId) {
    const account = state.groupAccount;
    const policies = state.groupPolicies;
    const refresh = () => {
      if (!canUseChatAccount() || state.groupAccount !== account || state.groupPolicies !== policies) throw new Error("微信账号尚未确认或已变化，请恢复连接后重新选择群聊。");
      delete groupDrafts[groupId]; chatProfiles.invalidate();
      return loadGroupPolicy(groupId, true);
    };
    if (groupDrafts[groupId]) {
      confirmAction({title: "重新读取群规则？", message: "本群未保存的修改将被丢弃。", confirmText: "丢弃并重新读取", onConfirm: refresh});
    } else void refresh();
  }

  function renderGroupInspector() {
    const panel = $("#groupInspector");
    const group = state.groups.find((item) => item.group_id === state.selectedGroup);
    panel.classList.toggle("empty", !group);
    if (!group) {
      const srLabel = state.groups.length ? "选择一个群聊" : "暂时没有群聊 · 选择一个群聊";
      panel.innerHTML = `<div class="group-inspector-empty wechat-empty-canvas"><svg aria-hidden="true"><use href="#i-wechat-empty"/></svg><span class="visually-hidden">${srLabel}</span></div>`;
      return;
    }
    const memberData = state.groupMembers[group.group_id];
    const policyData = groupDrafts[group.group_id] || state.groupPolicies[group.group_id];
    const isDirty = Boolean(groupDrafts[group.group_id]);
    const botOn = Boolean(policyData?.policy?.bot_enabled);
    const hasPolicy = Boolean(policyData && !policyData.loading && !policyData.error);
    const memberCount = groupMemberCountText(group);
    const memberMarkup = !memberData ? '<div class="member-empty">点击“重新读取”后显示当前微信缓存中的成员。</div>'
      : memberData.loading ? '<div class="member-empty">正在读取成员…</div>'
      : memberData.error ? `<div class="member-empty error">${escapeHtml(memberData.error)}</div>`
      : memberData.items.length ? `<div class="member-list">${memberData.items.map((item) => {
          const mName = item.group_nickname || item.name || "未命名成员";
          const hay = [item.group_nickname, item.name, item.wechat_id, item.user_id].filter(Boolean).join(" ").toLowerCase();
          return `<article data-member-search="${escapeHtml(hay)}">${avatarMarkup("member-avatar", mName, item.avatar)}<div><strong>${escapeHtml(mName)}</strong><div class="member-identities"><small><span>微信号</span>${escapeHtml(item.wechat_id || "未提供")}</small><small><span>微信标识</span>${escapeHtml(item.user_id || "未提供")}</small></div></div></article>`;
        }).join("")}</div><div class="member-empty" id="groupMemberSearchEmpty" hidden>没有匹配的群成员。</div>${memberData.truncated ? '<p class="member-note">成员较多，本次仅显示前 500 人。</p>' : ""}`
      : '<div class="member-empty">当前接口没有返回成员。</div>';
    const statusPill = hasPolicy
      ? `<span class="inspector-status-pill ${botOn ? "is-on" : "is-off"}"><i aria-hidden="true"></i>${botOn ? "机器人运行中" : "机器人已停用"}</span>`
      : "";
    const header = `<header class="inspector-hero">
      <div class="inspector-group-title">
        ${avatarMarkup("group-avatar tone-0", group.name || "群", group.avatar)}
        <div class="inspector-identity-copy">
          <div class="inspector-title-row"><h2>${escapeHtml(group.name || "未命名群聊")}</h2>${statusPill}</div>
          <div class="inspector-meta-row">
            <code class="inspector-id">${escapeHtml(group.group_id)}</code>
            <button class="inspector-inline-copy copy-selected-group" type="button" title="复制群标识">${icon("i-copy")}<span>复制</span></button>
            <span class="inspector-meta-sep" aria-hidden="true">·</span>
            <span class="inspector-member-count">${escapeHtml(memberCount)}</span>
          </div>
        </div>
      </div>
      <div class="inspector-tool-bar">
        <button class="inspector-tool-btn ${state.groupInspectorView === "members" ? "is-active" : ""}" type="button" data-inspector-view="${state.groupInspectorView === "members" ? "policy" : "members"}">${icon("i-users")}<span>${state.groupInspectorView === "members" ? "返回规则" : "群成员"}</span></button>
        <button class="inspector-tool-btn chat-scheduled-entry" type="button">${icon("i-clock")}<span>定时任务</span></button>
        <button class="inspector-tool-btn icon-only" id="refreshGroupPolicy" type="button" title="重新读取规则" aria-label="重新读取规则" ${state.groupPolicies[group.group_id]?.loading ? "disabled" : ""}>${icon("i-refresh")}</button>
      </div>
    </header>`;
    const policyBody = `<div class="inspector-scroll">${groupPolicyMarkup(policyData)}</div>
      <footer class="inspector-footer">
        <span id="groupPolicyNote" role="status" class="${isDirty ? "is-dirty" : ""}">${groupPolicyNote(group.group_id)}</span>
        <div class="inspector-footer-actions">
          <button class="button ghost small policy-discard-btn" id="discardGroupDraft" type="button" ${isDirty ? "" : "hidden"}>撤销修改</button>
          <button class="button primary policy-save-btn" type="submit" form="groupPolicyForm" ${policyData?.loading || policyData?.error || policyData?.policyConflict ? "disabled" : ""}>保存群聊规则</button>
        </div>
      </footer>`;
    const membersBody = `<div class="inspector-scroll members-view"><section class="policy-card members-section"><div class="members-heading"><div><strong>群成员</strong><span>按需读取，最多展示 500 人</span></div><div class="members-heading-tools">${memberData?.items?.length ? `<label class="policy-feature-search members-search">${icon("i-search")}<input id="groupMemberSearch" type="search" placeholder="搜索昵称或微信号…" autocomplete="off"></label>` : ""}<button class="button ghost small" id="loadGroupMembers" type="button" ${memberData?.loading ? "disabled" : ""}>${memberData?.loading ? "正在读取…" : "重新读取"}</button></div></div>${memberMarkup}<div class="policy-summary">微信未提供的信息显示为“未知”。</div></section></div><footer class="inspector-footer"><span>成员列表不会写入配置。</span><div class="inspector-footer-actions"><button class="button ghost small" type="button" data-inspector-view="policy">返回群规则</button></div></footer>`;
    panel.innerHTML = `${header}${state.groupInspectorView === "members" ? membersBody : policyBody}`;
    $(".copy-selected-group", panel)?.addEventListener("click", () => copyText(group.group_id, "群标识"));
    const openGroupSchedules = () => openScheduledForChat({type: "group", id: group.group_id, name: group.name}, state.groupAccount);
    $(".chat-scheduled-entry", panel)?.addEventListener("click", openGroupSchedules);
    $("[data-open-chat-schedules]", panel)?.addEventListener("click", (event) => { event.preventDefault(); openGroupSchedules(); });
    $$('[data-inspector-view]', panel).forEach((button) => button.addEventListener("click", () => {
      state.groupInspectorView = button.dataset.inspectorView;
      renderGroupInspector();
      if (state.groupInspectorView === "members" && !state.groupMembers[group.group_id]) {
        void hydrateGroupMemberCounts([group.group_id], state.groupMemberLoad);
      }
    }));
    $("#loadGroupMembers")?.addEventListener("click", () => loadGroupMembers(group.group_id));
    $("#groupMemberSearch")?.addEventListener("input", (event) => {
      const q = (event.target.value || "").trim().toLowerCase();
      let shown = 0;
      $$(".member-list article", panel).forEach((node) => {
        const ok = !q || (node.dataset.memberSearch || "").includes(q);
        node.hidden = !ok;
        if (ok) shown += 1;
      });
      const empty = $("#groupMemberSearchEmpty", panel);
      if (empty) empty.hidden = shown > 0;
    });
    $("#refreshGroupPolicy")?.addEventListener("click", () => refreshGroupPolicy(group.group_id));
    $("#loadGroupPolicy")?.addEventListener("click", () => loadGroupPolicy(group.group_id));
    $("#discardGroupDraft", panel)?.addEventListener("click", () => {
      delete groupDrafts[group.group_id];
      renderGroupInspector();
    });
    bindAvatarFallbacks(panel);
    const policyForm = $("#groupPolicyForm");
    if (policyForm) {
      void chatProfiles.mount($("#groupChatProfile"), group.group_id, "group", state.groupAccount);
      bindPolicyForm(policyForm, state.groupAccount, group.group_id, group.name, true);
      const rememberDraft = (event) => {
        if (!event.target.name) return;
        const current = groupDrafts[group.group_id] || state.groupPolicies[group.group_id] || policyData;
        groupDrafts[group.group_id] = {...current, featureDirty: current.featureDirty || event.target.name === "allowed_features",
          policy: {...current.policy, ...readGroupPolicyForm(policyForm), daily_limit: policyForm.elements.daily_limit.value}};
        updateInspectorDirtyUi(panel, "#groupPolicyNote", "#discardGroupDraft", true, groupPolicyNote(group.group_id));
        if (event.target.name === "allowed_features") refreshFeatureMatrixUi(policyForm);
        if (event.target.name === "bot_enabled") updateInspectorStatusPill(panel, policyForm.elements.bot_enabled.checked);
        if (event.target.name === "reply_mode") syncReplyModeSegmented(policyForm, policyForm.elements.reply_mode.value);
      };
      policyForm.addEventListener("input", rememberDraft);
      policyForm.addEventListener("change", rememberDraft);
      $$(".toggle input", policyForm).forEach((input) => input.addEventListener("change", updatePolicyToggle));
      $$("[data-reply-mode]", policyForm).forEach((btn) => btn.addEventListener("click", () => {
        const select = policyForm.elements?.reply_mode;
        const nextMode = btn.dataset.replyMode;
        if (!select || !nextMode || select.value === nextMode) return;
        select.value = nextMode;
        syncReplyModeSegmented(policyForm, nextMode);
        select.dispatchEvent(new Event("change", {bubbles: true}));
      }));
      bindFeatureMatrixEvents(policyForm);
    }
    syncGroupPolicyPolling();
  }

  function groupPolicyMarkup(data) {
    if (!data) return '<section class="policy-card policy-card-core"><h3>本群机器人规则</h3><button class="button secondary small" id="loadGroupPolicy" type="button">读取群聊规则</button></section>';
    if (data.loading) return '<section class="policy-card policy-card-core"><div class="loading-row">正在读取规则…</div></section>';
    if (data.error) return `<section class="policy-card policy-card-core"><div class="member-empty error">${escapeHtml(data.error)}</div></section>`;
    const policy = data.policy || {};
    const quiet = policy.quiet_hours || {};
    const allowed = new Set(policy.allowed_features || []);
    const features = data.features || [];
    const checkedCount = features.filter((feature) => allowed.has(feature.id)).length;
    const replyMode = policy.reply_mode || "mention";
    const featureChoices = features.map((feature) => {
      const checked = allowed.has(feature.id);
      return `<label class="option-check policy-feature-chip ${checked ? "is-checked" : ""}" data-feature-name="${escapeHtml(String(feature.name || "").toLowerCase())}">
        <input name="allowed_features" type="checkbox" value="${escapeHtml(feature.id)}" ${checked ? "checked" : ""}>
        <span class="feature-chip-box" aria-hidden="true">${icon("i-check")}</span>
        <span class="feature-chip-label">${escapeHtml(feature.name)}</span>
      </label>`;
    }).join("");
    return `<form class="group-policy-form" id="groupPolicyForm" data-revision="${escapeHtml(policy.revision || "")}" novalidate>
      <section class="policy-card policy-card-core">
        <div class="policy-row toggle-line">
          <div class="policy-row-copy"><strong>在本群使用机器人</strong><small>关闭后暂停本群全部自动回复、功能触发与主动发言</small></div>
          <span class="toggle"><input id="groupBotEnabled" name="bot_enabled" type="checkbox" ${policy.bot_enabled ? "checked" : ""}><label class="toggle-track" for="groupBotEnabled" aria-label="切换本群机器人"></label><span>${policy.bot_enabled ? "已启用" : "已停用"}</span></span>
        </div>
        <div class="policy-row policy-reply-row">
          <div class="policy-row-copy"><strong>回复方式</strong><small>决定普通群聊中机器人何时介入对话</small></div>
          <div class="reply-mode-control">
            <div class="policy-segmented" role="radiogroup" aria-label="回复方式">
              <button type="button" role="radio" data-reply-mode="mention" class="${replyMode === "mention" ? "active" : ""}" aria-checked="${replyMode === "mention"}">仅 @ 或引用 <em class="seg-tag">推荐</em></button>
              <button type="button" role="radio" data-reply-mode="natural" class="${replyMode === "natural" ? "active" : ""}" aria-checked="${replyMode === "natural"}">自然参与</button>
              <button type="button" role="radio" data-reply-mode="off" class="${replyMode === "off" ? "active" : ""}" aria-checked="${replyMode === "off"}">不回复</button>
            </div>
            <select name="reply_mode" class="policy-native-select-sync" aria-label="回复方式" hidden>
              <option value="mention" ${replyMode === "mention" ? "selected" : ""}>仅在点名或引用时回复（推荐）</option>
              <option value="natural" ${replyMode === "natural" ? "selected" : ""}>相关话题可自然参与</option>
              <option value="off" ${replyMode === "off" ? "selected" : ""}>不回复</option>
            </select>
          </div>
        </div>
        <div id="groupChatProfile" class="chat-profile policy-row-profile"></div>
      </section>

      <details class="policy-card policy-card-features advanced-details" open>
        <summary class="policy-card-head">
          <span class="policy-card-head-left">
            <span class="policy-card-title">可用功能</span>
            <span class="policy-count-pill" data-feature-counter>${checkedCount} / ${features.length} 已开启</span>
          </span>
          <span class="policy-feature-quick-actions">
            <button type="button" class="policy-chip-action is-accent" data-grant-links>${icon("i-sparkles")}<span>一键开订阅</span></button>
            <button type="button" class="policy-chip-action" data-feature-bulk="all">全选</button>
            <button type="button" class="policy-chip-action" data-feature-bulk="none">清空</button>
            <button type="button" class="policy-chip-action" data-feature-expand aria-expanded="false">展开全览 ⤢</button>
          </span>
        </summary>
        <div class="policy-card-body">
          <div class="policy-feature-toolbar">
            <div class="policy-filter-pills" role="group" aria-label="按开启状态筛选功能">
              <button type="button" class="active" data-feature-filter="all" aria-pressed="true">全部 (${features.length})</button>
              <button type="button" data-feature-filter="enabled" aria-pressed="false">已开启 (${checkedCount})</button>
              <button type="button" data-feature-filter="disabled" aria-pressed="false">未开启 (${features.length - checkedCount})</button>
            </div>
            <label class="policy-feature-search">
              ${icon("i-search")}
              <input type="search" data-feature-search placeholder="搜索功能名称…" autocomplete="off" aria-label="搜索功能名称">
              <button type="button" class="policy-search-clear" data-feature-search-clear hidden aria-label="清空功能搜索">×</button>
            </label>
          </div>
          <div class="policy-feature-scroll-wrap">
            <div class="option-grid compact-options group-feature-options policy-feature-grid">${featureChoices || "<span class='subtle'>当前没有可分配的功能</span>"}</div>
            <div class="policy-feature-empty" data-feature-empty hidden>没有匹配的功能，试试清除关键词或切换筛选。</div>
            <div class="policy-feature-fade" aria-hidden="true"></div>
          </div>
        </div>
      </details>

      <details class="policy-card policy-card-schedule advanced-details" open>
        <summary class="policy-card-head">
          <span class="policy-card-head-left"><span class="policy-card-title">定时推送与免打扰</span></span>
          <button type="button" class="policy-card-link" data-open-chat-schedules>查看本群定时任务 →</button>
        </summary>
        <div class="policy-card-body policy-schedule-body">
          <div class="policy-schedule-grid">
            <div class="policy-subcard toggle-line">
              <div class="policy-row-copy"><strong>接收定时推送</strong><small>允许本群执行已配置的定时任务</small></div>
              <span class="toggle"><input id="groupScheduledEnabled" name="scheduled_enabled" type="checkbox" ${policy.scheduled_enabled !== false ? "checked" : ""}><label class="toggle-track" for="groupScheduledEnabled" aria-label="切换本群定时任务"></label><span>${policy.scheduled_enabled !== false ? "已允许" : "已暂停"}</span></span>
            </div>
            <div class="policy-subcard policy-limit-subcard">
              <div class="policy-row-copy"><label for="groupDailyLimit">每日定时上限</label><small>填 0 表示暂停推送</small></div>
              <div class="policy-limit-input-wrap"><input id="groupDailyLimit" name="daily_limit" type="number" min="0" max="100" required value="${escapeHtml(policy.daily_limit ?? 3)}"><span>条 / 天</span></div>
            </div>
          </div>
          ${paymentMarkup(data, "group")}
          <div class="policy-subcard policy-quiet-subcard toggle-line">
            <div class="policy-row-copy"><strong>安静时段（免打扰）</strong><small>在设定时段内暂停本群的定时消息推送</small></div>
            <div class="policy-quiet-controls">
              <div class="quiet-hours-fields quiet-hours-inline" id="groupQuietHoursFields" ${quiet.enabled ? "" : "hidden"}>
                <input name="quiet_start" type="time" aria-label="安静时段开始时间" value="${escapeHtml(quiet.start || "22:00")}">
                <span class="quiet-sep">至</span>
                <input name="quiet_end" type="time" aria-label="安静时段结束时间" value="${escapeHtml(quiet.end || "08:00")}">
              </div>
              <span class="toggle"><input id="groupQuietEnabled" name="quiet_enabled" type="checkbox" aria-controls="groupQuietHoursFields" ${quiet.enabled ? "checked" : ""}><label class="toggle-track" for="groupQuietEnabled" aria-label="切换本群安静时段"></label><span>${quiet.enabled ? "已启用" : "已关闭"}</span></span>
            </div>
          </div>
        </div>
      </details>
    </form>`;
  }

  function readChatPolicyForm(form) {
    return {
      bot_enabled: form.elements.bot_enabled.checked,
      scheduled_enabled: form.elements.scheduled_enabled.checked,
      ...(form.elements.auto_red_packet ? {auto_red_packet: form.elements.auto_red_packet.checked} : {}),
      ...(form.elements.auto_transfer ? {auto_transfer: form.elements.auto_transfer.checked} : {}),
      allowed_features: $$('input[name="allowed_features"]:checked', form).map((input) => input.value),
      quiet_hours: {
        enabled: form.elements.quiet_enabled.checked,
        start: form.elements.quiet_start.value,
        end: form.elements.quiet_end.value,
        timezone: "Asia/Shanghai",
      },
      daily_limit: Number(form.elements.daily_limit.value),
    };
  }

  function validateChatPolicyForm(form) {
    const invalid = form.querySelector(":invalid");
    if (invalid) {
      for (let ancestor = invalid.parentElement; ancestor && ancestor !== form; ancestor = ancestor.parentElement) {
        if (ancestor.tagName === "DETAILS") ancestor.open = true;
      }
    }
    return form.reportValidity();
  }

  function readGroupPolicyForm(form) {
    return {...readChatPolicyForm(form), reply_mode: form.elements.reply_mode.value};
  }

  async function saveGroupPolicy(form, account, groupId, current, sameLogin) {
    if (!validateChatPolicyForm(form)) return;
    const button = $('button[form="groupPolicyForm"]');
    if (!button) return;
    if (groupDrafts[groupId]?.policyConflict) return;
    const policies = state.groupPolicies;
    button.disabled = true;
    button.textContent = "正在检查影响…";
    try {
      const values = readGroupPolicyForm(form);
      const revision = form.dataset.revision || "";
      const draft = groupDrafts[groupId];
      const preview = await api("preview_group_policy", account, groupId, values, revision);
      const guardTransfer = () => {
        if (!current() || form.dataset.revision !== revision
            || (values.auto_transfer && !form.elements.auto_transfer?.checked)
            || (values.auto_red_packet && !form.elements.auto_red_packet?.checked)) {
          throw new Error("群聊或收款规则已变化，请重新核对后保存。");
        }
      };
      guardTransfer();
      const impact = Array.isArray(preview.impact) ? preview.impact : ["本次修改只影响当前群的机器人规则。"];
      button.disabled = false;
      button.textContent = "保存群聊规则";
      confirmAction({
        title: "确认应用本群规则？",
        message: impact.join(" ") + " 保存只更新本机配置，不会向群内发送消息。",
        confirmText: "保存并回读",
        intent: "primary",
        onConfirm: async () => {
          if (!canUseChatAccount() || state.groupAccount !== account || state.groupPolicies !== policies) throw new Error("微信账号尚未确认或已变化，请恢复连接后重新选择群聊。");
          guardTransfer();
          groupPolicySaves.add(groupId);
          let saved;
          try { saved = await api("save_group_policy", account, groupId, values, revision); }
          finally { groupPolicySaves.delete(groupId); }
          if (!sameLogin() || state.groupPolicies !== policies) return;
          if (!saved?.saved || saved.account_id !== account || saved.group_id !== groupId || !saved.revision) {
            throw new Error("未收到本群规则的保存确认，请重新读取规则后核对。");
          }
          const previous = policies[groupId] || {};
          policies[groupId] = {...previous, policy: saved, features: (previous.features || []).map((feature) => ({
            ...feature, allowed: (saved.allowed_features || []).includes(feature.id),
          }))};
          if (groupDrafts[groupId] === draft) delete groupDrafts[groupId];
          else if (groupDrafts[groupId]) groupDrafts[groupId].policy.revision = saved.revision;
          if (state.selectedGroup === groupId) {
            renderGroupInspector();
            if (!groupDrafts[groupId]) $("#groupPolicyNote").textContent = "群聊规则已保存并回读确认。";
          }
          toast(groupDrafts[groupId] ? "群聊规则已保存；检查期间的新修改仍未保存，已为你保留。" : "群聊规则已保存并回读确认。");
        },
      });
      return;
    } catch (error) { reportError(error); }
    finally { button.disabled = false; button.textContent = "保存群聊规则"; }
  }

  async function hydrateGroupMemberCounts(groupIds, generation, options = {}) {
    const pending = [...new Set(groupIds)];
    let nextIndex = 0;
    const workerCount = Math.min(GROUP_MEMBER_REQUEST_CONCURRENCY, pending.length);
    const workers = Array.from({length: workerCount}, async () => {
      while (generation === state.groupMemberLoad) {
        const index = nextIndex++;
        if (index >= pending.length) return;
        await loadGroupMembers(pending[index], {
          generation,
          background: options.preMarked === true,
          suppressInitialRender: options.preMarked === true,
          silentErrors: options.preMarked === true,
        });
      }
    });
    await Promise.all(workers);
  }

  function pumpGroupMemberRequestQueue() {
    while (groupMemberRequestsActive < GROUP_MEMBER_REQUEST_CONCURRENCY && groupMemberRequestQueue.length) {
      const request = groupMemberRequestQueue.shift();
      if (request.generation !== state.groupMemberLoad
          || !canUseChatAccount()
          || !state.groups.some((item) => item.group_id === request.groupId)
          || (request.background && (window.document?.hidden || state.activePage !== "groups" || state.chatManagementTab !== "groups"))) {
        request.resolve(null);
        continue;
      }
      groupMemberRequestsActive += 1;
      Promise.resolve()
        .then(() => api("get_group_members", request.groupId))
        .then(request.resolve, request.reject)
        .finally(() => {
          groupMemberRequestsActive -= 1;
          pumpGroupMemberRequestQueue();
        });
    }
  }

  function queueGroupMemberRequest(groupId, generation, background) {
    return new Promise((resolve, reject) => {
      groupMemberRequestQueue.push({groupId, generation, background, resolve, reject});
      pumpGroupMemberRequestQueue();
    });
  }

  async function loadGroupMembers(groupId, options = {}) {
    const background = options?.background === true;
    const generation = options?.generation ?? state.groupMemberLoad;
    if (generation !== state.groupMemberLoad || !state.groups.some((item) => item.group_id === groupId)) return;
    const requestKey = `${generation}:${groupId}`;
    if (groupMemberLoadsInFlight.has(requestKey)) return;
    groupMemberLoadsInFlight.add(requestKey);
    try {
      const previous = state.groupMembers[groupId] || {};
      state.groupMembers[groupId] = {
        ...previous,
        loading: true,
        error: "",
        items: Array.isArray(previous.items) ? previous.items : [],
      };
      if (!background && !options.suppressInitialRender) renderGroups();
      let lastError = null;
      for (let attempt = 0; attempt <= GROUP_MEMBER_RETRY_DELAYS_MS.length; attempt += 1) {
        if (attempt) {
          await new Promise((resolve) => window.setTimeout(resolve, GROUP_MEMBER_RETRY_DELAYS_MS[attempt - 1]));
        }
        if (generation !== state.groupMemberLoad
            || !canUseChatAccount()
            || !state.groups.some((item) => item.group_id === groupId)
            || (background && (window.document?.hidden || state.activePage !== "groups" || state.chatManagementTab !== "groups"))) return;
        try {
          const data = await queueGroupMemberRequest(groupId, generation, background);
          if (!data) return;
          if (generation !== state.groupMemberLoad || !state.groups.some((item) => item.group_id === groupId)) return;
          const items = Array.isArray(data.items) ? data.items : [];
          const total = Number.isSafeInteger(data.total) ? data.total : items.length;
          const cachedCount = state.groupMemberCounts[groupId];
          const resolvedCount = hasGroupMemberCount(total) ? total : cachedCount;
          if (!hasGroupMemberCount(resolvedCount)) {
            throw new Error("群成员接口没有返回有效人数，未覆盖已有记录。");
          }
          state.groupMembers[groupId] = {
            loading: false,
            items,
            total: resolvedCount,
            truncated: Boolean(data.truncated),
          };
          rememberGroupMemberCount(groupId, resolvedCount);
          lastError = null;
          break;
        } catch (error) {
          lastError = error;
        }
      }
      if (lastError) {
        if (generation !== state.groupMemberLoad || !state.groups.some((item) => item.group_id === groupId)) return;
        state.groupMembers[groupId] = {loading: false, items: [], error: lastError?.message || "成员暂时无法读取，请稍后重试。"};
        if (!background && !options.silentErrors) reportError(lastError);
      }
      renderGroups({preserveInspector: background});
      if (background && state.selectedGroup === groupId && state.groupInspectorView === "members") renderGroupInspector();
    } finally {
      groupMemberLoadsInFlight.delete(requestKey);
      if (generation === state.groupMemberLoad && state.groupMembers[groupId]?.loading) {
        delete state.groupMembers[groupId];
        renderGroups({preserveInspector: true});
        if (state.selectedGroup === groupId && state.groupInspectorView === "members") renderGroupInspector();
      }
    }
  }

  function contactDisplayName(contact) {
    return contact?.remark || contact?.nickname || contact?.name || contact?.alias || contact?.user_id || "未命名联系人";
  }

  function contactRegion(contact) {
    return [contact?.country, contact?.province, contact?.city].filter(Boolean).join(" · ") || "未提供";
  }

  function contactDirectoryStatus(data, failed = false) {
    const panel = $("#contactDirectoryStatus");
    const stale = Boolean(data?.stale || failed);
    panel.className = `directory-status ${stale ? "warning" : "success"}`;
    const title = stale
      ? (state.contacts.length ? "本次未更新，正在显示上次结果" : "联系人暂时无法读取")
      : "联系人列表已更新";
    const message = data?.message || (failed
      ? "请确认机器人已连接微信，再重新刷新。"
      : "查看和刷新不会向任何联系人发送消息。");
    panel.innerHTML = `<div><strong>${escapeHtml(title)}</strong><span>${escapeHtml(message)}</span></div>`;
  }

  async function loadContacts(refresh = false, options = {}) {
    if (state.contactsBusy || !canUseChatAccount()) return;
    const background = options.background === true;
    state.contactsBusy = true;
    const generation = ++state.contactLoad;
    const button = $("#refreshContacts");
    if (!background) {
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
      button.innerHTML = `${icon("i-refresh")}<span>${refresh ? "正在刷新…" : "正在读取…"}</span>`;
    }
    if (!state.contactsLoaded) $("#contactRows").innerHTML = '<tr><td colspan="4" class="table-empty">正在读取当前微信通讯录…</td></tr>';
    try {
      const data = await api("get_contacts", refresh);
      if (generation !== state.contactLoad || state.status?.runtime?.account_status_available === false) return;
      const previousAccount = state.contactAccount;
      const previousContacts = JSON.stringify(state.contacts);
      const previousStale = state.contactStale;
      const previousTruncated = state.contactTruncated;
      state.contacts = Array.isArray(data.items) ? data.items : [];
      state.contactAccount = data.account_id || "";
      if (previousAccount !== state.contactAccount) {
        state.selectedContact = null;
        state.contactDetails = {};
        state.privatePolicies = {};
        privateDrafts = {};
        privatePolicySaves = new Set();
        state.contactPage = 1;
      }
      state.contactUpdatedAt = data.updated_at || "";
      state.contactStale = Boolean(data.stale);
      state.contactTruncated = Boolean(data.truncated);
      state.contactsLoaded = true;
      if (state.selectedContact && !state.contacts.some((item) => item.user_id === state.selectedContact)) {
        state.selectedContact = null;
      }
      contactDirectoryStatus(data);
      if (!background || previousContacts !== JSON.stringify(state.contacts)
          || previousAccount !== state.contactAccount || previousStale !== state.contactStale
          || previousTruncated !== state.contactTruncated) {
        renderContacts({preserveInspector: true});
      } else {
        $("#contactUpdated").textContent = state.contactUpdatedAt
          ? `${state.contactStale ? "上次成功" : "更新于"} ${fullTime(state.contactUpdatedAt)}` : "尚无可用结果";
      }
    } catch (error) {
      if (generation !== state.contactLoad) return;
      state.contactStale = true;
      contactDirectoryStatus({message: error?.message}, true);
      renderContacts({preserveInspector: true});
      if (!background) reportError(error);
    } finally {
      if (generation === state.contactLoad) {
        state.contactsBusy = false;
        button.disabled = !canUseChatAccount();
        if (!background) {
          button.removeAttribute("aria-busy");
          button.innerHTML = `${icon("i-refresh")}<span>刷新联系人</span>`;
        }
      }
    }
  }

  function filteredContacts() {
    const keyword = $("#contactSearch").value.trim().toLocaleLowerCase("zh-CN");
    return state.contacts.filter((item) => {
      const haystack = [
        item.name, item.nickname, item.remark, item.alias, item.user_id,
        item.country, item.province, item.city, item.contact_type,
      ].filter(Boolean).join("\n").toLocaleLowerCase("zh-CN");
      return !keyword || haystack.includes(keyword);
    });
  }

  function renderContacts(options = {}) {
    const scroll = $(".contact-table-scroll");
    const previousScroll = scroll?.scrollTop || 0;
    const items = filteredContacts();
    const pageCount = Math.max(1, Math.ceil(items.length / CONTACT_PAGE_SIZE));
    state.contactPage = Math.min(Math.max(1, state.contactPage), pageCount);
    const start = (state.contactPage - 1) * CONTACT_PAGE_SIZE;
    const visible = items.slice(start, start + CONTACT_PAGE_SIZE);
    const keyword = Boolean($("#contactSearch").value.trim());
    const countUnavailable = state.contactStale && !state.contactUpdatedAt && !state.contacts.length;
    $("#contactCount").textContent = countUnavailable
      ? "联系人数量暂不可用"
      : keyword ? `${items.length} / ${state.contacts.length} 位联系人` : `${state.contacts.length} 位联系人`;
    const contactTabCount = $("#contactTabCount");
    if (contactTabCount) contactTabCount.textContent = state.contacts.length ? String(state.contacts.length) : "";
    $("#contactUpdated").textContent = state.contactUpdatedAt
      ? `${state.contactStale ? "上次成功" : "更新于"} ${fullTime(state.contactUpdatedAt)}`
      : "尚无可用结果";
    const empty = state.contacts.length
      ? "没有符合条件的联系人"
      : (state.contactStale ? "尚未读取到联系人，请连接微信后重试" : "当前账号没有可显示的联系人");
    $("#contactRows").innerHTML = visible.length ? visible.map((item) => {
      const selected = item.user_id === state.selectedContact;
      const displayName = contactDisplayName(item);
      const account = item.alias || "未设置微信号";
      return `<tr class="contact-row ${selected ? "selected" : ""}" data-contact-id="${escapeHtml(item.user_id)}" tabindex="0" aria-selected="${selected}">
        <td><span class="group-name-cell">${avatarMarkup("contact-avatar", displayName, item.avatar)}<span><strong class="group-name">${escapeHtml(displayName)}</strong><small>${escapeHtml(item.contact_type || item.nickname || "微信联系人")}</small></span></span></td>
        <td><span class="contact-account">${escapeHtml(account)}</span><code class="contact-id">${escapeHtml(item.user_id)}</code></td>
        <td>${escapeHtml(contactRegion(item))}</td>
        <td><button class="row-action inspect-contact ${selected ? "active" : ""}" type="button" data-contact-id="${escapeHtml(item.user_id)}">${selected ? "正在查看" : "查看"}</button></td>
      </tr>`;
    }).join("") : `<tr><td colspan="4" class="table-empty">${escapeHtml(empty)}</td></tr>`;
    const first = items.length ? start + 1 : 0;
    const last = Math.min(start + visible.length, items.length);
    $("#contactRange").textContent = `第 ${first}–${last} 项，共 ${items.length} 项${state.contactTruncated ? " · 接口结果已截断" : ""}`;
    $("#contactPrevious").disabled = state.contactPage <= 1;
    $("#contactNext").disabled = state.contactPage >= pageCount;
    $$(".contact-row").forEach((row) => {
      const select = () => selectContact(row.dataset.contactId);
      row.addEventListener("click", (event) => { if (!event.target.closest("button")) select(); });
      row.addEventListener("keydown", (event) => { if (["Enter", " "].includes(event.key)) { event.preventDefault(); select(); } });
    });
    $$(".inspect-contact").forEach((button) => button.addEventListener("click", () => selectContact(button.dataset.contactId)));
    bindAvatarFallbacks($("#contactRows"));
    if (!options.preserveInspector || !state.selectedContact) renderContactInspector();
    if (scroll) scroll.scrollTop = previousScroll;
  }

  async function selectContact(contactId) {
    const items = filteredContacts();
    const index = items.findIndex((item) => item.user_id === contactId);
    if (index >= 0) {
      const targetPage = Math.floor(index / CONTACT_PAGE_SIZE) + 1;
      if (state.contactPage !== targetPage) state.contactPage = targetPage;
    }
    if (state.selectedContact === contactId) return;
    state.selectedContact = contactId;
    renderContacts();
    $("#contactInspector").scrollIntoView({block: "nearest", behavior: "smooth"});
    await Promise.all([loadContactDetail(contactId), loadPrivatePolicy(contactId)]);
  }

  async function loadContactDetail(contactId) {
    if (!canUseChatAccount()) return;
    const account = state.contactAccount;
    const details = state.contactDetails;
    if (details[contactId]?.loading) return;
    details[contactId] = {loading: true};
    renderContactInspector();
    try {
      const data = await api("get_contact_detail", contactId);
      if (state.contactAccount !== account || state.contactDetails !== details) return;
      const detail = data?.item || {};
      details[contactId] = detail;
      const index = state.contacts.findIndex((item) => item.user_id === contactId);
      if (index >= 0) state.contacts[index] = {...state.contacts[index], ...detail};
    } catch (error) {
      if (state.contactAccount !== account || state.contactDetails !== details) return;
      details[contactId] = {error: error?.message || "联系人详情暂时无法读取。"};
      reportError(error);
    }
    if (state.selectedContact === contactId) renderContactInspector();
  }

  async function loadPrivatePolicy(contactId, force = false) {
    if (!canUseChatAccount() || !state.contactAccount || !contactId) return;
    const account = state.contactAccount;
    const policies = state.privatePolicies;
    if (policies[contactId]?.loading || (!force && policies[contactId] && !policies[contactId].error)) return;
    policies[contactId] = {loading: true};
    if (state.selectedContact === contactId) renderContactInspector();
    try {
      const data = await api("get_private_policy", account, contactId);
      if (state.contactAccount !== account || state.privatePolicies !== policies) return;
      policies[contactId] = data;
    } catch (error) {
      if (state.contactAccount !== account || state.privatePolicies !== policies) return;
      policies[contactId] = {error: error?.message || "联系人可用功能暂时无法读取。"};
      reportError(error);
    }
    if (state.selectedContact === contactId) renderContactInspector();
    return !policies[contactId]?.error;
  }

  function refreshPrivatePolicy(contactId) {
    const account = state.contactAccount;
    const policies = state.privatePolicies;
    const refresh = () => {
      if (!canUseChatAccount() || state.contactAccount !== account || state.privatePolicies !== policies) throw new Error("微信账号尚未确认或已变化，请恢复连接后重新选择联系人。");
      if (privatePolicySaves.has(contactId)) throw new Error("私聊规则正在保存，请稍后重新读取。");
      delete privateDrafts[contactId];
      chatProfiles.invalidate();
      return loadPrivatePolicy(contactId, true);
    };
    if (privateDrafts[contactId]) {
      confirmAction({title: "重新读取私聊规则？", message: "此联系人未保存的修改将被丢弃。", confirmText: "丢弃并重新读取", onConfirm: refresh});
    } else void refresh();
  }

  function privatePolicyMarkup(data, contact) {
    if (!data || data.loading) return '<section class="policy-card policy-card-core"><div class="loading-row">正在读取聊天规则…</div></section>';
    if (data.error) return `<section class="policy-card policy-card-core"><div class="member-empty error">${escapeHtml(data.error)}</div></section>`;
    const policy = data.policy || {};
    const quiet = policy.quiet_hours || {};
    const allowed = new Set(policy.allowed_features || []);
    const features = data.features || [];
    const checkedCount = features.filter((feature) => allowed.has(feature.id)).length;
    const isWechatTeam = String(policy.contact_id || "").trim().toLowerCase() === "weixin";
    const choices = features.map((feature) => {
      const checked = allowed.has(feature.id);
      return `<label class="option-check policy-feature-chip ${checked ? "is-checked" : ""}" data-feature-name="${escapeHtml(String(feature.name || "").toLowerCase())}">
        <input name="allowed_features" type="checkbox" value="${escapeHtml(feature.id)}" ${checked ? "checked" : ""}>
        <span class="feature-chip-box" aria-hidden="true">${icon("i-check")}</span>
        <span class="feature-chip-label">${escapeHtml(feature.name)}</span>
      </label>`;
    }).join("");
    return `<form class="private-feature-policy" id="privatePolicyForm" data-revision="${escapeHtml(policy.revision || "")}" novalidate>
      <section class="policy-card policy-card-core">
        <div class="policy-row toggle-line">
          <div class="policy-row-copy"><strong>在此私聊使用机器人</strong><small>关闭后暂停此私聊的自动回复与功能触发</small></div>
          <span class="toggle"><input id="privateBotEnabled" name="bot_enabled" type="checkbox" ${policy.bot_enabled !== false ? "checked" : ""}><label class="toggle-track" for="privateBotEnabled" aria-label="切换此私聊机器人"></label><span>${policy.bot_enabled !== false ? "已启用" : "已停用"}</span></span>
        </div>
        ${isWechatTeam ? '<div class="policy-row toggle-line"><div class="policy-row-copy"><strong>微信团队私聊的模型回复</strong><small>系统消息频道默认不触发模型回复</small></div><span class="toggle"><input id="privateModelReplyDisabled" type="checkbox" disabled><label class="toggle-track" for="privateModelReplyDisabled" aria-label="微信团队私聊模型回复已关闭"></label><span>已关闭</span></span></div>' : ""}
        <div id="privateChatProfile" class="chat-profile policy-row-profile"></div>
      </section>

      <details class="policy-card policy-card-features advanced-details" open>
        <summary class="policy-card-head">
          <span class="policy-card-head-left">
            <span class="policy-card-title">可用功能</span>
            <span class="policy-count-pill" data-feature-counter>${checkedCount} / ${features.length} 已开启</span>
          </span>
          <span class="policy-feature-quick-actions">
            <button type="button" class="policy-chip-action is-accent" data-grant-links>${icon("i-sparkles")}<span>一键开订阅</span></button>
            <button type="button" class="policy-chip-action" data-feature-bulk="all">全选</button>
            <button type="button" class="policy-chip-action" data-feature-bulk="none">清空</button>
            <button type="button" class="policy-chip-action" data-feature-expand aria-expanded="false">展开全览 ⤢</button>
          </span>
        </summary>
        <div class="policy-card-body">
          <div class="policy-feature-toolbar">
            <div class="policy-filter-pills" role="group" aria-label="按开启状态筛选功能">
              <button type="button" class="active" data-feature-filter="all" aria-pressed="true">全部 (${features.length})</button>
              <button type="button" data-feature-filter="enabled" aria-pressed="false">已开启 (${checkedCount})</button>
              <button type="button" data-feature-filter="disabled" aria-pressed="false">未开启 (${features.length - checkedCount})</button>
            </div>
            <label class="policy-feature-search">
              ${icon("i-search")}
              <input type="search" data-feature-search placeholder="搜索功能名称…" autocomplete="off" aria-label="搜索功能名称">
              <button type="button" class="policy-search-clear" data-feature-search-clear hidden aria-label="清空功能搜索">×</button>
            </label>
          </div>
          <div class="policy-feature-scroll-wrap">
            <div class="option-grid compact-options private-feature-options policy-feature-grid">${choices || "<span class='subtle'>当前没有可分配的功能</span>"}</div>
            <div class="policy-feature-empty" data-feature-empty hidden>没有匹配的功能，试试清除关键词或切换筛选。</div>
            <div class="policy-feature-fade" aria-hidden="true"></div>
          </div>
        </div>
      </details>

      <details class="policy-card policy-card-schedule advanced-details" open>
        <summary class="policy-card-head">
          <span class="policy-card-head-left"><span class="policy-card-title">定时推送与免打扰</span></span>
          <button type="button" class="policy-card-link" data-open-chat-schedules>查看该联系人定时任务 →</button>
        </summary>
        <div class="policy-card-body policy-schedule-body">
          <div class="policy-schedule-grid">
            <div class="policy-subcard toggle-line">
              <div class="policy-row-copy"><strong>接收定时推送</strong><small>允许向该联系人发送定时任务</small></div>
              <span class="toggle"><input id="privateScheduledEnabled" name="scheduled_enabled" type="checkbox" ${policy.scheduled_enabled !== false ? "checked" : ""}><label class="toggle-track" for="privateScheduledEnabled" aria-label="切换此私聊定时任务"></label><span>${policy.scheduled_enabled !== false ? "已允许" : "已暂停"}</span></span>
            </div>
            <div class="policy-subcard policy-limit-subcard">
              <div class="policy-row-copy"><label for="privateDailyLimit">每日定时上限</label><small>填 0 表示暂停推送</small></div>
              <div class="policy-limit-input-wrap"><input id="privateDailyLimit" name="daily_limit" type="number" min="0" max="100" required value="${escapeHtml(policy.daily_limit ?? 3)}"><span>条 / 天</span></div>
            </div>
          </div>
          ${!["公众号", "系统联系人"].includes(contact.contact_type)
            ? paymentMarkup(data, "private") : ""}
          <div class="policy-subcard policy-quiet-subcard toggle-line">
            <div class="policy-row-copy"><strong>安静时段（免打扰）</strong><small>在设定时段内暂停该联系人的定时消息推送</small></div>
            <div class="policy-quiet-controls">
              <div class="quiet-hours-fields quiet-hours-inline" id="privateQuietHoursFields" ${quiet.enabled ? "" : "hidden"}>
                <input name="quiet_start" type="time" aria-label="安静时段开始时间" value="${escapeHtml(quiet.start || "22:00")}">
                <span class="quiet-sep">至</span>
                <input name="quiet_end" type="time" aria-label="安静时段结束时间" value="${escapeHtml(quiet.end || "08:00")}">
              </div>
              <span class="toggle"><input id="privateQuietEnabled" name="quiet_enabled" type="checkbox" aria-controls="privateQuietHoursFields" ${quiet.enabled ? "checked" : ""}><label class="toggle-track" for="privateQuietEnabled" aria-label="切换此私聊安静时段"></label><span>${quiet.enabled ? "已启用" : "已关闭"}</span></span>
            </div>
          </div>
        </div>
      </details>
    </form>`;
  }

  function renderContactInspector() {
    const panel = $("#contactInspector");
    const contact = state.contacts.find((item) => item.user_id === state.selectedContact);
    panel.classList.toggle("empty", !contact);
    if (!contact) {
      const srLabel = state.contacts.length ? "选择一个联系人" : "暂时没有联系人 · 选择一个联系人";
      panel.innerHTML = `<div class="group-inspector-empty wechat-empty-canvas"><svg aria-hidden="true"><use href="#i-wechat-empty"/></svg><span class="visually-hidden">${srLabel}</span></div>`;
      return;
    }
    const detailState = state.contactDetails[contact.user_id];
    const detail = detailState && !detailState.loading && !detailState.error ? {...contact, ...detailState} : contact;
    const displayName = contactDisplayName(detail);
    const facts = contactFactsMarkup(detail);
    const detailsMessage = detailState?.loading
      ? '<div class="profile-state">正在读取最新个人资料…</div>'
      : detailState?.error
        ? `<div class="profile-state error">${escapeHtml(detailState.error)}</div>`
        : facts ? `<dl class="contact-facts">${facts}</dl>` : '<div class="profile-state">当前接口没有返回更多个人资料。</div>';
    const policyData = privateDrafts[contact.user_id] || state.privatePolicies[contact.user_id];
    const isDirty = Boolean(privateDrafts[contact.user_id]);
    const saving = privatePolicySaves.has(contact.user_id);
    const saveDisabled = !policyData || policyData.loading || policyData.error || saving;
    const hasPolicy = Boolean(policyData && !policyData.loading && !policyData.error);
    const botOn = policyData?.policy?.bot_enabled !== false;
    const statusPill = hasPolicy
      ? `<span class="inspector-status-pill ${botOn ? "is-on" : "is-off"}"><i aria-hidden="true"></i>${botOn ? "机器人运行中" : "机器人已停用"}</span>`
      : "";
    const noteText = isDirty ? "有未保存修改，切换联系人会保留。" : policyData?.policy?.saved ? "私聊规则已保存。" : "在线保存会立即应用到此私聊。";
    panel.innerHTML = `<header class="inspector-hero">
        <div class="inspector-group-title">
          ${avatarMarkup("contact-avatar large", displayName, detail.avatar)}
          <div class="inspector-identity-copy">
            <div class="inspector-title-row"><h2>${escapeHtml(displayName)}</h2>${statusPill}</div>
            <div class="inspector-meta-row">
              <code class="inspector-id">${escapeHtml(detail.alias || detail.user_id)}</code>
              <button class="inspector-inline-copy copy-contact" type="button" title="复制微信标识">${icon("i-copy")}<span>复制</span></button>
            </div>
          </div>
        </div>
        <div class="inspector-tool-bar contact-inspector-actions">
          <button class="inspector-tool-btn" type="button" data-contact-profile="${escapeHtml(contact.user_id)}">${icon("i-user-card")}<span>个人资料</span></button>
          <button class="inspector-tool-btn chat-scheduled-entry" type="button">${icon("i-clock")}<span>定时任务</span></button>
          <button class="inspector-tool-btn icon-only" id="refreshPrivatePolicy" type="button" title="重新读取规则" aria-label="重新读取规则" ${state.privatePolicies[contact.user_id]?.loading || saving ? "disabled" : ""}>${icon("i-refresh")}</button>
        </div>
      </header>
      <div class="inspector-scroll contact-detail-scroll">
        ${privatePolicyMarkup(policyData, detail)}
        <details class="policy-card contact-profile"><summary class="policy-card-head"><span class="policy-card-title">个人详情（微信缓存档案）</span></summary><div class="policy-card-body"><p class="subtle">资料只在当前运行期间保存在内存中。</p>${detailsMessage}</div></details>
      </div>
      <footer class="inspector-footer">
        <span id="privatePolicyNote" class="${isDirty ? "is-dirty" : ""}">${noteText}</span>
        <div class="inspector-footer-actions">
          <button class="button ghost small policy-discard-btn" id="discardPrivateDraft" type="button" ${isDirty ? "" : "hidden"}>撤销修改</button>
          <button class="button primary policy-save-btn" type="submit" form="privatePolicyForm" ${saveDisabled ? "disabled" : ""} ${saving ? 'aria-busy="true"' : ""}>${saving ? "正在保存…" : "保存私聊规则"}</button>
        </div>
      </footer>`;
    $(".copy-contact", panel)?.addEventListener("click", () => copyText(contact.user_id, "微信标识"));
    const accountId = state.contactAccount;
    $("[data-contact-profile]", panel)?.addEventListener("click", () => openContactProfile({accountId, contactId: contact.user_id, name: displayName}));
    const openPrivateSchedules = () => openScheduledForChat({type: "private", id: contact.user_id, name: displayName}, state.contactAccount);
    $(".chat-scheduled-entry", panel)?.addEventListener("click", openPrivateSchedules);
    $("[data-open-chat-schedules]", panel)?.addEventListener("click", (event) => { event.preventDefault(); openPrivateSchedules(); });
    $("#refreshPrivatePolicy", panel)?.addEventListener("click", () => refreshPrivatePolicy(contact.user_id));
    $("#discardPrivateDraft", panel)?.addEventListener("click", () => {
      delete privateDrafts[contact.user_id];
      renderContactInspector();
    });
    bindAvatarFallbacks(panel);
    void chatProfiles.mount($("#privateChatProfile"), contact.user_id, "private", state.contactAccount);
    const policyForm = $("#privatePolicyForm");
    if (policyForm) {
      bindPolicyForm(policyForm, accountId, contact.user_id, displayName, false);
      const rememberDraft = (event) => {
        if (!event.target.name) return;
        privateDrafts[contact.user_id] = {...policyData, policy: {...policyData.policy, ...readChatPolicyForm(policyForm), daily_limit: policyForm.elements.daily_limit.value}};
        updateInspectorDirtyUi(panel, "#privatePolicyNote", "#discardPrivateDraft", true, "有未保存修改，切换联系人会保留。");
        if (event.target.name === "allowed_features") refreshFeatureMatrixUi(policyForm);
        if (event.target.name === "bot_enabled") updateInspectorStatusPill(panel, policyForm.elements.bot_enabled.checked);
      };
      policyForm.addEventListener("input", rememberDraft);
      policyForm.addEventListener("change", rememberDraft);
      $$(".toggle input", policyForm).forEach((input) => input.addEventListener("change", updatePolicyToggle));
      bindFeatureMatrixEvents(policyForm);
    }
  }

  async function savePrivatePolicy(form, accountId, contactId, _current, sameLogin) {
    if (!validateChatPolicyForm(form)) return;
    const button = $('button[form="privatePolicyForm"]');
    if (!button || !contactId) return;
    const policies = state.privatePolicies;
    const saves = privatePolicySaves;
    if (saves.has(contactId)) return;
    const draft = privateDrafts[contactId];
    const values = readChatPolicyForm(form);
    saves.add(contactId);
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    button.textContent = "正在保存…";
    $("#refreshPrivatePolicy").disabled = true;
    try {
      const saved = await api("save_private_policy",
        accountId,
        contactId,
        values,
        form.dataset.revision || "",
      );
      if (!sameLogin() || state.privatePolicies !== policies) return;
      if (!saved?.saved || saved.account_id !== accountId || saved.contact_id !== contactId || !saved.revision) {
        throw new Error("未收到此私聊规则的保存确认，请重新读取规则后核对。");
      }
      const previous = policies[contactId] || {};
      policies[contactId] = {...previous, policy: saved, features: (previous.features || []).map((feature) => ({
        ...feature, allowed: (saved.allowed_features || []).includes(feature.id),
      }))};
      if (privateDrafts[contactId] === draft) delete privateDrafts[contactId];
      else if (privateDrafts[contactId]) privateDrafts[contactId].policy.revision = saved.revision || "";
    } catch (error) { reportError(error); }
    finally {
      saves.delete(contactId);
      if (button.isConnected) {
        button.disabled = false;
        button.removeAttribute("aria-busy");
        button.textContent = "保存私聊规则";
      }
      if (sameLogin() && state.selectedContact === contactId && state.privatePolicies === policies) renderContactInspector();
    }
  }

  return {
    clearPendingGroupMemberLoading,
    invalidateChatManagementContext,
    hasChatDrafts: () => Object.keys(groupDrafts).length > 0 || Object.keys(privateDrafts).length > 0,
    isPrivatePolicySaving: () => privatePolicySaves.size > 0,
    loadContacts,
    loadGroups,
    renderContacts,
    renderGroupInspector,
    renderGroups,
    selectChatManagementTab,
    selectContact,
    selectGroup,
    syncGroupPolicyPolling,
    updateChatManagementAccount,
  };
};
