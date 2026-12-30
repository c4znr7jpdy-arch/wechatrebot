/* Conversation template selection uses the existing core profile API. */
window.createChatProfiles = function (helpers) {
  "use strict";
  const {api, escapeHtml: esc, confirmAction, openCoreTemplates, state} = helpers;
  const request = (method, endpoint, payload) => api("request_robot_core", method, endpoint, payload);
  const privateOrigin = (id) => /:FriendMessage:|:PrivateMessage:/.test(id);

  let cache = new Map();
  window.addEventListener("chat-profiles-changed", () => { cache = new Map(); });

  function readProfiles(account) {
    const stored = cache.get(account);
    if (stored && (stored.pending || Date.now() - stored.at < 30000)) return stored.promise;
    const entry = {at: Date.now(), pending: true};
    entry.promise = Promise.all([
      request("GET", "profiles"), request("GET", "chats"), request("GET", "chat_status").catch(() => null),
    ]).then((result) => { entry.pending = false; return result; }).catch((error) => {
      if (cache.get(account) === entry) cache.delete(account);
      throw error;
    });
    cache.set(account, entry);
    return entry.promise;
  }

  function bindingKey(id, kind, profiles, chats) {
    const bindings = profiles.bindings || {};
    const candidates = [...new Set([...Object.keys(bindings), ...(chats || []).map((chat) => chat.chat_id)])]
      .filter((key) => key.split(":").at(-1) === id && (kind === "private" ? privateOrigin(key) : !privateOrigin(key)));
    if (kind === "group" && Object.hasOwn(bindings, id)) return id;
    // Private origins cannot safely be invented from a contact ID.
    if (candidates.length > 1) throw new Error("存在多个聊天来源，请先确认当前机器人连接。");
    return candidates[0] || (kind === "group" ? id : "");
  }

  function templateChoices(profiles, binding) {
    const templates = profiles.templates || [];
    const missing = Boolean(binding && !templates.some((template) => template.id === binding));
    return {missing, markup: `<option value="">全局默认</option>${templates.map((template) => `<option value="${esc(template.id)}" ${template.id === binding ? "selected" : ""}>${esc(template.name)}</option>`).join("")}${missing ? `<option value="${esc(binding)}" selected>原配置方案暂不可用</option>` : ""}<option value="__manage_templates__">管理配置模板…</option>`};
  }

  async function mount(container, id, kind, account, options = {}) {
    if (!container || !account) return;
    const current = typeof options.isCurrent === "function"
      ? () => container.isConnected && Boolean(options.isCurrent())
      : () => container.isConnected && account === (kind === "group" ? state.groupAccount : state.contactAccount)
        && id === (kind === "group" ? state.selectedGroup : state.selectedContact);
    container.innerHTML = '<p class="subtle" role="status">正在读取配置方案…</p>';
    try {
      const [profiles, chats, statuses] = await readProfiles(account);
      const service = helpers.readService ? await helpers.readService().catch(() => null) : null;
      if (service?.account_id && service.account_id !== account) throw new Error("微信登录已变化，请重新打开此聊天。");
      if (!current()) return;
      const origin = service?.platform ? service.platform + (kind === "private" ? ":FriendMessage:" : ":GroupMessage:") + id : "";
      const key = bindingKey(id, kind, profiles, chats) || origin;
      const saved = profiles.bindings?.[key] || "";
      const choices = templateChoices(profiles, saved);
      const missing = choices.missing;
      const status = (statuses || []).find((item) => item.chat_id === key);
      const decision = status?.last_decision;
      container.innerHTML = `<div class="chat-profile-row"><div class="chat-profile-meta"><span class="chat-profile-label">对话配置方案</span><p class="chat-profile-note" role="status">${!key ? "此联系人尚无对话记录，使用全局默认；产生消息后可绑定模板。" : missing ? "保留原绑定，请恢复连接后重新读取。" : "绑定专属人设、模式与知识库，切换时确认应用。"}</p><p class="chat-decision">最近决策：${decision ? `${decision.should_reply ? "回复" : "不回复"} · ${esc(decision.summary || "暂无说明")}` : "暂无可用记录"}</p></div><div class="chat-profile-controls"><label class="chat-profile-field"><span class="visually-hidden">配置方案</span><select aria-label="配置方案" ${!key || missing ? "disabled" : ""}>${choices.markup}</select></label><button type="button" class="policy-mini-btn chat-manage-templates">管理模板</button></div></div>`;
      container.querySelector(".chat-manage-templates")?.addEventListener("click", () => { void openCoreTemplates(); });
      const select = container.querySelector("select");
      let reapply = null;
      const markModes = () => {
        if (!service?.modes) return;
        const scoped = service.modes.bindings[origin] || "";
        for (const option of select.options) {
          if (option.value === "__manage_templates__") continue;
          const config = service.modes.profiles[option.value] || service.modes.profiles[""];
          const libraries = (config?.libraries || []).map(key => service.rows?.find(r => r.id === key)?.name || "资料不可用");
          option.textContent += (config?.mode === "service" ? " · 专业客服" : " · 日常聊天")
            + (libraries.length ? " · " + libraries.join("、") : "");
        }
        reapply?.remove();
        if (scoped !== select.value && (service.modes.profiles[select.value] || service.modes.profiles[scoped])) {
          const warning = document.createElement("p");
          warning.className = "chat-profile-note";
          warning.textContent = "此为旧模板绑定。请为当前微信重新应用方案，才会使用该模板的知识库。";
          const repair = document.createElement("button");
          repair.className = "row-action"; repair.type = "button"; repair.textContent = "为当前微信应用此方案";
          repair.onclick = () => { if (!select.disabled) applyBinding(true); };
          warning.append(repair);
          reapply = warning;
          container.append(warning);
        }
      };
      markModes();
      const note = container.querySelector('[role="status"]');
      let binding = saved;
      let blocked = !key || missing;
      let readbackPending = false;
      const retry = document.createElement("button");
      retry.type = "button"; retry.className = "row-action"; retry.textContent = "重新读取方案";
      retry.addEventListener("click", () => verifyBinding(binding));
      async function verifyBinding(expected) {
        if (!current()) return;
        readbackPending = true; select.disabled = true; retry.disabled = true;
        try {
          const verified = await request("GET", "profiles");
          if (service?.modes) {
            const refreshed = await helpers.readService();
            if (refreshed.token !== service.token || refreshed.account_id !== account) throw new Error("微信登录已变化。");
            service.modes = refreshed.modes;
          }
          if (!current()) return;
          binding = verified.bindings?.[key] || "";
          const choices = templateChoices(verified, binding);
          blocked = choices.missing;
          select.innerHTML = choices.markup; select.value = binding; markModes();
          readbackPending = false; retry.remove();
          note.textContent = choices.missing ? "操作已提交；当前绑定的配置方案暂不可用，请恢复方案后重新读取规则。"
            : service?.modes && (service.modes.bindings[origin] || "") !== binding
              ? "聊天方案和客服绑定不一致，请重新核对当前微信的方案。"
            : binding === expected ? "配置方案已应用并回读确认。"
            : "操作已提交；重新读取的当前方案与所选方案不同，已显示当前结果，请核对其他窗口的修改。";
        } catch (_error) {
          if (current()) {
            note.textContent = "配置方案已提交，后续读取暂未完成。请重新读取方案核对，无需重复应用。";
            note.append(" ", retry);
          }
        } finally {
          cache.delete(account);
          if (current()) { select.disabled = blocked || readbackPending; retry.disabled = false; }
        }
      }
      function applyBinding(repair = false) {
        const next = select.value;
        select.value = binding;
        if (next === "__manage_templates__") { void openCoreTemplates(); return; }
        if ((!repair && next === binding) || !current()) return;
        confirmAction({title: "应用配置方案？", message: "只更新此聊天的对话参数方案，群聊或私聊的开关、功能权限和定时规则保持原样。", confirmText: "应用方案", intent: "primary", onConfirm: async () => {
          if (!current()) throw new Error("聊天或微信账号已变化，请重新选择。");
          select.disabled = true;
          try {
            const latest = await request("GET", "profiles");
            if (!current()) throw new Error("聊天或微信账号已变化，请重新选择。");
            if ((latest.bindings?.[key] || "") !== binding) throw new Error("配置方案已被其他窗口修改，请重新选择聊天后重试。");
            if (service?.modes) {
              const priorScoped = service.modes.bindings[origin] || "";
              const changed = await request("POST","service",{action:"bind",target:id,account_id:account,
                template:next,revision:service.modes.revision,token:service.token});
              service.modes = changed.modes;
              try {
                if (!current()) throw new Error("微信登录已变化，请重新读取。");
                if (!repair) await request("POST", "bindings/set", {chat_id: key, template_id: next});
              } catch (error) {
                const reverted = await request("POST","service",{action:"bind",target:id,account_id:account,
                  template:priorScoped,revision:service.modes.revision,token:service.token});
                service.modes = reverted.modes;
                throw error;
              }
            } else {
              await request("POST", "bindings/set", {chat_id: key, template_id: next});
            }
            window.dispatchEvent(new Event("chat-profiles-changed"));
            if (!current()) return;
            binding = next; select.value = binding;
            await verifyBinding(next);
          } catch (error) {
            cache.delete(account);
            if (current()) note.textContent = error.message || "应用失败，请重新读取后核对。";
            throw error;
          } finally { if (current()) select.disabled = blocked || readbackPending; }
        }});
      }
      select.addEventListener("change", () => applyBinding());
    } catch (error) {
      if (!current()) return;
      container.innerHTML = `<p class="subtle" role="status">配置方案暂不可用：${esc(error.message || "请连接机器人后重试")}。聊天规则仍可编辑。</p>`;
    }
  }

  return {mount, invalidate() { cache = new Map(); }};
};
