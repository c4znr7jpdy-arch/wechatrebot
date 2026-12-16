"use strict";
const { $, run, request, saved, dirty, options, button, row, list, node } = workspace;
const states = {active:"待执行",paused:"已暂停",unknown:"回执待核查",done:"已完成"};
const repeats = {once:"单次",daily:"每日",workday:"周一至周五",weekly:"每周"};
const local = seconds => new Date((seconds + 28800) * 1000).toISOString().slice(0,16);
const token = () => crypto.randomUUID();
let nonce = token(), currentData;
const fields = ["enabled","personal","groups","user_cap","group_cap","daily","quiet","polish"];
const identity = r => ({chat:r.chat,creator:r.creator,id:r.id});
function tab(name) {
  document.querySelectorAll("[data-view]").forEach(btn => {
    const show = name === btn.dataset.view;
    btn.setAttribute("aria-pressed",show);
    $(btn.dataset.view).hidden = !show;
  });
}
document.querySelectorAll("[data-view]").forEach(btn => btn.onclick = () => tab(btn.dataset.view));
tab("tasks");
function secret(r, title, detail, ...actions) {
  const section = node("details"), summary = node("summary",title);
  summary.append(node("small",detail));
  section.append(summary,node("pre",r.text));
  const controls = node("div",null,"controls");
  controls.append(...actions);
  section.append(controls);
  return section;
}
function change(action, data, message = "已更新。") {
  return run(async () => {render(await request(action,{...data,keyword:$("keyword").value,chat_filter:$("chat").value}));},message);
}
function render(data) {
  currentData = data;
  if (!dirty.has("preferences")) fields.forEach(key => {
    const input = $(key);
    if (input.type === "checkbox") input.checked = data.rules[key];
    else input.value = data.rules[key];
  });
  list("agenda",data.tasks,"暂无提醒。在聊天中说“半小时后提醒我发文件”即可创建。",r => {
    const actions = [];
    if (["active","paused"].includes(r.state)) actions.push(button(r.state === "paused" ? "恢复" : "暂停",
      () => change(r.state === "paused" ? "resume" : "pause",identity(r))));
    const edit = button("修改或改期", () => {
      const box = node("div",null,"grid"), when = node("input"), text = node("textarea");
      when.type = "datetime-local"; when.value = local(r.scheduled); text.value = r.text;
      when.setAttribute("aria-label","新的北京时间"); text.setAttribute("aria-label","提醒原文");
      box.append(when,text,button("保存", () => change("edit",{...identity(r),when:when.value,text:text.value}),"primary"));
      edit.replaceWith(box);
    });
    actions.push(edit,button("删除", () => {if(confirm("删除这条提醒？")) change("delete",identity(r));},"danger"));
    return secret(r, "#" + r.id + " · " + states[r.state] + " · " + local(r.ready).replace("T"," ") + " · " + repeats[r.repeat],
      "创建人 " + r.creator + " · 目标 " + r.target + (r.reason ? " · " + r.reason : ""), ...actions);
  });
  list("notebook",data.notes,"没有匹配的备忘。",r => {
    const action = (op,text) => change("note",{...identity(r),op,text});
    const section = secret(r, (r.pinned ? "已置顶 · " : "") + "#" + r.id + " · " + r.creator,
      r.chat + " · " + local(r.updated).replace("T"," "),
      button(r.pinned ? "取消置顶" : "置顶", () => action(r.pinned ? "unpin" : "pin")),
      button("编辑", () => {const text = prompt("修改备忘",r.text); if (text) action("edit",text);}),
      button("删除", () => {if (confirm("删除这条备忘？")) action("delete");},"danger"));
    const check = node("input");
    check.type = "checkbox"; check.value = r.id; check.setAttribute("aria-label","选择备忘 " + r.id);
    check.onclick = e => e.stopPropagation();
    section.querySelector("summary").prepend(check);
    return section;
  });
}
async function targets() {
  const data = await request("contacts",{groups:$("kind").value === "group"});
  options("target", [["","请选择会话"],...Object.entries(data.contacts)]);
}
$("newTask").ontoggle = () => { if ($("newTask").open && !$("target").options.length) run(targets); };
$("kind").onchange = () => run(targets);
$("create").onclick = () => run(async () => {
  const data = await request("add",{target:$("target").value,when:$("when").value,repeat:$("repeat").value,text:$("text").value,nonce});
  nonce = token(); saved("newTask"); $("text").value = ""; $("newTask").open = false; render(data);
},"已创建提醒。");
$("search").onclick = () => change("search",{},"");
$("clean").onclick = () => {
  const selected = [...$("notebook").querySelectorAll("input:checked")].map(el => Number(el.value));
  const items = currentData.notes.filter(r => selected.includes(r.id)).map(identity);
  if (items.length && confirm("确定永久删除选中的 " + items.length + " 条备忘？")) change("clean",{items,confirmed:true});
};
$("save").onclick = () => run(async () => {
  const rules = Object.fromEntries(fields.map(k => [k,$(k).type === "checkbox" ? $(k).checked :
    $(k).type === "number" ? Number($(k).value) : $(k).value]));
  const result = await request("rules",{rules});
  saved("preferences"); render(result);
},"规则已保存。");
$("refresh").onclick = () => run(async () => render(await request()));
$("refresh").click();
