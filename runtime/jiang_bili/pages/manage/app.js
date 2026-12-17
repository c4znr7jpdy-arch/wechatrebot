"use strict";
const { $, run, request, dirty, saved, options, button, row, list, node } = workspace;
const scopes = {video:"仅视频",article:"视频与专栏",all:"全部动态"};
const directory = {group: new Map(), friend: new Map()};
let current, view = "all";
const kind = id => id.endsWith("@chatroom") ? "group" : "friend";
const kindName = id => kind(id) === "group" ? "群聊" : "好友";
const targetName = id => directory[kind(id)].get(id) || id;
const who = person => {
  if (person.source === "panel") return "管理页添加";
  if (person.source === "legacy") return "历史订阅（未记录发起人）";
  const name = person.display || person.sender;
  return name + (person.source === "ai" ? "（AI 工具）" : "");
};
function showForm(open) {
  $("new").hidden = !open;
  $("open-add").textContent = open ? "收起表单" : "新增订阅";
  $("open-add").setAttribute("aria-expanded", String(open));
}
function relation(sub) {
  const act = action => run(async () => {
    render(await request(action, {uid:sub.uid,target:sub.target}));
  });
  const box = node("div", null, "row");
  if (sub.avatar && view !== "author") {
    const img = node("img", null, "avatar");
    img.referrerPolicy = "no-referrer"; img.alt = ""; img.loading = "lazy";
    img.onerror = () => img.remove();
    img.src = sub.avatar;
    box.append(img);
  }
  const body = node("div", null, "grow");
  const byAuthor = view === "author";
  const title = byAuthor ? kindName(sub.target) + " · " + targetName(sub.target) : sub.name;
  body.append(node("strong", title), node("small", [
    byAuthor ? (targetName(sub.target) !== sub.target ? sub.target : "") : "UID " + sub.uid,
    scopes[sub.scope], sub.ai ? "AI 看点" : "",
    current.errors.includes(sub.uid) ? "最近拉取失败" : ""
  ].filter(Boolean).join(" · ")));
  const people = sub.requesters || [];
  const counts = new Map();
  for (const p of people) counts.set(p.display, (counts.get(p.display) || 0) + 1);
  const names = people.map(p => p.sender && counts.get(p.display) > 1
    ? who(p) + "（" + p.sender + "）" : who(p)).join("、") || "历史订阅（未记录发起人）";
  const members = node("div", "订阅人 · " + names, "people");
  members.title = people.map(p => [who(p), p.sender].filter(Boolean).join(" · ")).join("\n");
  body.append(members);
  const actions = node("div", null, "controls");
  actions.append(button(sub.paused ? "恢复" : "暂停", () => act(sub.paused ? "resume" : "pause")),
    button("删除", () => {
      if (confirm("删除「" + targetName(sub.target) + "」中所有人对「" + sub.name +
          "」（UID " + sub.uid + "）的订阅？其他会话不受影响。")) act("delete");
    }, "danger"));
  box.append(body, node("span", sub.paused ? "已暂停" : "已启用", sub.paused ? "badge paused" : "badge live"), actions);
  return box;
}
function bucket(items) {
  const box = node("div", null, "bucket"), heading = node("header");
  const first = items[0], byAuthor = view === "author";
  const title = byAuthor ? first.name : targetName(first.target);
  const id = byAuthor ? "UID " + first.uid : title === first.target ? "" : first.target;
  const name = node("div", null, "grow");
  name.append(node("strong", title));
  if (id) name.append(node("small", id));
  heading.append(node("span", byAuthor ? "UP 主" : kindName(first.target),
                       byAuthor ? "badge" : "badge " + kind(first.target)), name,
                 node("small", items.length + (byAuthor ? " 个会话" : " 位 UP 主")));
  box.append(heading, ...items.map(relation));
  return box;
}
function renderRows() {
  if (!current) return;
  const query = $("search").value.trim().toLowerCase();
  const groups = new Map();
  let count = 0;
  for (const sub of current.rows) {
    if (!["all", "author", kind(sub.target)].includes(view)) continue;
    const key = view === "author" ? sub.uid : sub.target;
    const words = [sub.name, sub.uid, sub.target, targetName(sub.target),
      ...(sub.requesters || []).flatMap(p => [who(p), p.sender])];
    if (!words.join(" ").toLowerCase().includes(query)) continue;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(sub);
    count++;
  }
  $("matches").textContent = count + " 条订阅关系";
  list("rows", [...groups.values()], current.rows.length ? "没有符合条件的订阅。" : "还没有订阅。可在群里发送「B站订阅12345」，或在上方添加。", bucket);
}
function render(data) {
  if (!current && !dirty.has("new")) showForm(!data.rows.length);
  current = data;
  $("auth").textContent = data.has_login ? "已保存，点击检查有效性" : "未登录";
  if (!dirty.has("settings")) {
    $("minutes").value = data.options.minutes;
    $("quiet").value = data.options.quiet;
  }
  for (const type of ["group", "friend"]) {
    $(type + "s-count").textContent = new Set(data.rows.filter(s => kind(s.target) === type).map(s => s.target)).size;
  }
  $("authors-count").textContent = new Set(data.rows.map(s => s.uid)).size;
  $("active-count").textContent = data.rows.filter(s => !s.paused).length + " / " + data.rows.length;
  renderRows();
  const labels = {sent:"已发送",unknown:"回执待核查",retry:"待发送",canceled:"已取消",skipped:"已跳过"};
  list("history", data.history, "还没有投递记录。", job => row(job.title, [
    kindName(job.target), targetName(job.target), "UID " + job.uid,
    new Date(job.updated * 1000).toLocaleString("zh-CN"), labels[job.state]
  ].join(" · ")));
}
function targets() {
  const items = [...directory[$("kind").value]];
  const counts = new Map();
  for (const [, name] of items) counts.set(name, (counts.get(name) || 0) + 1);
  options("target", [["", "请选择会话"], ...items.map(([id,name]) =>
    [id, counts.get(name) > 1 ? name + " · " + id : name])]);
}
$("open-add").onclick = () => showForm($("new").hidden);
$("kind").onchange = targets;
$("search").oninput = renderRows;
$("views").onclick = event => {
  const selected = event.target.closest("[data-view]");
  if (!selected) return;
  view = selected.dataset.view;
  for (const tab of $("views").children) tab.setAttribute("aria-pressed", String(tab === selected));
  renderRows();
};
$("refresh").onclick = () => run(async () => {
  const data = await request();
  const types = ["group", "friend"];
  const results = await Promise.allSettled(types.map(type => request("contacts", {groups:type === "group"})));
  if (!$("rows")) return;
  const missing = [];
  results.forEach((result, i) => {
    if (result.status === "rejected") missing.push(i ? "好友" : "群聊");
    directory[types[i]] = new Map(Object.entries(result.value?.contacts || {}));
  });
  $("contact-note").hidden = !missing.length;
  $("contact-note").textContent = missing.join("和") + "名称暂时不可用，已显示会话 ID。请重新读取。";
  targets();
  render(data);
});
$("uid").oninput = () => { $("preview").textContent = ""; };
$("test").onclick = () => run(async () => {
  if (!$("uid").value.trim()) throw new Error("请填写 UP 主的 UID 或个人主页链接。");
  const data = await request("test",{uid:$("uid").value});
  $("preview").textContent = [data.name,...data.preview].join(" · ");
  return "测试完成，未发送消息。";
});
$("add").onclick = () => run(async () => {
  if (!$("uid").value.trim()) throw new Error("请填写 UP 主的 UID 或个人主页链接。");
  if (!$("target").value) throw new Error("请先选择群聊或好友。");
  const data = await request("add",{uid:$("uid").value, target:$("target").value, scope:$("scope").value, ai:$("ai").checked});
  $("search").value = "";
  view = "all";
  for (const tab of $("views").children) tab.setAttribute("aria-pressed", String(tab.dataset.view === view));
  render(data);
  saved("new");
  showForm(false);
}, "已保存。");
$("save").onclick = () => run(async () => {
  const data = await request("settings",{minutes:$("minutes").value, quiet:$("quiet").value});
  saved("settings"); render(data);
}, "设置已保存。");
$("check").onclick = () => run(async () => (await request("login")).valid ? "登录有效。" : "请重新扫码。");
for (const [id, action] of [["bind","cookie"],["logout","logout"]]) {
  $(id).onclick = () => run(async () => {
    const data = await request(action, action === "cookie" ? {cookie:$("cookie").value} : {});
    $("cookie").value = ""; saved("login"); render(data);
  }, "登录状态已更新。");
}
$("refresh").click();
