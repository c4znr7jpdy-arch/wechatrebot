"use strict";
const { $, run, request, saved, dirty, options, button, row, list, node, status } = workspace;
let snapshot, timer;
const active = () => $("library").value;
const selected = () => snapshot?.rows.find(r => r.id === active());
const manage = (action, data = {}) => request(action, {library:active(), ...data});
function tab(name) {
  document.querySelectorAll("[data-view]").forEach(btn => {
    const show = name === btn.dataset.view;
    btn.setAttribute("aria-pressed", show);
    $(btn.dataset.view).hidden = !show;
  });
}
document.querySelectorAll("[data-view]").forEach(btn => btn.onclick = () => tab(btn.dataset.view));
tab("documents");
function jobs() {
  clearTimeout(timer);
  list("jobs", snapshot.jobs, "暂无任务。", job => {
    const actions = [];
    for (const [action, label] of job.state === "running" ? [["cancel","取消"]] :
        job.state !== "done" ? [["retry","重试"]] : []) {
      actions.push(button(label, () => run(async () => { await manage(action,{id:job.id}); await refresh(); })));
    }
    return row(job.title, job.progress, ...actions);
  });
  if (snapshot.jobs.some(j => j.state === "running")) timer = setTimeout(async () => {
    try {
      const data = await request("progress");
      const changes = new Map(data.jobs.map(j => [j.id, j]));
      const done = snapshot.jobs.some(j => j.state === "running" && changes.get(j.id)?.state !== "running");
      if (done && !dirty.has("chunks")) return await refresh();
      for (const j of snapshot.jobs) Object.assign(j,changes.get(j.id));
      jobs();
    } catch (e) {status(e.message, true);}
  }, 2000);
}
async function refresh(id = active()) {
  const data = await request();
  snapshot = data;
  options("provider", data.models.length ? data.models.map(m => [m,m]) : [["","请先配置向量模型"]]);
  options("library", data.rows.length ? data.rows.map(r => [r.id,r.name]) : [["","尚未创建知识库"]], id);
  jobs();
  await documents();
}
async function documents() {
  const lib = selected();
  $("content").hidden = !lib;
  for (const id of ["delete","rename","rebuild"]) $(id).disabled = !lib;
  $("create").disabled = !snapshot.models.length;
  $("results").replaceChildren();
  $("chunks").replaceChildren();
  $("summary").textContent = lib ? lib.count + " 份资料 · " + (lib.ready ? "可检索" : "空库或索引待重建") : "选择向量模型并创建第一个知识库。";
  if (!lib) return;
  if (snapshot.models.includes(lib.provider)) $("provider").value = lib.provider;
  const result = await manage("documents");
  if (lib.id !== active()) return;
  list("docs", result.docs, "还没有资料。请在导入资料页添加。", d => row(d.name, d.count + " 个分块",
    button("查看", () => run(() => chunks(d,0))), button("删除", () => {
      if (confirm("删除当前文档并更新索引？")) submit("remove", {doc:d.id});
    },"danger")));
}
async function chunks(doc, offset) {
  if (dirty.has("chunks") && !confirm("放弃未保存的分块编辑？")) return;
  const data = await manage("chunks", {doc:doc.id,offset});
  saved("chunks");
  const box = $("chunks");
  box.replaceChildren(node("h3",doc.name));
  data.chunks.forEach((text, i) => {
    const field = node("textarea"); field.value = text;
    field.setAttribute("aria-label","分块 " + (i+offset+1));
    const change = value => submit("edit_chunk",{doc:doc.id,index:i+offset,text:value},"chunks");
    box.append(row("分块 " + (i+offset+1), text.length + " 字",
      button("保存", () => {if (field.value.trim()) change(field.value);}),
      button("移除", () => {if (confirm("移除此分块并重建索引？")) change("");},"danger")),field);
  });
  if (offset) box.append(button("上一页", () => run(() => chunks(doc,offset-40))));
  if (offset + 40 < data.count) box.append(button("下一页", () => run(() => chunks(doc,offset+40))));
}
function submit(action, data, draft) {
  run(async () => {
    const result = await manage(action,data);
    if (draft) saved(draft);
    if (action === "text") $("title").value = $("text").value = "";
    if (action === "faq") $("question").value = $("answer").value = "";
    await refresh(result.created || active());
  },"已提交，请查看任务进度。");
}
let lastId;
$("library").onfocus = () => {lastId = active();};
$("library").onchange = () => {
  if (dirty.size) { $("library").value = lastId; status("请先保存当前编辑或重新读取。",true); return; }
  lastId = active(); run(documents);
};
$("refresh").onclick = () => {
  if (dirty.size && !confirm("放弃未提交的修改并重新读取？")) return;
  if (dirty.size) return location.reload();
  run(() => refresh());
};
$("create").onclick = () => submit("create",{name:$("name").value,provider:$("provider").value});
$("rename").onclick = () => {
  const name = prompt("新的知识库名称",selected().name);
  if (name) submit("rename",{name});
};
$("delete").onclick = () => {
  if (confirm("确定删除“" + selected().name + "”及其中全部资料？已绑定的客服将使用兜底话术。")) submit("delete",{});
};
$("rebuild").onclick = () => {
  if (confirm("使用所选模型重新生成全部向量？在新索引就绪前会保留原索引。")) submit("rebuild",{provider:$("provider").value});
};
$("models").onclick = () => parent.postMessage({channel:"astrbot-plugin-page",kind:"open-models"},location.origin);
$("faq").onclick = () => submit("faq",{question:$("question").value,answer:$("answer").value},"import");
$("addText").onclick = () => submit("text",{name:$("title").value,text:$("text").value},"import");
$("upload").onclick = () => run(async () => {
  const file = $("file").files[0];
  if (!file || !file.size || file.size > 32 * 1024 ** 2) throw new Error("请选择不超过 32 MiB 的非空文件。");
  const {ticket} = await manage("prepare");
  await window.AstrBotPluginPage.upload("upload", new File([file], ticket+"_"+file.name,{type:file.type}));
  $("file").value = ""; saved("import"); await refresh();
}, "文件已提交，请查看任务进度。");
$("search").onclick = () => run(async () => {
  const data = await manage("search",{question:$("query").value});
  list("results",data.results,"没有找到可用的资料。", (r,i) => {
    const entry = node("div");
    entry.append(row((i+1)+" · "+r.doc_name, "分块 "+(Number(r.chunk_index)+1)+" · 得分 "+Number(r.score).toFixed(4)),node("pre",r.content));
    return entry;
  });
});
run(() => refresh());
