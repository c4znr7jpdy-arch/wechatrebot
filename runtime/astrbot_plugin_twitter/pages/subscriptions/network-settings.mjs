// 一个页面只有一个查询循环；概览刷新不取消网络状态查询。
export function createStatusWatcher(read, render, { schedule = setTimeout, cancel = clearTimeout } = {}) {
  let active = false, timer = null, generation = 0;
  async function poll(current, readOnce = read) {
    try {
      const status = await readOnce();
      if (!active || current !== generation) return;
      render(status);
    } catch (error) {
      if (!active || current !== generation) return;
      render({ error: error?.message || "读取数据源状态失败" });
    }
    if (active && current === generation) timer = schedule(() => poll(current), 3000);
  }
  return {
    start(readOnce) {
      if (active) return;
      active = true;
      poll(++generation, readOnce);
    },
    stop() { active = false; ++generation; cancel(timer); },
    refresh(readOnce) { this.stop(); this.start(readOnce); },
  };
}

export async function initNetworkSettings(bridge, onSettings) {
  const form = document.getElementById("network-form");
  const status = document.getElementById("network-status");
  const route = document.getElementById("network-route");
  const errorBox = document.getElementById("network-error");
  if (!bridge) return;
  let pending = false, dirty = false, loaded = false;
  const controls = [...form.elements];
  const reveal = document.getElementById("proxy-reveal");
  const lock = (value) => {
    pending = value;
    form.setAttribute("aria-busy", String(value));
    const provider = form.elements.data_provider.value;
    const visible = new Set([provider]);
    if (provider !== "managed") visible.add("direct");
    if (form.elements.delivery_mode.value === "screenshot") visible.add("screenshot");
    if (form.elements.translate_enabled.checked) visible.add("translation");
    form.querySelectorAll("[data-show]").forEach(field => {
      field.hidden = !visible.has(field.dataset.show);
    });
    if (provider === "managed") {
      form.elements.proxy.type = "password";
      reveal.setAttribute("aria-pressed", "false");
      reveal.setAttribute("aria-label", "显示代理地址");
      reveal.textContent = "显示";
    }
    controls.forEach((control) => {
      control.disabled = value || (!loaded && control.id !== "network-reload") || !!control.closest("[hidden]");
    });
  };
  const showError = (message, field) => {
    errorBox.textContent = message;
    errorBox.hidden = !message;
    for (const control of controls) {
      control.removeAttribute("aria-invalid");
      control.removeAttribute("aria-describedby");
    }
    if (field) {
      field.setAttribute("aria-invalid", "true");
      field.setAttribute("aria-describedby", "network-error");
      field.focus();
    }
  };
  const names = { managed: "官方免代理通道", fxtwitter: "FxTwitter", nitter: "Nitter" };
  let lastStatus;
  const render = (data) => {
    const runtime = document.getElementById("runtime-status");
    if (data.error) {
      runtime.classList.remove("is-ready", "is-error");
      runtime.lastElementChild.textContent = "状态读取失败";
      status.textContent = data.error;
      status.dataset.state = "error";
      return;
    }
    lastStatus = data;
    const p = data.provider;
    const name = names[p.name] || "未知数据源";
    const selected = form.elements.data_provider.value;
    const switching = loaded && selected !== p.name;
    const state = p.checking ? "checking" : p.ready ? "ready" : p.error ? "error" : "idle";
    const label = { checking: "检查中", ready: "已连接", error: "不可用", idle: "尚未检查" }[state];
    runtime.classList.toggle("is-ready", state === "ready");
    runtime.classList.toggle("is-error", state === "error");
    runtime.lastElementChild.textContent = `${switching ? "当前 " : ""}${name} · ${label}`;
    if (switching) {
      status.dataset.state = "unsaved";
      status.textContent = `已选择${names[selected]}，点击「保存并检查」后生效。`;
      route.textContent = `当前仍使用 ${name}，${p.route || "线路未读取"}。`;
      return;
    }
    status.dataset.state = state;
    status.textContent = state === "checking" ? `正在检查 ${name}（最长 20 秒）`
      : state === "error" ? p.error : `${name} ${label}`;
    route.textContent = `${state === "idle" ? "当前线路" : "本次检查使用"}：${p.route || "未读取"}`;
  };
  const watch = createStatusWatcher(() => bridge.apiGet("settings/network/status"), render);
  const read = async () => {
    if (pending) return;
    lock(true);
    watch.stop();
    try {
      const data = await bridge.apiGet("settings/network");
      for (const [key, value] of Object.entries(data.settings)) {
        const input = form.elements.namedItem(key);
        if (!input) continue;
        if (input.type === "checkbox") input.checked = value;
        else input.value = value;
      }
      loaded = true;
      dirty = false;
      showError("");
      onSettings(data.settings);
      render(data);
    } catch (error) {
      showError(error?.message || "读取设置失败，请重新读取");
    } finally {
      lock(false);
      watch.start();
    }
  };
  form.addEventListener("input", () => { dirty = true; });
  form.addEventListener("change", event => {
    if (["data_provider", "delivery_mode", "translate_enabled"].includes(event.target.name)) {
      showError("");
      lock(pending);
      if (event.target.name === "data_provider" && lastStatus) render(lastStatus);
    }
  });
  reveal.addEventListener("click", () => {
    const shown = form.elements.proxy.type === "password";
    form.elements.proxy.type = shown ? "text" : "password";
    reveal.textContent = shown ? "隐藏" : "显示";
    reveal.setAttribute("aria-label", shown ? "隐藏代理地址" : "显示代理地址");
    reveal.setAttribute("aria-pressed", String(shown));
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (pending || !loaded) return;
    const payload = Object.fromEntries(new FormData(form));
    if (!form.elements.pre_download_media.disabled) payload.pre_download_media = form.elements.pre_download_media.checked;
    payload.translate_enabled = form.elements.translate_enabled.checked;
    if (payload.translate_enabled) {
      payload.translate_timeout_seconds = Number(form.elements.translate_timeout_seconds.value);
      if (!String(payload.translate_target_lang || "").trim()) {
        return showError("请填写翻译目标语言。", form.elements.translate_target_lang);
      }
      if (!Number.isInteger(payload.translate_timeout_seconds) ||
          payload.translate_timeout_seconds < 5 || payload.translate_timeout_seconds > 120) {
        return showError("翻译最长等待应为 5–120 秒。", form.elements.translate_timeout_seconds);
      }
    }
    for (const key of ["fxtwitter_api_base", "nitter_url", "proxy"]) {
      if (form.elements[key].disabled) continue;
      const value = String(payload[key] || "").trim();
      if (!value && key !== "fxtwitter_api_base") continue;
      try {
        const url = new URL(value);
        const protocols = key === "proxy" ? ["http:", "https:", "socks5:"] : ["http:", "https:"];
        if (!protocols.includes(url.protocol) || !url.hostname || url.search || url.hash || /\s/.test(value)) throw new Error();
      } catch {
        showError(key === "proxy" ? "请填写有效的代理地址，例如 http://127.0.0.1:7892；留空为直连。"
          : key === "fxtwitter_api_base" ? "请填写有效的 FxTwitter API 地址。" : "请填写有效的 Nitter 镜像地址或留空。", form.elements[key]);
        return;
      }
    }
    showError("");
    lock(true);
    watch.stop();
    status.textContent = "正在保存并应用设置…";
    try {
      const result = await bridge.apiPost("settings/network/save", payload);
      dirty = false;
      onSettings(payload);
      render(result);
    } catch (error) {
      showError(error?.message || "未能确认保存结果，请重新读取后重试");
    } finally {
      lock(false);
      watch.start();
    }
  });
  document.getElementById("network-reload").addEventListener("click", read);
  window.addEventListener("beforeunload", (event) => {
    if (!dirty && !pending) return;
    event.preventDefault();
    event.returnValue = "";
  });
  window.addEventListener("pagehide", () => watch.stop());
  window.addEventListener("pageshow", () => watch.start());
  await read();
  return () => {
    // 顶部刷新仅更新连接状态，保留表单中未保存的推送设置。
    if (!pending && loaded && lastStatus?.provider?.name === "managed") {
      watch.refresh(() => bridge.apiGet("settings/network"));
    }
  };
}
