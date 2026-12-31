/* Account-scoped Moments UI. Only business methods are exposed by the shell. */
window.createMoments = function (helpers) {
  "use strict";
  const {$, $$, state, api, toast, escapeHtml: esc, icon, avatarMarkup, bindAvatarFallbacks,
    openModelSettings, openSenderProfileCard, closeSenderProfileCard} = helpers;
  const page = $("#page-moments");
  const view = $("#momView");
  const dialog = $("#momDialog");
  const camera = $("#momCamera");
  let session = 0;
  let revision = 0;
  let pending = false;
  let fetching = false;
  let status = null;
  let tab = "feed";
  let author = "";
  let feedScroll = 0;
  let snapshot = null;
  let posts = new Map();
  let cursor = "";
  let token = "";
  let more = false;
  let populated = false;
  let receipt = "";
  const selected = new Set();
  const addedLikes = new Set();
  const comments = new Map();
  const batchResults = new Map();
  const uploads = [];
  let draft = "";

  const button = (action, label, symbol = "", attrs = "") =>
    `<button type="button" data-mom="${action}" ${attrs}>${symbol ? icon(`i-${symbol}`) : ""}${esc(label)}</button>`;
  const message = (e) => e?.product?.message || e?.message || "请求未完成，请稍后重试。";
  const id = (p) => String(p.feed_id || "");
  const name = (p) => p.nickname || p.wxid || p.user_name || "微信用户";
  const identity = (p) => ({feed_id: id(p), wxid: p.wxid, nickname: p.nickname});
  const isSelf = (p) => p.wxid === state.historyAccount || p.is_self === true;
  const eligible = (p) => p.wxid && !isSelf(p) && !p.is_ad;
  const current = (n) => n === session && state.historyAccount && state.activePage === "moments";

  async function request(action, fields = {}) {
    const account = state.historyAccount;
    if (!account) throw new Error("请先登录微信。");
    const result = await api("moments_action", action, {...fields, account_id: account});
    if (result?.account_changed || result?.requires_login || (result?.account_id && result.account_id !== account)) {
      throw new Error("微信账号已变化，请重新读取。");
    }
    if (!result || result.ok === false) throw new Error(result?.error?.message || result?.error || "操作未完成。");
    return result;
  }

  function media(url, video = false) {
    if (!url || typeof url !== "string") return "";
    if (!video && /^data:image\/(?:png|jpeg|webp|gif);base64,[A-Za-z0-9+/=]+$/i.test(url)) return url;
    try {
      const u = new URL(url, location.href);
      if (!["http:", "https:"].includes(u.protocol) || u.username || u.password) return "";
      if (u.origin === location.origin || (!video && u.origin === "https://wx.qlogo.cn")) return u.href;
    } catch { /* No usable same-origin preview. */ }
    return "";
  }

  function when(value) {
    if (!value) return "";
    const n = Number(value);
    const d = Number.isFinite(n) ? new Date(n < 1e12 ? n * 1000 : n) : new Date(value);
    if (!Number.isFinite(d.getTime())) return "";
    const minutes = Math.floor((Date.now() - d.getTime()) / 60000);
    if (minutes >= 0 && minutes < 60) return minutes ? `${minutes} 分钟前` : "刚刚";
    if (minutes >= 60 && minutes < 1440) return `${Math.floor(minutes / 60)} 小时前`;
    return d.toLocaleString("zh-CN", {month:"numeric", day:"numeric", hour:"2-digit", minute:"2-digit"});
  }

  function mediaMarkup(p) {
    const video = media(p.video, true);
    const cover = media(p.cover);
    if (video) return `<video controls preload="none" ${cover ? `poster="${esc(cover)}"` : ""} src="${esc(video)}"></video>`;
    const movie = p.video || Number(p.type) === 15;
    const count = Math.min(movie ? 1 : 9, Math.max(Number(p.media_count) || 0,
      movie ? Number(!!cover) : Array.isArray(p.images) ? p.images.length : 0));
    const note = movie ? "<small>视频暂时无法播放</small>" : "";
    if (!count) return note || (p.media_error || Number(p.type) === 1 ? "<small>图片暂时无法查看</small>" : "");
    return `<div class="mom-gallery" data-count="${count}">${Array.from({length:count}, (_,i) =>
      `<button type="button" disabled data-index="${i}" aria-label="${movie ? "视频封面" : `放大图片 ${i+1}`}"><small>加载中…</small></button>`
    ).join("")}</div>${note}`;
  }

  // Only visible previews enter the queue. A redraw can reuse the same in-flight
  // read, but neither a detached node nor a previous login can receive its result.
  const previews = new Map();
  const reading = new Map();
  const queue = new Set();
  let pendingOriginal = null;
  let active = 0;
  let cacheSize = 0;
  const observer = new IntersectionObserver(entries => {
    for (const {target, isIntersecting} of entries) {
      if (isIntersecting && view.contains(target)) queue.add(target);
      else queue.delete(target);
    }
    pump();
  }, {root:view, rootMargin:"160px 0px"});

  function clearQueue() {
    observer.disconnect();
    queue.clear();
    pendingOriginal = null;
  }

  async function readImage(p, index, original) {
    const n = session;
    const key = JSON.stringify([n,id(p),index,original]);
    if (previews.has(key)) return previews.get(key);
    if (reading.has(key)) return reading.get(key);
    const task = (async () => {
      const existing = media(p.video || Number(p.type) === 15 ? p.cover : p.images?.[index]);
      let src = original ? "" : existing;
      if (!src && index < p.media_count) {
        const result = await request("image", {feed_id:id(p), index, original});
        src = media(result.image);
      }
      if (!src) throw new Error("图片不可用");
      const image = new Image();
      image.src = src;
      await image.decode();
      if (!original && !existing && n === session) {
        previews.set(key, src);
        cacheSize += src.length;
        while (cacheSize > 12 * 1024 * 1024 || previews.size > 120) {
          const oldest = previews.keys().next().value;
          cacheSize -= previews.get(oldest).length;
          previews.delete(oldest);
        }
      }
      return src;
    })();
    reading.set(key, task);
    try { return await task; }
    finally { reading.delete(key); }
  }

  async function displayImage(slot, original) {
    const n = session;
    const p = posts.get(slot.closest("[data-feed]").dataset.feed);
    const index = Number(slot.dataset.index);
    const valid = () => current(n) && slot.isConnected && (!original || dialog.open);
    try {
      const src = await readImage(p, index, original);
      if (!valid()) return;
      if (original) {
        slot.src = src;
        $(".mom-original",dialog).textContent = "";
      } else {
        const img = new Image();
        img.src = src;
        const label = p.video || Number(p.type) === 15 ? "视频封面" : `放大图片 ${index+1}`;
        img.alt = label;
        slot.setAttribute("aria-label", label);
        slot.replaceChildren(img);
        slot.dataset.mom = "zoom";
        slot.disabled = false;
      }
    } catch {
      if (!valid()) return;
      if (original) {
        $(".mom-original",dialog).textContent = "原图暂不可用，正在显示预览图。";
      } else {
        slot.innerHTML = "<small>加载失败，点击重试</small>";
        slot.dataset.mom = "retry";
        slot.setAttribute("aria-label", `重试加载图片 ${index+1}`);
        slot.disabled = false;
      }
    }
  }

  function pump() {
    while ((pendingOriginal || queue.size) && active < 3) {
      const original = !!pendingOriginal;
      const slot = pendingOriginal || queue.values().next().value;
      pendingOriginal = null;
      queue.delete(slot);
      observer.unobserve(slot);
      if (!slot.isConnected || (original && !dialog.open)) continue;
      ++active;
      void displayImage(slot, original).finally(() => { --active; pump(); });
    }
  }

  function zoom(p, button) {
    const index = Number(button.dataset.index);
    const original = index < p.media_count && !p.video && Number(p.type) !== 15;
    showDialog("查看图片", `<img class="mom-large" alt="朋友圈图片" data-feed="${esc(id(p))}" data-index="${index}">
      <small class="mom-original" role="status">${original ? "正在读取原图…" : ""}</small>`);
    const img = $(".mom-large",dialog);
    img.src = $("img",button).src;
    if (original) {
      pendingOriginal = img;
      pump();
    }
  }

  function social(p) {
    const likes = (p.likes || []).map(name);
    const replies = (p.comments || []).filter(c => Number(c.type) !== 1);
    const authors = new Map(replies.filter(c => c.comment_id).map(c => [String(c.comment_id), name(c)]));
    const text = replies.map(c => {
      const parent = c.reply_comment_id && authors.get(String(c.reply_comment_id));
      return `<p><b>${esc(name(c))}</b>${parent ? ` 回复 <b>${esc(parent)}</b>` : ""}：${esc(c.content)}</p>`;
    }).join("");
    const count = p.like_count || 0;
    return likes.length || count || text ? `<div class="mom-feedback">
      ${likes.length || count ? `<div>${icon("i-heart")}${likes.length ? esc(likes.join("、")) : `${esc(count)} 人赞过`}</div>` : ""}
      ${text ? `<section>${text}</section>` : ""}</div>` : "";
  }

  function profileButton(p) {
    return `<button type="button" class="mom-photo" data-mom="profile" ${p.wxid ? "" : "disabled"}
      aria-haspopup="dialog" aria-label="查看${esc(name(p))}的资料">
      ${avatarMarkup("mom-avatar", name(p), media(p.avatar))}
    </button>`;
  }

  function card(p) {
    const canOpen = p.wxid && !author;
    return `<article class="mom-entry" data-feed="${esc(id(p))}">
      ${profileButton(p)}
      <div class="mom-detail">
        ${button("author", name(p), "", `class="mom-name" ${canOpen ? "" : "disabled"}`)}
        ${p.text ? `<p class="mom-copy">${esc(p.text)}</p>` : ""}
        ${mediaMarkup(p)}
        <div class="mom-meta"><time>${esc(when(p.create_time))}</time>
          <div class="mom-tools">
            ${button("actions", "", "more", 'aria-expanded="false" aria-label="赞和评论"')}
            <div class="mom-actions" role="group" aria-label="动态操作">
              ${button("like", p.like_flag ? "取消赞" : "赞", p.like_flag ? "" : "heart")}
              ${button("reply", "评论", "chat")}
            </div>
          </div>
        </div>
        ${social(p)}
        <form class="mom-reply" hidden>
          <input aria-label="评论内容" placeholder="评论…" required autocomplete="off" value="${esc(comments.get(id(p)) || "")}">
          <button class="button primary small" type="submit">发送</button>
        </form>
      </div>
    </article>`;
  }

  function header() {
    const auto = tab === "automation";
    $("#momTitle").textContent = auto ? "自动化" : author ? `${author}的朋友圈` : "朋友圈";
    $("#momBack").hidden = !author;
    camera.hidden = auto;
    camera.disabled = !state.historyAccount || pending;
    $("#momAccount").textContent = state.historyAccount ? `当前账号 · ${state.historyAccount}` : "未登录微信";
    for (const item of $$(".mom-directory button", page)) item.setAttribute("aria-pressed", String(item.dataset.mom === tab));
  }

  function empty(note, retry = false) {
    view.innerHTML = `<div class="mom-empty" role="status"><p>${esc(note)}</p>${retry ? button("refresh", "重新读取", "refresh") : ""}</div>`;
  }

  function renderFeed(y = 0) {
    if (!posts.size) return empty("暂时没有可见的朋友圈。", true);
    view.innerHTML = `<div class="mom-stream">${Array.from(posts.values(), card).join("")}
      <div class="mom-end">${more ? button("next", "加载更多", "chevron-down") : "已显示全部动态"}</div></div>`;
    bindAvatarFallbacks(view);
    view.scrollTop = y;
    $$(".mom-gallery button",view).forEach(slot => observer.observe(slot));
  }

  function setting(key, label, value) {
    return `<label class="mom-row"><span>${label}</span><span class="mom-switch-control"><span class="mom-switch-state">${value ? "已启用" : "已关闭"}</span><span class="wechat-switch"><input type="checkbox" name="${key}" ${value ? "checked" : ""}>
      <span class="wechat-switch-track"></span></span></span></label>`;
  }

  function modelOptions() {
    const settings = status?.settings || {};
    const main = status?.default_model || {};
    const mainName = String(main.name || main.id || "尚未设置").trim();
    const selectedModel = String(settings.model_id || "");
    const entries = Array.isArray(status?.models) ? status.models : [];
    const options = [`<option value="" selected>跟随聊天模型（${esc(mainName)}）</option>`];
    const seen = new Set();
    for (const item of entries) {
      const modelId = String(item?.id || "").trim();
      const modelName = String(item?.name || modelId).trim();
      if (!modelId || seen.has(modelId) || (modelId === main.id && selectedModel !== modelId)) continue;
      seen.add(modelId);
      options.push(`<option value="${esc(modelId)}" ${selectedModel === modelId ? "selected" : ""}>${esc(modelName)}</option>`);
    }
    if (selectedModel && !seen.has(selectedModel) && selectedModel !== String(main.id || "").trim()) {
      options.push(`<option value="${esc(selectedModel)}" selected>原模型已移除，请重新选择</option>`);
    }
    if (selectedModel) options[0] = `<option value="">跟随聊天模型（${esc(mainName)}）</option>`;
    return options.join("");
  }

  function batchResultMarkup(p) {
    const result = batchResults.get(id(p));
    return result ? `<small class="mom-result ${esc(result.kind)}" role="status">${esc(result.text)}</small>` : "";
  }

  function setBatchResult(p, kind, text) {
    batchResults.set(id(p), {kind, text});
    const row = $$(".mom-check", view).find(item => item.dataset.feed === id(p));
    if (!row) return;
    const result = $(".mom-result", row);
    if (result) {
      result.className = `mom-result ${kind}`;
      result.textContent = text;
    } else {
      $("label span", row)?.insertAdjacentHTML("beforeend", batchResultMarkup(p));
    }
  }

  function renderAutomation(y = 0) {
    const s = status.settings || {};
    const targets = Array.from(posts.values()).filter(eligible);
    const rows = targets.map((p,i) => `<div class="mom-check" data-feed="${esc(id(p))}">
      <input id="momCheck${i}" type="checkbox" ${selected.has(id(p)) ? "checked" : ""} aria-label="选择${esc(name(p))}的动态">
      ${profileButton(p)}
      <label for="momCheck${i}"><span><b>${esc(name(p))}</b><small>${esc(p.text || (p.video || Number(p.type) === 15 ? "[视频]" : "[图片]"))}</small>${batchResultMarkup(p)}</span>
      <small>${p.like_flag ? "已赞" : "未赞"}</small></label></div>`).join("");
    view.innerHTML = `<div class="mom-auto">
      <form class="mom-box" id="momSettings">
        <h3>有新朋友圈时</h3>
        ${setting("auto_like", "自动点赞", s.auto_like)}
        ${setting("auto_comment", "自动评论", s.auto_comment)}
        <label class="mom-row mom-model-row"><span>默认模型</span>
          <select name="model_id" aria-label="评论使用模型">${modelOptions()}</select></label>
        <div class="mom-row">${button("models", "管理模型", "", 'class="mom-link"')}
          <button class="button primary small" type="submit">保存设置</button></div>
        <small>仅处理开启后的新动态。自动评论会把动态内容发给模型，并直接发表回复。</small>
      </form>
      <section class="mom-box">
        <h3>批量互动</h3>
        ${rows ? `<div class="mom-row"><label><input type="checkbox" data-all> 全选</label><small id="momCount"></small></div>
          <div class="mom-checks">${rows}</div>
          <div class="mom-buttons">
            ${button("batchLike", "一键点赞", "heart", 'class="button primary small"')}
            ${button("undo", "一键取消", "rotate-ccw", 'class="button secondary small"')}
            ${button("batchComment", "自动评论所选", "chat", 'class="button secondary small"')}
          </div><small>一键取消只撤销本次浏览期间批量点过的赞。</small>` : "<p>还没有可选的好友动态。</p>"}
        <div class="mom-note" role="status">${esc(receipt)}</div>
      </section></div>`;
    bindAvatarFallbacks(view);
    selection();
    view.scrollTop = y;
  }

  function selection() {
    const all = $("[data-all]", view);
    if (!all) return;
    const rows = $$(".mom-check", view);
    const checked = rows.filter(r => $("input",r).checked);
    all.checked = rows.length === checked.length;
    all.indeterminate = checked.length > 0 && !all.checked;
    $("#momCount").textContent = `已选 ${checked.length} / ${rows.length}`;
    $("[data-mom=batchLike]", view).disabled = !checked.some(r => !posts.get(r.dataset.feed).like_flag);
    $("[data-mom=batchComment]", view).disabled = !checked.length;
    $("[data-mom=undo]", view).disabled = !rows.some(r => addedLikes.has(r.dataset.feed));
  }

  function remember() {
    if (tab === "feed" && !author) feedScroll = view.scrollTop;
    if (snapshot) {
      ({posts,cursor,token,more,populated} = snapshot);
      author = "";
      snapshot = null;
    }
  }

  async function load({append = false, refresh = false, wxid = "", y = 0} = {}) {
    const n = session;
    const ticket = ++revision;
    header();
    if (!current(n)) return empty("请先登录微信，再打开朋友圈。");
    fetching = true;
    if (!append) clearQueue();
    const preserveAutomation = tab === "automation" && refresh && Boolean($("#momSettings", view));
    if (!append) {
      if (!preserveAutomation) empty(tab === "feed" ? "正在读取朋友圈…" : "正在读取自动化设置…");
    } else {
      const nextButton = $("[data-mom=next]", view);
      if (nextButton) nextButton.disabled = true;
    }
    try {
      if (tab === "automation") {
        const result = await request("status");
        if (ticket !== revision || !current(n)) return;
        status = result;
      }
      if (append || refresh || !populated || wxid) {
        const result = await request("feed",{cursor: append ? cursor : "", token: append ? token : "", wxid: wxid || authorId});
        if (ticket !== revision || !current(n)) return;
        if (!Array.isArray(result.feeds)) throw new Error("未读取到朋友圈列表。");
        const next = append ? new Map(posts) : new Map();
        for (const p of result.feeds) if (p && id(p)) next.set(id(p), p);
        more = !!(result.cursor && result.feeds.length && (!append || String(result.cursor) !== cursor));
        cursor = String(result.cursor || "");
        token = String(result.token || "");
        posts = next;
        populated = true;
        if (!author) {
          for (const feed of selected) if (!posts.has(feed)) selected.delete(feed);
          for (const feed of addedLikes) if (posts.has(feed) && !posts.get(feed).like_flag) addedLikes.delete(feed);
        }
      }
      if (append) clearQueue();
      if (tab === "automation") renderAutomation(y);
      else renderFeed(y);
    } catch (e) {
      if (ticket !== revision || !current(n)) return;
      if (tab === "automation" && preserveAutomation) {
        receipt = message(e);
        const note = $(".mom-note", view);
        if (note) note.textContent = receipt;
      } else if (tab === "automation" && status && !populated) {
        receipt = message(e);
        renderAutomation(y);
      } else if (append) {
        toast(message(e),"error");
        $("[data-mom=next]", view).disabled = false;
      } else empty(message(e),true);
    } finally {
      if (ticket === revision) fetching = false;
    }
  }

  let authorId = "";

  function showDialog(title, content, actions = "") {
    dialog.innerHTML = `<div class="mom-dialog-head"><h2 id="momDialogTitle">${esc(title)}</h2>
      ${button("close","","close",'aria-label="关闭"')}</div>
      <div class="mom-dialog-body">${content}<p role="alert" class="mom-error"></p></div>
      ${actions ? `<div class="mom-foot">${actions}</div>` : ""}`;
    if (!dialog.open) dialog.showModal();
  }

  function compose() {
    const files = uploads.map((f,i) => `<div class="mom-row"><span title="${esc(f.name)}">${esc(f.name)}</span>
      ${button("removeFile","移除","trash",`data-index="${i}"`)}</div>`).join("");
    showDialog("发表朋友圈",
      `<textarea rows="5" id="momDraft" aria-label="朋友圈文案" placeholder="这一刻的想法…">${esc(draft)}</textarea>
       ${files}
       <div class="mom-buttons">
       ${button("picture","添加图片","image",uploads.length >= 9 || uploads[0]?.video ? "disabled" : "")}
       ${button("movie","添加视频","play",uploads.length ? "disabled" : "")}
       </div>
       <small>最多 9 张 JPG，或 1 段短于 30 秒的 MP4</small>
       <p>以「${esc(state.historyAccount)}」身份公开发表</p>`,
      button("close","取消","","class='button secondary'")+button("publish","公开发表","","class='button primary'"));
    $("#momDraft").focus();
  }

  async function pick(video,n) {
    const file = await api("pick_chat_attachment",video ? "file" : "image",state.historyAccount);
    if (!current(n) || file?.cancelled || !file?.path || !dialog.open) return;
    if (video ? !/\.mp4$/i.test(file.path) : !/\.jpe?g$/i.test(file.path)) throw new Error(video ? "请选择 MP4 视频。" : "请选择 JPG 图片。");
    if (uploads.some(f => f.path === file.path)) throw new Error("已选择该文件。");
    if (uploads.length >= 9 || uploads[0]?.video || (video && uploads.length)) return;
    uploads.push({...file,video});
    compose();
  }

  async function run(callback) {
    if (pending || fetching || !state.historyAccount) return;
    const n = session;
    pending = true;
    page.setAttribute("aria-busy","true");
    try {
      await callback(n);
    } catch (e) {
      if (current(n)) {
        if (dialog.open) $(".mom-error",dialog).textContent = message(e);
        else toast(message(e),"error");
      }
    } finally {
      if (n === session) {
        pending = false;
        page.removeAttribute("aria-busy");
        header();
      }
    }
  }

  function batch(action) {
    const list = Array.from(posts.values()).filter(p => eligible(p) &&
      (action === "undo" ? addedLikes.has(id(p)) && p.like_flag : selected.has(id(p)) && (action === "batchComment" || !p.like_flag)));
    if (!list.length) return;
    const verb = action === "undo" ? "取消点赞" : action === "batchLike" ? "点赞" : "生成并发表评论";
    showDialog(`确认${verb}？`, `<p>当前账号：${esc(state.historyAccount)}</p><p>将对 ${list.length} 条好友动态${verb}。</p>`,
      button("close","取消","","class='button secondary'")+button("confirmBatch","确认","","class='button primary'"));
    $("[data-mom=confirmBatch]",dialog).onclick = () => {
      dialog.close();
      void run(async n => {
        let ok = 0;
        const failures = [];
        const modelId = $("#momSettings select[name=model_id]", view)?.value || "";
        if (action === "batchComment") {
          batchResults.clear();
          $$(".mom-result",view).forEach(result => result.remove());
          list.forEach(p => setBatchResult(p, "pending", "等待处理"));
        }
        for (const p of list) {
          if (!current(n) || tab !== "automation") break;
          const note = $(".mom-note",view);
          if (note) note.textContent = `正在处理 ${ok+failures.length+1} / ${list.length}`;
          if (action === "batchComment") setBatchResult(p, "running", "正在生成评论…");
          try {
            if (action === "batchComment") {
              const result = await request("comment_auto", {...identity(p),model_id:modelId});
              if (!current(n)) return;
              if (result.pending || result.sent === false) throw new Error(result.message || "发送结果待确认，请先查看动态。");
              setBatchResult(p, "success", "已完成");
            }
            else {
              const liked = action === "batchLike";
              await request("like",{...identity(p),liked});
              if (!current(n)) return;
              p.like_flag = liked;
              if (liked) addedLikes.add(id(p)); else addedLikes.delete(id(p));
            }
            ok++;
          } catch(e) {
            if (!current(n)) return;
            const reason = message(e);
            failures.push(`${name(p)}：${reason}`);
            if (action === "batchComment") setBatchResult(p, "failure", `失败：${reason}`);
          }
        }
        if (!current(n)) return;
        receipt = `已完成 ${ok} 条${failures.length ? `，未完成 ${failures.length} 条\n${failures.join("\n")}` : ""}`;
        if (action === "batchComment") {
          selected.clear();
          $$(".mom-check input", view).forEach(input => { input.checked = false; });
          selection();
          const note = $(".mom-note", view);
          if (note) note.textContent = `已完成 ${ok} 条${failures.length ? `，未完成 ${failures.length} 条` : ""}`;
          return;
        }
        await load({refresh:true,y:view.scrollTop});
      });
    };
  }

  function collapse(except) {
    const open = $('.mom-tools [aria-expanded="true"]', page);
    if (open && open !== except) open.setAttribute("aria-expanded","false");
    return open;
  }

  page.addEventListener("click", e => {
    const b = e.target.closest("[data-mom]");
    const expanded = collapse(b);
    if (!b || pending || b.disabled) return;
    const p = posts.get(b.closest("[data-feed]")?.dataset.feed);
    const action = b.dataset.mom;
    if (action === "feed" || action === "automation") {
      remember();
      authorId = "";
      tab = action;
      void load({y:tab === "feed" ? feedScroll : 0});
    } else if (action === "refresh") void load({refresh:true});
    else if (action === "next" && more && !fetching) void load({append:true,y:view.scrollTop});
    else if (action === "models") void openModelSettings();
    else if (action === "profile" && p?.wxid) {
      e.stopPropagation();
      void openSenderProfileCard({user_id:p.wxid, nickname:name(p), avatar:media(p.avatar)}, b);
    } else if (action === "author" && p && !author) {
      feedScroll = view.scrollTop;
      snapshot = {posts,cursor,token,more,populated};
      author = name(p);
      authorId = p.wxid;
      populated = false;
      posts = new Map();
      void load({wxid:authorId});
    } else if (action === "retry" && p) {
      b.disabled = true;
      b.innerHTML = "<small>加载中…</small>";
      queue.add(b);
      pump();
    } else if (action === "zoom" && p) zoom(p,b);
    else if (action === "actions") b.setAttribute("aria-expanded",String(expanded !== b));
    else if (action === "like" && p) {
      void run(async n => {
        await request("like",{...identity(p),liked:!p.like_flag});
        if (!current(n)) return;
        addedLikes.delete(id(p));
        if (snapshot) snapshot.populated = false;
        await load({refresh:true,y:view.scrollTop});
      });
    } else if (action === "reply" && p) {
      const form = $(".mom-reply", b.closest(".mom-entry"));
      form.hidden = false;
      $("input",form).focus();
    } else if (action === "compose") compose();
    else if (action === "picture" || action === "movie") void run(n => pick(action === "movie",n));
    else if (action === "removeFile") { uploads.splice(Number(b.dataset.index),1); compose(); }
    else if (action === "close") dialog.close();
    else if (action === "publish") {
      void run(async n => {
        const text = draft.trim();
        if (!text && !uploads.length) throw new Error("请先输入文案或选择媒体。");
        await request("publish",{text,images:uploads.filter(f=>!f.video).map(f=>f.path),video:uploads.find(f=>f.video)?.path || ""});
        if (!current(n)) return;
        draft = ""; uploads.length = 0; dialog.close();
        remember(); authorId = "";
        toast("已发表朋友圈。");
        await load({refresh:true});
      });
    } else if (["batchLike","batchComment","undo"].includes(action)) batch(action);
  });

  page.addEventListener("submit", e => {
    e.preventDefault();
    const form = e.target;
    if (form.id === "momSettings") {
      const fields = form.elements;
      const settings = {
        auto_like: fields.auto_like.checked,
        auto_comment: fields.auto_comment.checked,
        model_id: String(fields.model_id?.value || ""),
      };
      void run(async n => {
        await request("save_settings",settings);
        if (!current(n)) return;
        status.settings = settings;
        toast("朋友圈自动化设置已保存。");
      });
    } else if (form.matches(".mom-reply")) {
      const p = posts.get(form.closest("[data-feed]").dataset.feed);
      const content = $("input",form).value.trim();
      if (!content || !p) return;
      void run(async n => {
        await request("comment",{...identity(p),content});
        if (!current(n)) return;
        comments.delete(id(p));
        if (snapshot) snapshot.populated = false;
        await load({refresh:true,y:view.scrollTop});
      });
    }
  });

  page.addEventListener("input",e => {
    const el = e.target;
    if (el.matches('#momSettings input[name="auto_like"],#momSettings input[name="auto_comment"]')) {
      const stateLabel = $(".mom-switch-state", el.closest(".mom-switch-control"));
      if (stateLabel) stateLabel.textContent = el.checked ? "已启用" : "已关闭";
    }
    if (el.id === "momDraft") draft = el.value;
    if (el.closest(".mom-reply")) comments.set(el.closest("[data-feed]").dataset.feed,el.value);
    if (el.matches("[data-all],.mom-check input")) {
      for (const row of $$(".mom-check",view)) {
        const item = $("input",row);
        if (el.matches("[data-all]")) item.checked = el.checked;
        if (item.checked) selected.add(row.dataset.feed); else selected.delete(row.dataset.feed);
      }
      selection();
    }
  });
  page.addEventListener("keydown",e => {
    if (e.key === "Escape" && !dialog.open) collapse()?.focus({preventScroll:true});
  });
  dialog.addEventListener("cancel", e => { if (pending) e.preventDefault(); });

  function reset() {
    ++session; ++revision;
    clearQueue();
    if (state.activePage === "moments") closeSenderProfileCard();
    previews.clear();
    reading.clear();
    cacheSize = 0;
    pending = fetching = populated = more = false;
    cursor = token = author = authorId = draft = receipt = "";
    feedScroll = 0;
    uploads.length = 0;
    status = snapshot = null;
    posts.clear(); selected.clear(); addedLikes.clear(); comments.clear(); batchResults.clear();
    page.removeAttribute("aria-busy");
    if (dialog.open) dialog.close();
    dialog.replaceChildren(); view.replaceChildren();
    header();
    if (state.activePage === "moments") void load();
  }

  return {
    reset,
    enter() { return load({y: tab === "feed" ? feedScroll : 0}); },
    leave() {
      ++revision;
      clearQueue();
      closeSenderProfileCard();
      remember();
      authorId = "";
      fetching = false;
      if (dialog.open) dialog.close();
      view.replaceChildren();
    },
    get dirty() { return !!draft || uploads.length > 0 || [...comments.values()].some(Boolean); },
    get busy() { return pending; },
  };
};
