/* Shared by the account-scoped plugin pages inside the manager. */
"use strict";
window.workspace = (() => {
  const $ = id => document.getElementById(id);
  const dirty = new Set();
  let token = "", session = "", pending = 0;
  const publish = () => {
    if (session) parent.postMessage({channel:"astrbot-plugin-page", kind:"editor-state",
      session, dirty:dirty.size > 0, busy:pending > 0}, location.origin);
  };
  addEventListener("message", e => {
    if (e.source !== parent || e.origin !== location.origin || e.data?.channel !== "astrbot-plugin-page" ||
        e.data.kind !== "editor-context") return;
    session = e.data.session;
    publish();
  });
  document.addEventListener("input", e => {
    const root = e.target.closest("[data-draft]");
    if (root) { dirty.add(root.id); publish(); }
  });
  function saved(id) { dirty.delete(id); publish(); }
  function status(text, error = false) {
    $("status").textContent = text || "";
    $("status").classList.toggle("error", error);
  }
  function node(tag, text, className = "") {
    const item = document.createElement(tag);
    item.className = className;
    if (text != null) item.textContent = text;
    return item;
  }
  function button(text, fn, cls = "") {
    const b = node("button", text, cls);
    b.type = "button";
    b.onclick = fn;
    return b;
  }
  function row(title, detail, ...actions) {
    const box = node("div", null, "row"), main = node("div", null, "grow");
    main.append(node("strong", title), node("small", detail));
    box.append(main, ...actions);
    return box;
  }
  function list(id, items, empty, create) {
    $(id).replaceChildren(...(items.length ? items.map(create) : [node("p", empty, "empty")]));
  }
  function options(id, pairs, selected = $(id).value) {
    $(id).replaceChildren(...pairs.map(([value, label]) => new Option(label, value, false, value === selected)));
  }
  function invalidate() {
    token = "";
    document.querySelector("main")?.replaceChildren(node("p","微信登录状态已变化，请重新打开此页。","empty"));
    dirty.clear();
    publish();
  }
  async function request(action = "overview", fields = {}) {
    const api = window.AstrBotPluginPage;
    const result = action === "overview" ? await api.apiGet("overview") : await api.apiPost("manage", {...fields, action, token});
    if (!result?.token || (token && token !== result.token)) {
      invalidate();
      throw new Error("请重新打开此页。");
    }
    token = result.token;
    return result;
  }
  async function run(fn, message = "") {
    if (pending) return;
    pending++;
    publish();
    status("正在处理…");
    const root = document.querySelector("main");
    root.inert = true;
    try {
      const text = await fn();
      status(typeof text === "string" ? text : message);
    } catch (err) {
      status(err?.message || "连接暂时不可用，请重新读取。", true);
    } finally {
      root.inert = false;
      pending--;
      publish();
    }
  }
  return {$, run, request, saved, dirty, status, node, button, row, list, options, invalidate, token:()=>token};
})();
