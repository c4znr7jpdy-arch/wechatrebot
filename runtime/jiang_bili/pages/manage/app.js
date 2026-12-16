"use strict";
const { $, run, request, dirty, saved, options, button, row, list, node } = workspace;
const scopes = {video:"仅视频",article:"视频与专栏",all:"全部动态"};
function render(data) {
  $("auth").textContent = data.has_login ? "已保存，点击检查有效性" : "未登录";
  if (!dirty.has("settings")) {
    $("minutes").value = data.options.minutes;
    $("quiet").value = data.options.quiet;
  }
  list("rows", data.rows, "还没有订阅。先输入一位 UP 主的 UID。", sub => {
    const act = action => run(async () => render(await request(action, {uid:sub.uid,target:sub.target})));
    const box = row(sub.name + " · " + sub.uid, [sub.target, scopes[sub.scope], sub.ai ? "AI 看点" : "",
      sub.paused ? "已暂停" : "正在订阅", data.errors.includes(sub.uid) ? "拉取失败" : ""].filter(Boolean).join(" · "),
      button(sub.paused ? "恢复" : "暂停", () => act(sub.paused ? "resume" : "pause")),
      button("删除", () => { if (confirm("删除该会话的订阅？")) act("delete"); }, "danger"));
    if (sub.avatar) {
      const img = node("img", null, "avatar");
      img.referrerPolicy = "no-referrer"; img.alt = ""; img.src = sub.avatar;
      img.onerror = () => img.remove();
      box.prepend(img);
    }
    return box;
  });
  const labels = {sent:"已发送",unknown:"回执待核查",retry:"待发送",canceled:"已取消",skipped:"已跳过"};
  list("history", data.history, "还没有投递记录。", job => row(job.title, job.target + " · " +
    new Date(job.updated * 1000).toLocaleString("zh-CN") + " · " + labels[job.state]));
}
async function targets() {
  options("target", [["", "读取会话中…"]]);
  const data = await request("contacts",{groups:$("kind").value === "group"});
  options("target", [["", "请选择会话"], ...Object.entries(data.contacts)]);
}
$("kind").onchange = () => run(targets);
$("refresh").onclick = () => run(async () => {render(await request()); await targets();});
$("test").onclick = () => run(async () => {
  const data = await request("test",{uid:$("uid").value});
  $("preview").textContent = [data.name,...data.preview].join(" · ");
  return "测试完成，未发送消息。";
});
$("add").onclick = () => run(async () => {
  if (!$("target").value) throw new Error("请先选择群聊或好友。");
  render(await request("add",{uid:$("uid").value, target:$("target").value, scope:$("scope").value, ai:$("ai").checked}));
  saved("new");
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
