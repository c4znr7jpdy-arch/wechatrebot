/* Chat actions are scoped to one confirmed login and its selected conversation. */
window.createSocialChat = function(helpers) {
  "use strict";
  const {$, state, api, toast, escapeHtml: esc, icon, selectConversation, closeSenderProfileCard,
    setHistoryInspectorOpen, loadConversations, renderConversations} = helpers;
  const roles = {owner:"群主", admin:"管理员", member:"普通成员", unknown:"身份待确认"};
  const settings = new Map();
  const roomCache = new Map();
  const invitations = new Set();
  const busy = new Set();
  let generation = 0;
  let dialog;
  let expanded = false;
  const context = () => ({account_id: state.historyAccount, room_wxid: state.selectedConversation?.conversation_id, generation});
  const valid = c => !!c.account_id && c.account_id === state.historyAccount && c.generation === generation;
  const inRoom = c => valid(c) && state.activePage === "history" && state.selectedConversation?.conversation_id === c.room_wxid;
  const note = error => error?.product?.message || error?.message || "操作未完成。";

  async function command(c, action, fields = {}) {
    if (!valid(c)) throw new Error("微信账号已经变化，请重新打开。");
    const payload = {account_id:c.account_id,...fields};
    if (c.room_wxid) payload.room_wxid = c.room_wxid;
    const data = await api("social_action",action,payload);
    if (!valid(c) || data?.requires_login || data?.account_changed ||
        (data?.account_id && data.account_id !== c.account_id) ||
        (data?.room_wxid && c.room_wxid && data.room_wxid !== c.room_wxid)) {
      throw new Error("微信账号或群聊已变化，请重新读取。");
    }
    if (!data || data.ok === false) throw new Error(data?.error?.message || data?.error || "操作未完成。");
    return data;
  }

  async function room(c,force = false) {
    const previous = roomCache.get(c.room_wxid);
    if (previous?.pending) return previous.pending;
    if (!force && previous?.expires > Date.now()) return previous.value;
    const entry = {};
    entry.pending = command(c,"room").then(data=>{
      if (valid(c)) {
        entry.expires = Date.now()+30000;
        entry.value = data;
      }
      return data;
    }).finally(()=>{ entry.pending = null; });
    roomCache.set(c.room_wxid,entry);
    if (roomCache.size > 24) roomCache.delete(roomCache.keys().next().value);
    return entry.pending;
  }

  function editor(c,title,body,confirm,submit) {
    if (!inRoom(c)) return;
    closeSenderProfileCard();
    if (!dialog) {
      dialog = document.createElement("dialog");
      dialog.className = "social-editor";
      dialog.setAttribute("aria-labelledby","socialTitle");
      document.body.append(dialog);
    }
    if (dialog.open) return;
    dialog.innerHTML = `<form>
      <h2 id="socialTitle">${esc(title)}</h2>
      <small>当前群聊：${esc(state.selectedConversation.display_name || c.room_wxid)}</small>
      ${body}
      <p class="social-error" role="alert"></p>
      <footer><button type="button" class="button secondary">取消</button>
       <button type="submit" class="button primary">${esc(confirm)}</button></footer></form>`;
    const form = $("form",dialog);
    const cancel = $("[type=button]",form);
    const primary = $("[type=submit]",form);
    cancel.onclick = () => dialog.close();
    dialog.oncancel = e => {if (primary.disabled) e.preventDefault();};
    form.onsubmit = async e => {
      e.preventDefault();
      if (!inRoom(c) || primary.disabled) return;
      primary.disabled = cancel.disabled = true;
      try {
        await submit(form.elements);
        if (form.isConnected) dialog.close();
      } catch (error) {
        if (form.isConnected) $(".social-error",form).textContent = note(error);
      } finally {
        primary.disabled = cancel.disabled = false;
      }
    };
    dialog.showModal();
    $("textarea,input",form)?.focus();
    return form;
  }

  function add(c,wxid,label) {
    const key = `${c.account_id}:${wxid}`;
    if (invitations.has(key)) return toast("已发送好友申请，请等待验证。");
    const form = editor(c,"添加好友",`<h3>${esc(label)}</h3>
      <label>验证消息（选填）<textarea name="verification" rows="3" placeholder="向对方介绍自己…"></textarea></label>
      <label>朋友权限<select name="permission"><option value="0">聊天、朋友圈、微信运动等</option><option value="1">仅聊天</option></select></label>
      <div class="social-privacy">
        <label><input type="checkbox" name="hide"> 不让对方看我的朋友圈</label>
        <label><input type="checkbox" name="ignore"> 不看对方的朋友圈</label>
      </div>`,"发送申请",async fields=>{
        const hide = fields.hide.checked;
        const ignore = fields.ignore.checked;
        const payload = {member_wxid:wxid, verify_msg:fields.verification.value.trim(), moments_permission:Number(fields.permission.value)};
        if (!payload.moments_permission && (hide || ignore)) payload.moments_state = hide && ignore ? 3 : hide ? 0 : 1;
        const data = await command(c,"add",payload);
        invitations.add(key);
        roomCache.delete(c.room_wxid);
        toast(data.message || (data.pending ? "申请已提交，结果待核实。" : "已发送好友申请，请等待验证。"));
      });
    if (!form) return;
    form.elements.permission.onchange = () => {
      const only = form.elements.permission.value === "1";
      $(".social-privacy",form).hidden = only;
      if (only) form.elements.hide.checked = form.elements.ignore.checked = false;
    };
  }

  async function openPrivate(c,wxid,label) {
    if (!inRoom(c)) return;
    const existing = state.conversations.find(item=>item.type === "private" && item.conversation_id === wxid);
    if (existing && !$("#historyComposerInput")?.value.trim()) {
      closeSenderProfileCard();
      setHistoryInspectorOpen(false);
      await selectConversation(wxid);
      if (valid(c) && state.selectedConversation?.conversation_id === wxid) $("#historyComposerInput")?.focus();
      return;
    }
    // A friend may not yet have an archived private conversation. Never
    // redirect the group's current composer or its unsent draft to the friend.
    editor(c,`发消息给${label}`,`<label>私聊消息<textarea name="content" rows="4" required placeholder="仅发送给该好友…"></textarea></label>`,"发送",async fields=>{
      const text = fields.content.value.trim();
      if (!text) throw new Error("请输入消息内容。");
      const sent = await api("send_chat_message",wxid,{kind:"text",text},c.account_id);
      if (!valid(c) || sent?.account_changed || sent?.requires_login || sent?.sent === false) throw new Error("未能发送，请检查微信连接。");
      toast("私聊消息已发送。");
      void loadConversations({silent:true,forceRefresh:true});
    });
  }

  function memberAction(wxid,label) {
    const c = context();
    if (!wxid || wxid === c.account_id || wxid === "bot" || !c.account_id || state.selectedConversation?.type !== "group") return null;
    let friend;
    const result = {
      label:"正在确认好友关系…", icon:"i-user-card",
      async onSelect() {
        try {
          const data = await room(c,true);
          if (!inRoom(c)) return;
          const member = data.members?.find(m=>m.wxid===wxid);
          if (typeof member?.is_friend !== "boolean") throw new Error("暂时无法确认好友关系，请稍后重试。");
          if (member.is_friend) await openPrivate(c,wxid,label);
          else add(c,wxid,label);
        } catch(error) { if (inRoom(c)) toast(note(error),"error"); }
      },
      bind(button) {
        const span = $("span",button);
        if (!span) return;
        void room(c).then(data=>{
          if (!inRoom(c) || !button.isConnected) return;
          friend = data.members?.find(m=>m.wxid===wxid)?.is_friend;
          span.textContent = friend === true ? "发消息" : friend === false
            ? (invitations.has(`${c.account_id}:${wxid}`) ? "好友申请已发送" : "添加好友") : "重新确认好友关系";
        }).catch(()=>{ if (button.isConnected) span.textContent = "重新确认好友关系"; });
      },
    };
    return result;
  }

  function attachProfile(card,wxid,label) {
    const action = memberAction(wxid,label);
    if (!action) return;
    const target = $(".sender-card-actions",card);
    target.insertAdjacentHTML("afterbegin",`<button type="button" class="sender-card-action" data-social-profile>${icon("i-user-card")}<span>${esc(action.label)}</span></button>`);
    const b = $("[data-social-profile]",card);
    b.onclick = action.onSelect;
    action.bind(b);
  }

  function roleDialog(c,action) {
    const rename = action === "rename";
    const title = rename ? "修改群名称" : "发布群公告";
    editor(c,title,`<label>${rename ? "新群名称" : "群公告内容"}<textarea name="content" rows="${rename ? 2 : 6}" required>${rename ? esc(state.selectedConversation?.display_name || "") : ""}</textarea></label>`,
      rename ? "确认修改" : "发布",async fields=>{
        const content = fields.content.value.trim();
        if (!content) throw new Error("内容不能为空。");
        await command(c,action,{content});
        roomCache.delete(c.room_wxid);
        toast(rename ? "群名称修改已提交。" : "群公告已提交。");
        if (rename) void loadConversations({silent:true,forceRefresh:true,refreshGroups:true});
      });
  }

  async function showRoom(force = false) {
    const c = context();
    const host = $("#socialRoom");
    if (!host || !inRoom(c) || state.selectedConversation?.type !== "group") return;
    if (!force && host.dataset.room === c.room_wxid && host.childElementCount) return;
    host.dataset.room = c.room_wxid;
    host.innerHTML = `<div class="drawer-section-head"><span>机器人身份</span><button type="button" class="drawer-inline-link">重新读取</button></div>
      <div class="social-role" role="status">正在读取身份…</div>`;
    const role = $(".social-role",host);
    const refresh = $("button",host);
    refresh.disabled = true;
    refresh.onclick = () => { void showRoom(true); };
    try {
      const data = await room(c,force);
      if (!role.isConnected || !inRoom(c)) return;
      role.textContent = roles[data.role] || roles.unknown;
      if (["owner","admin"].includes(data.role)) {
        for (const [key, title] of [["rename","改群名"],["notice","群公告"]]) {
          const b = document.createElement("button");
          b.type = "button";
          b.className = "drawer-inline-link";
          b.textContent = title;
          b.dataset.social = key;
          b.onclick = () => roleDialog(c,key);
          role.append(b);
        }
      }
    } catch(error) {
      if (role.isConnected && inRoom(c)) role.textContent = `身份待确认 · ${note(error)}`;
    } finally {
      refresh.disabled = false;
    }
  }

  function sessionActions(item) {
    const c = {...context(),room_wxid:""};
    const user_id = item.conversation_id;
    const flags = settings.get(user_id) || {};
    return ["pin","fold"].map(action=>{
      const enabled = !flags[action];
      const label = action === "pin" ? (enabled?"置顶聊天":"取消置顶") : (enabled?"折叠聊天":"展开聊天");
      return {label,icon: action === "pin" ? "i-upload" : "i-archive", onSelect:async()=>{
        const key = `${action}:${user_id}`;
        if (!valid(c) || busy.has(key)) return;
        busy.add(key);
        try {
          await command(c,action,{user_id,enabled});
          settings.set(user_id,{...settings.get(user_id),[action]:enabled});
          renderConversations();
          toast(`${label}请求已受理。`);
        } catch(error) {if (valid(c)) toast(note(error),"error");}
        finally {busy.delete(key);}
      }};
    });
  }

  function order(items) {
    const sorted = items.slice().sort((a,b)=>Number(!!settings.get(b.conversation_id)?.pin)-Number(!!settings.get(a.conversation_id)?.pin));
    const folded = sorted.filter(x=>settings.get(x.conversation_id)?.fold);
    return {normal:sorted.filter(x=>!settings.get(x.conversation_id)?.fold),folded,expanded};
  }

  return {
    memberAction, sessionActions, showRoom, order, attachProfile,
    toggleFolded() { expanded=!expanded;renderConversations(); },
    reset() {
      generation++;
      if (dialog?.open) dialog.close();
      settings.clear();busy.clear();roomCache.clear();invitations.clear();expanded=false;
    },
  };
};
