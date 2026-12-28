/* Model services controller; the shell supplies shared services explicitly. */
window.createModelServices = function (helpers) {
  "use strict";
  const {
    $,
    $$,
    api,
    confirmAction,
    escapeHtml,
    icon,
    renderHomeSetupAlerts,
    reportError,
    requiredValues,
    state,
    toast,
    getCoreSettings,
  } = helpers;

  let providerGridMotion;
  let providerModelDiscoveryGeneration = 0;
  let resetProviderModelDiscovery = null;
  let providerEditorGeneration = 0;
  let providerSaveBusy = false;
  let providerReadGeneration = 0;
  let providerReadBusy = false;
  let providerMutationBusy = false;
  let providerReadbackResult = "模型已保存";
  let activeProviderFilter = "all";
  let freeImageCatalog = null;
  let freeImageCatalogGeneration = 0;

  const FREE_IMAGE_PRESET_ID = "sub2_free_image";
  const SILICONFLOW_PORTAL_URL = "https://cloud.siliconflow.cn/account/ak";
  const EMBEDDING_MODEL_RE = /(?:^|[\/_.-])(?:text-)?embedding|bge-|gte-|m3e|jina-embed|nomic-embed/i;
  const IMAGE_MODEL_RE = /(?:^|[\/_.-])(?:dall-e|gpt-image|imagen|flux|cogview|wanx|seedream|kolors|nano-banana|midjourney|stable-diffusion|sdxl|qwen-image)/i;

  const KIND_META = {
    chat: {
      title: "新建聊天模型",
      label: "聊天模型",
      addLabel: "添加聊天模型",
      addHint: "连接常用对话模型",
      placeholder: "例如 deepseek-flash 或 qwen-plus",
      defaultPreset: "deepseek",
    },
    image: {
      title: "新建图片模型",
      label: "图片模型",
      addLabel: "添加图片模型",
      addHint: "推荐官方免费生图，或自备接口",
      placeholder: "例如 gpt-image-1 或 cogview-4",
      defaultPreset: FREE_IMAGE_PRESET_ID,
    },
    embedding: {
      title: "新建向量模型",
      label: "向量模型",
      addLabel: "添加向量模型",
      addHint: "推荐硅基流动免费向量（长期记忆必需）",
      placeholder: "例如 BAAI/bge-m3 或 text-embedding-v3",
      defaultPreset: "siliconflow",
    },
    voice: {
      title: "新建语音模型",
      label: "语音模型",
      addLabel: "添加语音模型",
      addHint: "连接兼容语音模型",
      placeholder: "例如 mimo-tts",
      defaultPreset: "xiaomi_mimo",
    },
  };

  const PRESET_ORDER_BY_KIND = {
    chat: ["deepseek", "glm", "xiaomi_mimo", "qwen", "volcengine", "hunyuan", "gemini_proxy", "siliconflow", "sub2", "custom"],
    image: [FREE_IMAGE_PRESET_ID, "qwen", "glm", "volcengine", "gemini_proxy", "siliconflow", "hunyuan", "sub2", "custom"],
    embedding: ["siliconflow", "qwen", "glm", "volcengine", "hunyuan", "gemini_proxy", "sub2", "custom"],
    voice: ["xiaomi_mimo", "qwen", "sub2", "custom"],
  };

  const PRESET_LABELS_BY_KIND = {
    image: {
      [FREE_IMAGE_PRESET_ID]: "官方免费生图（Sub2 推荐 · 免填密钥）",
      qwen: "通义千问 Qwen（阿里云百炼）",
      glm: "智谱 GLM（CogView）",
      volcengine: "火山引擎豆包（Seedream）",
      gemini_proxy: "Gemini（Imagen）",
      sub2: "Sub2 兼容服务（自备密钥）",
    },
    embedding: {
      siliconflow: "硅基流动 SiliconFlow（免费向量推荐）",
      qwen: "通义千问 Qwen（阿里云百炼）",
    },
  };

  const FALLBACK_PRESET_NAMES = {
    deepseek: "DeepSeek",
    siliconflow: "硅基流动 SiliconFlow",
    glm: "智谱 GLM",
    xiaomi_mimo: "小米 MiMo",
    qwen: "通义千问 Qwen",
    volcengine: "火山引擎豆包",
    hunyuan: "腾讯混元",
    gemini_proxy: "Gemini",
    sub2: "Sub2 兼容服务",
    custom: "其他兼容服务",
  };

  const providerTests = window.createModelServiceTests({
    $, $$, api, reportError, state, toast, updateProviderDirty, visibleProviderServices,
  });
  const {clearProviderTest, testSelectedProvider} = providerTests;

  const providerIconFiles = {
    deepseek: "deepseek.ico",
    glm: "glm.png",
    xiaomi_mimo: "xiaomi_mimo.ico",
    qwen: "qwen.png",
    volcengine: "volcengine.png",
    hunyuan: "hunyuan.png",
    gemini_proxy: "gemini_proxy.png",
  };

  function providerFormSnapshot(submitted) {
    const form = $("#providerForm");
    if (!form) return "";
    const values = {...(submitted || Object.fromEntries(new FormData(form)))};
    delete values.api_key;
    return JSON.stringify(values);
  }

  function currentServiceKind() {
    const raw = $("#providerForm")?.elements.service_kind?.value || "chat";
    return KIND_META[raw] ? raw : "chat";
  }

  function isFreeImagePreset() {
    const form = $("#providerForm");
    return Boolean(
      form
      && !form.elements.provider_id.value
      && currentServiceKind() === "image"
      && form.elements.preset.value === FREE_IMAGE_PRESET_ID
    );
  }

  function presetRecord(presetId) {
    return (state.bootstrap?.provider_presets || []).find((item) => item.id === presetId) || null;
  }

  function presetOptionLabel(presetId, kind) {
    const override = PRESET_LABELS_BY_KIND[kind]?.[presetId];
    if (override) return override;
    return presetRecord(presetId)?.name || FALLBACK_PRESET_NAMES[presetId] || presetId;
  }

  function presetDefaultModel(presetId, kind) {
    const preset = presetRecord(presetId);
    if (!preset) return "";
    if (preset.default_models && typeof preset.default_models === "object" && preset.default_models[kind]) {
      return String(preset.default_models[kind]);
    }
    return (preset.service_kind || "chat") === kind ? String(preset.model || "") : "";
  }

  function rebuildPresetSelect(kind, preferredPreset = "", {isEditing = false} = {}) {
    const select = $("#providerPreset");
    if (!select) return "";
    const order = (PRESET_ORDER_BY_KIND[kind] || PRESET_ORDER_BY_KIND.chat).filter(
      (id) => !(isEditing && id === FREE_IMAGE_PRESET_ID),
    );
    select.innerHTML = order
      .map((id) => `<option value="${escapeHtml(id)}">${escapeHtml(presetOptionLabel(id, kind))}</option>`)
      .join("");
    const fallback = isEditing ? "custom" : (KIND_META[kind]?.defaultPreset || "custom");
    const chosen = order.includes(preferredPreset) ? preferredPreset : (order.includes(fallback) ? fallback : order[0]);
    select.value = chosen;
    return chosen;
  }

  function syncProviderKindTabs(kind) {
    $$("#providerKindTabs [data-provider-kind-tab]").forEach((button) => {
      const active = button.dataset.providerKindTab === kind;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    });
  }

  function availableFreeImageModels() {
    const items = Array.isArray(freeImageCatalog?.image_items) ? freeImageCatalog.image_items : [];
    const installed = new Set(
      visibleProviderServices()
        .filter((item) => item.is_free && item.service_kind === "image")
        .map((item) => item.model),
    );
    return items.filter((name) => !installed.has(name));
  }

  function renderProviderKindGuidance() {
    const box = $("#providerKindGuidance");
    const form = $("#providerForm");
    if (!box || !form) return;
    const kind = currentServiceKind();
    const preset = form.elements.preset.value;

    let className = "provider-kind-guidance";
    let html = "";

    if (kind === "embedding") {
      if (preset === "siliconflow") {
        const portalUrl = presetRecord("siliconflow")?.portal_url || SILICONFLOW_PORTAL_URL;
        className = "provider-kind-guidance is-recommended";
        html = `
          <strong>推荐免费向量模型（长期记忆插件必需）</strong>
          <p>硅基流动提供免费向量模型（默认已填 <code>BAAI/bge-m3</code>）。必须配置可用向量模型后，才可使用“长期记忆”和“本地知识库”插件。请前往官网注册账号并新建 API Key 后粘贴到下方：</p>
          <div class="provider-guidance-actions">
            <button type="button" class="button secondary small" id="openProviderPortal" data-portal-preset="siliconflow">前往硅基流动官网注册 / 新建 API Key ↗</button>
            <span class="provider-guidance-url">${escapeHtml(portalUrl)}</span>
          </div>`;
      } else {
        html = `
          <strong>向量模型用于长期记忆与本地知识库</strong>
          <p>配置可用向量模型后，才可使用“长期记忆”插件。没有自备向量接口时，可在上方模型供应商选择「硅基流动 SiliconFlow（免费向量推荐）」注册免费 API Key。</p>`;
      }
    } else if (kind === "image") {
      if (isFreeImagePreset()) {
        if (!freeImageCatalog || freeImageCatalog.loading) {
          className = "provider-kind-guidance is-recommended";
          html = `
            <strong>推荐：官方 Sub2 免费生图（免填 API Key）</strong>
            <p>正在读取官方免费生图模型与本月额度…</p>`;
        } else if (freeImageCatalog.error) {
          className = "provider-kind-guidance is-warning";
          html = `
            <strong>暂未读取到官方免费生图</strong>
            <p>${escapeHtml(freeImageCatalog.error)} 也可在上方切换其他图片模型供应商填写自己的 API Key。</p>
            <div class="provider-guidance-actions">
              <button type="button" class="button secondary small" id="retryFreeImageCatalog">重新读取免费生图</button>
            </div>`;
        } else {
          const quota = freeImageCatalog.image_quota;
          const eligible = quota ? quota.eligible !== false : true;
          const available = availableFreeImageModels();
          const allItems = Array.isArray(freeImageCatalog.image_items) ? freeImageCatalog.image_items : [];
          if (!eligible) {
            const limitText = quota && Number.isInteger(quota.limit) ? `（每月 ${quota.limit} 张）` : "";
            className = "provider-kind-guidance is-warning";
            html = `
              <strong>官方 Sub2 免费生图仅对正式订阅开放</strong>
              <p>官方免费生图${limitText}仅对月付/年付正式订阅开放。可前往「订阅与授权」升级正式套餐，或在上方切换其他图片模型供应商填写自己的 API Key。</p>`;
          } else if (!allItems.length) {
            className = "provider-kind-guidance is-warning";
            html = `
              <strong>当前暂无可用的官方免费生图模型</strong>
              <p>请在上方切换其他图片模型供应商填写自己的接口与 API Key。</p>`;
          } else if (!available.length) {
            className = "provider-kind-guidance is-recommended";
            html = `
              <strong>官方 Sub2 免费生图已添加</strong>
              <p>可用的官方免费生图模型均已在列表中，可直接前往「功能中心 → 图片生成」选用。如需添加自己的生图接口，请在上方切换其他图片模型供应商。</p>`;
          } else {
            const quotaCopy = quota && Number.isInteger(quota.limit)
              ? `本月剩余 ${quota.remaining}/${quota.limit} 张，下月 1 日重置，失败不扣额度。`
              : "免填密钥，由官方 Sub2 通道自动鉴权。";
            className = "provider-kind-guidance is-recommended";
            html = `
              <strong>推荐：官方 Sub2 免费生图（免填 API Key）</strong>
              <p>已自动对接官方 Sub2 免费生图通道，不展示也无需填写 API Key，直接点击下方「保存免费图片模型」即可使用。${quotaCopy}</p>`;
          }
        }
      } else {
        html = `
          <strong>自备图片模型</strong>
          <p>请填写你的生图接口地址、模型名称与 API Key。如已开通月付/年付正式订阅，也可在上方选择「官方免费生图（Sub2 推荐）」免填密钥直接使用。</p>`;
      }
    }

    if (!html) {
      if (!box.hidden) box.hidden = true;
      if (box.dataset.renderKey) {
        box.dataset.renderKey = "";
        box.innerHTML = "";
      }
      return;
    }
    const renderKey = `${className}|${html}`;
    if (box.dataset.renderKey !== renderKey) {
      box.className = className;
      box.innerHTML = html;
      box.dataset.renderKey = renderKey;
    }
    box.hidden = false;
  }

  function renderProviderKindMismatch() {
    const box = $("#providerKindMismatch");
    const form = $("#providerForm");
    if (!box || !form || isFreeImagePreset()) {
      if (box) {
        box.hidden = true;
        if (box.dataset.renderKey) { box.dataset.renderKey = ""; box.innerHTML = ""; }
      }
      return;
    }
    const kind = currentServiceKind();
    const model = String(form.elements.model.value || "").trim();
    if (!model) {
      box.hidden = true;
      if (box.dataset.renderKey) { box.dataset.renderKey = ""; box.innerHTML = ""; }
      return;
    }
    let suggested = "";
    if (kind !== "embedding" && EMBEDDING_MODEL_RE.test(model)) suggested = "embedding";
    else if (kind !== "image" && IMAGE_MODEL_RE.test(model)) suggested = "image";
    if (!suggested) {
      box.hidden = true;
      if (box.dataset.renderKey) { box.dataset.renderKey = ""; box.innerHTML = ""; }
      return;
    }
    const renderKey = `${kind}|${suggested}|${model}`;
    if (box.dataset.renderKey !== renderKey) {
      const label = KIND_META[suggested].label;
      box.innerHTML = `
        <span>检测到 <code>${escapeHtml(model)}</code> 更像是${label}，当前选中的是${KIND_META[kind].label}。</span>
        <button type="button" class="button secondary small" data-provider-switch-kind="${suggested}">一键切换为${label}</button>`;
      box.dataset.renderKey = renderKey;
    }
    box.hidden = false;
  }

  function syncFreeImageEditorState() {
    const form = $("#providerForm");
    if (!form) return;
    const freeMode = isFreeImagePreset();
    const kind = currentServiceKind();
    $("#providerThinkingRow").hidden = kind !== "chat";
    const apiBaseInput = form.elements.api_base;
    const modelInput = form.elements.model;
    const apiKeyInput = form.elements.api_key;
    const revealBtn = $("#revealProviderKey");
    const discoverBtn = $("#discoverProviderModels");
    const saveBtn = $("#saveProvider");
    const baseHint = $("#providerBaseHint");

    if (!freeMode) {
      apiBaseInput.disabled = false;
      apiBaseInput.required = true;
      apiBaseInput.placeholder = "https://api.example.com/v1";
      if (baseHint) baseHint.textContent = "兼容接口地址会自动补齐 /v1 并去重；已有版本路径会保留。";
      modelInput.disabled = false;
      modelInput.readOnly = false;
      modelInput.placeholder = KIND_META[kind]?.placeholder || "例如 qwen-plus 或 image-1";
      if (discoverBtn) discoverBtn.hidden = false;
      apiKeyInput.disabled = false;
      apiKeyInput.placeholder = "填写 API Key 或 Token Plan；已保存内容不会回显";
      if (revealBtn) {
        revealBtn.hidden = false;
        revealBtn.disabled = false;
      }
      if (!providerSaveBusy && !providerMutationBusy) saveBtn.disabled = false;
      renderProviderSaveIntent(
        providerWillBeDefault(kind, form.elements.provider_id.value),
        kind,
      );
      renderProviderKindGuidance();
      renderProviderKindMismatch();
      return;
    }

    // Sub2 managed free image mode: never display or allow typing an API key.
    apiBaseInput.disabled = true;
    apiBaseInput.required = false;
    apiBaseInput.value = freeImageCatalog?.api_base || "";
    apiBaseInput.placeholder = "官方 Sub2 免费生图通道（保存时自动绑定）";
    if (baseHint) baseHint.textContent = "由官方 Sub2 免费生图通道自动接管，无需手动填写地址。";

    apiKeyInput.value = "";
    apiKeyInput.type = "password";
    apiKeyInput.disabled = true;
    apiKeyInput.placeholder = "已自动回填官方 Sub2 免费通道（不展示密钥，直接保存即可）";
    if (revealBtn) {
      revealBtn.textContent = "显示";
      revealBtn.setAttribute("aria-pressed", "false");
      revealBtn.disabled = true;
      revealBtn.hidden = true;
    }
    if (discoverBtn) discoverBtn.hidden = true;

    const quota = freeImageCatalog?.image_quota;
    const eligible = quota ? quota.eligible !== false : true;
    const available = availableFreeImageModels();

    if (!freeImageCatalog || freeImageCatalog.loading) {
      modelInput.value = "";
      modelInput.placeholder = "正在读取官方免费生图模型…";
      modelInput.readOnly = true;
      modelInput.disabled = true;
      $("#providerModelHint").textContent = "正在读取官方免费生图列表…";
      $("#apiKeyHint").textContent = "免填密钥，由官方 Sub2 免费生图通道自动鉴权，直接保存即可。";
      saveBtn.disabled = true;
    } else if (freeImageCatalog.error) {
      modelInput.value = "";
      modelInput.placeholder = "暂未读取到免费生图模型";
      modelInput.readOnly = true;
      modelInput.disabled = true;
      $("#providerModelHint").textContent = "";
      $("#apiKeyHint").textContent = "免填密钥，由官方 Sub2 免费生图通道自动鉴权。";
      saveBtn.disabled = true;
    } else if (!eligible || !available.length) {
      const allItems = Array.isArray(freeImageCatalog.image_items) ? freeImageCatalog.image_items : [];
      modelInput.value = allItems[0] || "";
      modelInput.readOnly = true;
      modelInput.disabled = true;
      $("#providerModelHint").textContent = "";
      $("#apiKeyHint").textContent = !eligible
        ? "免填密钥；需月付/年付正式订阅后可使用，或切换上方其他供应商自备 API Key。"
        : "官方免费生图模型均已添加，可在「功能中心 → 图片生成」中直接使用。";
      saveBtn.disabled = true;
    } else {
      if (!available.includes(modelInput.value)) modelInput.value = available[0];
      state.providerModels = available.length > 1 ? [...available] : [];
      state.providerModelFiltering = false;
      state.providerModelFocus = -1;
      modelInput.readOnly = true;
      modelInput.disabled = false;
      $("#providerModelHint").textContent = available.length > 1
        ? "点击输入框可切换可用的官方免费生图模型，直接保存即可。"
        : "已自动选中官方免费生图模型，直接点击下方保存即可。";
      $("#apiKeyHint").textContent = quota && Number.isInteger(quota.limit)
        ? `免填密钥，由官方 Sub2 免费生图通道自动鉴权（不展示、无需填写）；本月剩 ${quota.remaining}/${quota.limit} 张。`
        : "免填密钥，由官方 Sub2 免费生图通道自动鉴权（不展示、无需填写），直接保存即可。";
      if (!providerSaveBusy && !providerMutationBusy) saveBtn.disabled = false;
    }

    saveBtn.textContent = "保存免费图片模型";
    renderProviderKindGuidance();
    renderProviderKindMismatch();
  }

  async function loadFreeImageCatalog(force = false) {
    if (freeImageCatalog && !force && !freeImageCatalog.error && !freeImageCatalog.loading) {
      syncFreeImageEditorState();
      return;
    }
    const requestGen = ++freeImageCatalogGeneration;
    const editorGen = providerEditorGeneration;
    freeImageCatalog = {loading: true, api_base: "", image_items: [], image_quota: null, error: ""};
    syncFreeImageEditorState();
    try {
      const catalog = await api("get_free_models");
      if (requestGen !== freeImageCatalogGeneration || editorGen !== providerEditorGeneration) return;
      freeImageCatalog = {
        loading: false,
        api_base: String(catalog?.api_base || ""),
        image_items: Array.isArray(catalog?.image_items) ? catalog.image_items : [],
        image_quota: catalog?.image_quota && typeof catalog.image_quota === "object" ? catalog.image_quota : null,
        error: "",
      };
    } catch (error) {
      if (requestGen !== freeImageCatalogGeneration || editorGen !== providerEditorGeneration) return;
      freeImageCatalog = {
        loading: false,
        api_base: "",
        image_items: [],
        image_quota: null,
        error: error?.message || "读取官方免费生图失败，请确认已完成订阅授权后重试。",
      };
    }
    if (isFreeImagePreset()) syncFreeImageEditorState();
  }

  async function openProviderPortal(presetId) {
    try {
      await api("open_provider_portal", presetId);
      if (presetId === "siliconflow") {
        toast("已在浏览器打开硅基流动官网，新建 API Key 后复制粘贴回来即可。");
      }
    } catch (error) {
      reportError(error);
    }
  }

  function markProviderClean(status = "尚未保存", snapshot = providerFormSnapshot()) {
    state.providerBaseline = snapshot;
    state.providerDirty = false;
    state.providerCleanStatus = status;
    const badge = $("#providerEditorStatus");
    if (badge) {
      badge.className = `status-badge ${status === "已保存" ? "success" : "checking"}`;
      badge.textContent = status;
    }
  }

  function updateProviderDirty(event) {
    if (state.providerScreen !== "editor") return;
    if (["api_base", "api_key"].includes(event?.target?.name)) {
      clearProviderModels();
      $("#providerModelHint").textContent = "地址或密钥已修改，可重新获取可用模型。";
    }
    clearProviderTest();
    syncProviderIcon();
    renderProviderKindMismatch();
    const form = $("#providerForm");
    if (isFreeImagePreset()) {
      state.providerDirty = false;
      const badge = $("#providerEditorStatus");
      badge.className = "status-badge checking";
      badge.textContent = "免填密钥 · 直接保存";
      return;
    }
    const keyChanged = Boolean(form?.elements.api_key.value);
    state.providerDirty = keyChanged || providerFormSnapshot() !== state.providerBaseline;
    const badge = $("#providerEditorStatus");
    badge.className = `status-badge ${state.providerDirty ? "warning" : state.providerCleanStatus === "已保存" ? "success" : "checking"}`;
    badge.textContent = state.providerDirty ? "有未保存修改" : state.providerCleanStatus;
  }

  function showProviderOverview(focus = false) {
    providerEditorGeneration += 1;
    clearProviderTest();
    clearProviderModels();
    state.providerScreen = "overview";
    state.providerDirty = false;
    $("#providerOverview").hidden = false;
    $("#providerEditorPage").hidden = true;
    if (focus) $("#providerOverviewTitle")?.focus({preventScroll: true});
  }

  function showProviderEditor(focus = true) {
    providerEditorGeneration += 1;
    clearProviderTest();
    state.providerScreen = "editor";
    $("#providerOverview").hidden = true;
    $("#providerEditorPage").hidden = false;
    if (focus) $("#providerEditorTitle")?.focus({preventScroll: true});
  }

  function guardProviderDraft(next) {
    if (!state.providerDirty || state.providerScreen !== "editor") return false;
    confirmAction({
      title: "放弃模型配置？",
      message: "Base URL、模型名称或 API Key / Token Plan 还没有保存。返回后这些修改会被清空。",
      confirmText: "放弃修改",
      onConfirm: async () => {
        showProviderOverview();
        await next();
      },
    });
    return true;
  }

  function requestProviderOverview() {
    if (guardProviderDraft(() => showProviderOverview(true))) return;
    showProviderOverview(true);
  }

  function applyProviderServices(services) {
    state.bootstrap.providers = services;
    state.bootstrap.provider = services.find((item) => item.is_default) || null;
    state.featureDetails = {};
    getCoreSettings().invalidate();
    renderProviderServices();
  }

  function upsertSavedProvider(data, previousId) {
    const services = state.bootstrap.providers || [];
    const matchId = previousId && services.some((item) => item.id === previousId)
      ? previousId
      : data.id;
    let replaced = false;
    const updated = services
      .filter((item) => item.id !== data.id || item.id === matchId)
      .map((item) => {
        if (item.id === matchId) {
          replaced = true;
          return {...item, ...data, last_test: data.last_test ?? null};
        }
        return data.is_default ? {...item, is_default: false} : item;
      });
    if (!replaced) updated.push({...data, last_test: data.last_test ?? null});
    if (previousId && previousId !== data.id) providerTests.invalidate(previousId);
    providerTests.invalidate(data.id);
    applyProviderServices(updated);
  }

  function acceptSavedProvider(data, submitted, generation) {
    upsertSavedProvider(data, submitted.provider_id);
    if (generation !== providerEditorGeneration || state.providerScreen !== "editor") return;
    const form = $("#providerForm");
    form.elements.provider_id.value = data.id;
    const savedBase = typeof data.api_base === "string" ? data.api_base : submitted.api_base;
    if (form.elements.api_base.value === submitted.api_base) {
      form.elements.api_base.value = savedBase;
    }
    $("#providerEditorTitle").textContent = data.name;
    if (form.elements.api_key.value === submitted.api_key) {
      form.elements.api_key.value = "";
      form.elements.api_key.type = "password";
      $("#revealProviderKey").textContent = "显示";
      $("#revealProviderKey").setAttribute("aria-pressed", "false");
    }
    $("#apiKeyHint").textContent = "已安全保存；留空不会覆盖";
    $("#testProvider").hidden = !data.configured;
    $("#deleteProvider").hidden = false;
    markProviderClean("已保存", providerFormSnapshot({...submitted, provider_id: data.id, api_base: savedBase}));
    updateProviderDirty();
    $("#providerNote").textContent = state.providerDirty
      ? "提交时的配置已保存；之后的修改仍未保存，请再次保存。" : "模型服务已保存。";
  }

  function beginProviderMutation() {
    providerMutationBusy = true;
    providerReadGeneration += 1;
    providerReadBusy = false;
    $("#providerReadbackFeedback").hidden = true;
    $("#reloadProviderServices").disabled = true;
  }

  function finishProviderMutation() {
    providerMutationBusy = false;
    $("#reloadProviderServices").disabled = providerReadBusy || providerSaveBusy;
  }

  async function refreshProviderServices(confirmedResult = providerReadbackResult, {showPending = false, confirmed = null} = {}) {
    const request = ++providerReadGeneration;
    const feedback = $("#providerReadbackFeedback");
    const button = $("#reloadProviderServices");
    providerReadBusy = true;
    providerReadbackResult = confirmedResult;
    if (showPending || !feedback.hidden) {
      feedback.hidden = false;
      $("#providerReadbackMessage").textContent = `${confirmedResult}，正在重新读取模型列表…`;
    }
    button.disabled = true;
    try {
      const providers = await api("get_providers");
      if (request !== providerReadGeneration) return false;
      if (!Array.isArray(providers) || providers.some((item) => !item?.id)
          || new Set(providers.map((item) => item.id)).size !== providers.length) {
        throw new Error("读取的模型列表无效。");
      }
      if (confirmed && !providers.some(confirmed)) {
        throw new Error("读取的列表尚未包含已确认的更改。");
      }
      applyProviderServices(providers);
      feedback.hidden = true;
      return true;
    } catch (error) {
      if (request !== providerReadGeneration) return false;
      feedback.hidden = false;
      $("#providerReadbackMessage").textContent = `${confirmedResult}，但列表暂时未能刷新。请重新读取模型列表，已完成的操作无需再次执行。`;
      const readError = new Error(`${confirmedResult}，列表刷新失败：${error.message}`, {cause: error});
      if (error.product) readError.product = {...error.product, title: `${confirmedResult}，列表刷新失败`};
      reportError(readError);
      return false;
    } finally {
      if (request === providerReadGeneration) {
        providerReadBusy = false;
        button.disabled = providerSaveBusy || providerMutationBusy;
      }
    }
  }

  async function reloadProviderServices() {
    if (providerReadBusy || providerSaveBusy || providerMutationBusy) return;
    if (await refreshProviderServices(providerReadbackResult, {showPending: true})) toast("模型列表已重新读取。");
  }

  async function addFreeModel() {
    const button = $("#addFreeModel");
    if (button.disabled || providerMutationBusy || providerSaveBusy || providerReadBusy) return;
    button.disabled = true;
    button.textContent = "读取免费模型…";
    const generation = providerEditorGeneration;
    try {
      const catalog = await api("get_free_models");
      const items = Array.isArray(catalog?.items) ? catalog.items : [];
      const imageItems = Array.isArray(catalog?.image_items) ? catalog.image_items : [];
      const imageQuota = catalog?.image_quota && typeof catalog.image_quota === "object" ? catalog.image_quota : null;
      const imageEligible = imageQuota ? imageQuota.eligible !== false : true;
      if (generation !== providerEditorGeneration || button.closest("[hidden]")) return;
      const installed = new Set(
        visibleProviderServices()
          .filter((item) => item.is_free)
          .map((item) => `${item.service_kind || "chat"}:${item.model}`),
      );
      const optionMeta = new Map();
      const chatOptions = items
        .filter((name) => !installed.has(`chat:${name}`))
        .map((name) => {
          optionMeta.set(name, {kind: "chat", model: name});
          return {value: name, label: imageItems.length ? `${name}（免费对话）` : name};
        });
      const quotaSuffix = imageQuota && Number.isInteger(imageQuota.limit)
        ? ` · 本月剩 ${imageQuota.remaining}/${imageQuota.limit} 张`
        : "";
      const imageOptions = imageEligible
        ? imageItems
            .filter((name) => !installed.has(`image:${name}`))
            .map((name) => {
              const value = optionMeta.has(name) ? `image:${name}` : name;
              optionMeta.set(value, {kind: "image", model: name});
              return {value, label: `${name}（免费生图${quotaSuffix}）`};
            })
        : [];
      const options = [...chatOptions, ...imageOptions];
      if (!options.length) {
        if (!items.length && imageItems.length && !imageEligible) {
          toast("免费生图仅对月付/年付正式订阅开放，请升级正式套餐或添加自备模型。");
        } else {
          toast((items.length || (imageEligible && imageItems.length))
            ? "可用的免费模型均已添加，可在列表或图片生成设置中切换使用。"
            : "暂无免费模型，请稍后重试或添加自备模型。");
        }
        return;
      }
      button.textContent = "添加免费模型";
      let message = "无需填写密钥，请求经运营方的 Sub2API 转发。已有回复模型保持不变，首个聊天模型将用于回复。";
      if (imageItems.length) {
        if (imageEligible && imageQuota) {
          message += ` 免费生图每人每月 ${imageQuota.limit} 张（本月剩余 ${imageQuota.remaining} 张，下月 1 日重置，失败不扣额度）。`;
        } else if (!imageEligible && imageQuota) {
          message += ` 免费生图（每月 ${imageQuota.limit} 张）仅对月付/年付正式订阅开放。`;
        }
      }
      await confirmAction({
        title: "添加免费模型", intent: "primary", confirmText: "确认添加",
        message,
        field: {type: "select", label: imageOptions.length ? "免费模型" : "免费聊天模型", options},
        onConfirm: async (selected) => {
          if (providerMutationBusy || providerSaveBusy) throw new Error("模型正在保存，请稍后重试。");
          const chosen = optionMeta.get(selected) || {kind: "chat", model: selected};
          beginProviderMutation();
          try {
            const saved = chosen.kind === "image"
              ? await api("add_free_model", chosen.model, "image")
              : await api("add_free_model", chosen.model);
            upsertSavedProvider({...saved, is_free: true});
            await refreshProviderServices(chosen.kind === "image" ? "免费生图模型已添加" : "免费模型已添加", {
              confirmed: (item) => item.id === saved.id,
            });
          } finally { finishProviderMutation(); }
        },
      });
    } catch (error) { reportError(error); }
    finally {
      button.disabled = false;
      button.textContent = "添加免费模型";
    }
  }

  async function saveProvider(event) {
    event.preventDefault();
    const form = event.currentTarget;
    if (providerSaveBusy || providerMutationBusy) return;
    if (isFreeImagePreset()) {
      const model = String(form.elements.model.value || "").trim();
      if (!model) {
        $("#providerNote").textContent = "暂未读取到可用的官方免费生图模型，请重试或切换其他图片模型供应商。";
        return;
      }
      const generation = providerEditorGeneration;
      const button = $('button[type="submit"]', form);
      providerSaveBusy = true;
      beginProviderMutation();
      button.disabled = true;
      button.textContent = "正在保存免费图片模型…";
      $("#providerNote").textContent = "正在绑定官方 Sub2 免费生图模型…";
      try {
        const data = await api("add_free_model", model, "image");
        freeImageCatalog = null;
        upsertSavedProvider({...data, is_free: true});
        await refreshProviderServices("免费生图模型已添加", {
          confirmed: (item) => item.id === data.id,
        });
        if (generation === providerEditorGeneration && state.providerScreen === "editor") {
          markProviderClean("已保存");
          showProviderOverview(true);
        }
      } catch (error) {
        reportError(error);
        if (generation === providerEditorGeneration) $("#providerNote").textContent = error.message;
      } finally {
        providerSaveBusy = false;
        finishProviderMutation();
        if (generation === providerEditorGeneration && state.providerScreen === "editor") {
          syncFreeImageEditorState();
        }
      }
      return;
    }
    if (!requiredValues(form)) return;
    const generation = providerEditorGeneration;
    const submitted = Object.fromEntries(new FormData(form));
    const button = $('button[type="submit"]', form);
    const originalText = button.textContent;
    providerSaveBusy = true;
    beginProviderMutation();
    button.disabled = true;
    button.textContent = "正在保存并应用…";
    $("#providerNote").textContent = "正在更新统一模型配置…";
    try {
      const values = {...submitted};
      if (values.service_kind === "chat") {
        values.thinking_enabled = form.elements.thinking_enabled.checked;
      } else {
        delete values.thinking_enabled;
      }
      if (values.service_kind === "chat") {
        values.modalities = "text,image,audio";
      } else {
        values.modalities = inferProviderModalities(values.service_kind, values.model).join(",");
      }
      const data = await api("save_provider", values);
      acceptSavedProvider(data, submitted, generation);
      await refreshProviderServices("模型已保存", {confirmed: (item) => item.id === data.id});
      if (generation === providerEditorGeneration && state.providerScreen === "editor") {
        if (state.providerDirty) {
          $("#providerNote").textContent = "提交时的配置已保存；之后的修改仍未保存，请再次保存。";
        }
      }
    } catch (error) {
      reportError(error);
      if (generation === providerEditorGeneration) $("#providerNote").textContent = error.message;
    } finally {
      providerSaveBusy = false;
      button.disabled = false;
      finishProviderMutation();
      if (generation === providerEditorGeneration && state.providerScreen === "editor") {
        renderProviderSaveIntent(
          providerWillBeDefault(form.elements.service_kind.value, form.elements.provider_id.value),
          form.elements.service_kind.value,
        );
      } else if (state.providerScreen === "overview") button.textContent = originalText;
    }
  }

  function providerPresetFor(service) {
    if (!service) return "deepseek";
    // Model names are also used by relays; only an official endpoint gets a brand.
    const host = providerEndpointHost(service.api_base);
    return (state.bootstrap?.provider_presets || []).find((preset) =>
      host && (providerIconFiles[preset.id] || preset.id === "siliconflow") && providerEndpointHost(preset.api_base) === host,
    )?.id || "custom";
  }

  function providerEndpointHost(apiBase) {
    try {
      const endpoint = new URL(String(apiBase || ""));
      return endpoint.protocol === "https:" && !endpoint.username && !endpoint.password
        ? endpoint.host.toLowerCase() : "";
    } catch (_) { return ""; }
  }

  function providerIconMarkup(presetId) {
    const file = providerIconFiles[presetId];
    return file
      ? `<img src="assets/provider-${file}" alt="" width="24" height="24">`
      : icon("i-grid");
  }

  function syncProviderIcon() {
    const form = $("#providerForm");
    const target = $("#providerPresetIcon");
    if (!form || !target) return;
    const selected = form.elements.preset.value;
    const actual = providerPresetFor({
      api_base: form.elements.api_base.value,
      service_kind: form.elements.service_kind.value,
    });
    const preset = selected === actual ? selected : "custom";
    if (target.dataset.preset === preset) return;
    target.dataset.preset = preset;
    target.innerHTML = providerIconMarkup(preset);
  }

  function providerChatModalityValue(modalities) {
    const source = Array.isArray(modalities) ? modalities : String(modalities || "").split(",");
    const values = new Set(source.map((item) => String(item).trim().toLowerCase()));
    return ["text", "image", "audio"].filter((item) => values.has(item)).join(",");
  }

  function providerCapabilityLabel(serviceKind) {
    return {embedding: "向量", image: "图片", voice: "语音", rerank: "重排序"}[serviceKind] || "对话";
  }

  function inferProviderModalities(serviceKind, model, declared) {
    if (serviceKind === "embedding") return ["embedding"];
    if (serviceKind === "image") return ["image"];
    if (serviceKind === "voice") return ["audio"];
    const name = String(model || "").trim().toLowerCase();
    const declaredValue = providerChatModalityValue(declared);
    if (declaredValue) return declaredValue.split(",");
    if (name === "grok-4.6") return ["text", "image", "audio"];
    const leaf = name.split("/").pop() || "";
    if (["-v", "vision", "vl", "gemini", "doubao-seed"].some((marker) => leaf.includes(marker))) {
      return leaf.includes("gemini") || leaf.includes("doubao")
        ? ["text", "image", "audio"]
        : ["text", "image"];
    }
    return ["text", "image", "audio"];
  }

  function providerThinkingSupported(apiBase, model) {
    try {
      const endpoint = new URL(String(apiBase || ""));
      const host = endpoint.hostname.toLowerCase();
      const name = String(model || "").trim().toLowerCase();
      const leaf = name.split("/").pop();
      const on = (...domains) => domains.some((domain) => host === domain || host.endsWith(`.${domain}`));
      const deepseek = !/(reasoner|speciale|-r1|r1-)/.test(leaf) && /^(deepseek-chat|deepseek-flash|deepseek-v3|deepseek-v4)/.test(leaf);
      const qwen = /^(qwen3|qwen-3)/.test(leaf) && !/(thinking|qwq)/.test(leaf);
      const glm = /^glm-(?:4\.(?:5|6|7)|5(?:[.\-]|$))/.test(leaf);
      const kimi = /^(kimi-k2\.5|kimi-k2\.6)/.test(leaf);
      const openai = /^gpt-5\.(?:[1-9]|\d{2,})/.test(leaf) && !leaf.includes("pro");
      const claude = /^claude-(?:3\.7|(?:opus|sonnet|haiku)-4(?:[.\-]|$))/.test(leaf);
      const ollama = endpoint.port === "11434" || ["localhost", "127.0.0.1", "[::1]", "::1"].includes(host);
      return (on("xiaomimimo.com") && ["mimo-v2.5", "mimo-v2.5-pro"].includes(leaf))
        || (on("deepseek.com") && deepseek)
        || (on("dashscope.aliyuncs.com") && !leaf.includes("thinking") && (/^qwen-plus/.test(leaf) || qwen || deepseek || kimi || glm))
        || (on("volces.com") && /^(doubao-seed-1-6|doubao-seed-2)/.test(leaf))
        || (on("bigmodel.cn", "z.ai") && glm)
        || (on("siliconflow.cn", "siliconflow.com") && (qwen || deepseek || glm || /^hunyuan-a13b/.test(leaf)))
        || (on("moonshot.cn", "moonshot.ai") && kimi)
        || (on("openrouter.ai") && (qwen || deepseek || glm || kimi || openai || /^gemini-(?:2\.5|3\.8)-flash(?:-lite)?/.test(leaf) || claude))
        || (on("together.xyz", "together.ai") && /^(qwen3\.5|qwen-3\.5|deepseek-v4)/.test(leaf))
        || (on("fireworks.ai") && (qwen || deepseek || glm))
        || (on("groq.com") && /^(qwen3\.6-27b|qwen3\.8-27b)/.test(leaf))
        || (on("cerebras.ai") && leaf === "zai-glm-4.7")
        || (ollama && !leaf.includes("gpt-oss") && /^(qwen3|qwen-3|deepseek-v3\.1|deepseek-r1|glm-4\.7)/.test(leaf))
        || (on("x.ai", "yyslss.online", "xiuxianjyj.xin") && /^(grok-4\.5|grok-4\.6)/.test(leaf))
        || (on("googleapis.com") && /^gemini-(?:2\.5|3\.8)-flash(?:-lite)?/.test(leaf))
        || (on("openai.com", "openai.azure.com", "services.ai.azure.com", "models.inference.ai.azure.com") && openai);
    } catch (_) { return false; }
  }

  function syncProviderThinkingControl(initialValue = null) {
    const form = $("#providerForm");
    const input = form.elements.thinking_enabled;
    if (initialValue !== null) input.checked = Boolean(initialValue);
    input.disabled = false;
    $("#providerThinkingValue").textContent = input.checked ? "已开启" : "已关闭";
  }

  function applyProviderPreset(presetId) {
    const form = $("#providerForm");
    if (!form) return;
    const kind = currentServiceKind();
    clearProviderModels();
    $("#providerModelHint").textContent = "";
    $("#providerNote").textContent = "";
    if (presetId === FREE_IMAGE_PRESET_ID && kind === "image" && !form.elements.provider_id.value) {
      syncProviderIcon();
      syncFreeImageEditorState();
      void loadFreeImageCatalog(false);
      return;
    }
    const preset = presetRecord(presetId);
    if (!preset) {
      syncFreeImageEditorState();
      return;
    }
    form.elements.api_base.value = preset.api_base || "";
    form.elements.model.value = presetDefaultModel(presetId, kind);
    syncProviderIcon();
    syncFreeImageEditorState();
    syncProviderServiceKind();
    if (!form.elements.provider_id.value) {
      $("#apiKeyHint").textContent = "API Key / Token Plan 只保存在本机，不会回显";
    }
  }

  function syncProviderServiceKind() {
    const form = $("#providerForm");
    const kind = currentServiceKind();
    syncProviderKindTabs(kind);
    $("#providerThinkingRow").hidden = kind !== "chat";
    clearProviderModels();
    if (!isFreeImagePreset()) $("#providerModelHint").textContent = "";
    syncProviderThinkingControl();
    syncFreeImageEditorState();
  }

  function selectProviderKind(kind, {forcePreset = false} = {}) {
    if (!KIND_META[kind]) return;
    const form = $("#providerForm");
    if (!form) return;
    const isEditing = Boolean(form.elements.provider_id.value);
    const previousKind = currentServiceKind();
    if (kind === previousKind && !forcePreset) return;
    const wasFreeImage = isFreeImagePreset();
    const wasUntouchedNew = !isEditing && !state.providerDirty && !form.elements.api_key.value;

    form.elements.service_kind.value = kind;
    syncProviderKindTabs(kind);
    if (!isEditing) {
      $("#providerEditorTitle").textContent = KIND_META[kind].title;
    }

    if (forcePreset || wasUntouchedNew || wasFreeImage) {
      const chosen = rebuildPresetSelect(kind, KIND_META[kind].defaultPreset, {isEditing});
      applyProviderPreset(chosen);
      if (!isEditing) {
        if (isFreeImagePreset()) {
          state.providerDirty = false;
          const badge = $("#providerEditorStatus");
          badge.className = "status-badge checking";
          badge.textContent = "免填密钥 · 直接保存";
        } else {
          markProviderClean("尚未保存");
        }
      } else {
        updateProviderDirty();
      }
      return;
    }

    // Preserve user-entered endpoint, model, and API key when switching type mid-edit.
    const currentPreset = form.elements.preset.value;
    rebuildPresetSelect(kind, currentPreset, {isEditing});
    syncProviderIcon();
    syncProviderServiceKind();
    updateProviderDirty();
  }

  function isFactoryProvider(service) {
    return Boolean(
      service?.is_recommended
      && String(service.model || "").toLowerCase() === "grok-4.6"
    );
  }

  function visibleProviderServices() {
    return (state.bootstrap?.providers || []).filter((item) => !isFactoryProvider(item));
  }

  function providerWillBeDefault(serviceKind, providerId = "") {
    if (serviceKind !== "chat") return false;
    const services = visibleProviderServices();
    const selected = services.find((item) => item.id === providerId);
    return !services.some((item) => (item.service_kind || "chat") === "chat")
      || Boolean(selected?.is_default);
  }

  function renderProviderSaveIntent(makeDefault, serviceKind = "chat") {
    if (serviceKind !== "chat") {
      const label = serviceKind === "image" ? "图片模型" : serviceKind === "voice" ? "语音模型" : "向量模型";
      $("#saveProvider").textContent = `保存${label}`;
      return;
    }
    $("#saveProvider").textContent = makeDefault ? "保存并设为回复模型" : "保存模型服务";
  }

  function beginNewProvider(presetId = "deepseek", serviceKind = "") {
    const form = $("#providerForm");
    const resolvedKind = KIND_META[serviceKind]
      ? serviceKind
      : (activeProviderFilter !== "all" && KIND_META[activeProviderFilter] ? activeProviderFilter : "chat");
    const resolvedPreset = serviceKind
      ? (presetId || KIND_META[resolvedKind].defaultPreset)
      : (resolvedKind === "chat" ? (presetId || "deepseek") : KIND_META[resolvedKind].defaultPreset);
    form.reset();
    form.elements.provider_id.value = "";
    form.elements.service_kind.value = resolvedKind;
    syncProviderKindTabs(resolvedKind);
    const chosen = rebuildPresetSelect(resolvedKind, resolvedPreset, {isEditing: false});
    $("#providerEditorTitle").textContent = KIND_META[resolvedKind].title;
    $("#apiKeyHint").textContent = "API Key / Token Plan 只保存在本机，不会回显";
    $("#testProvider").hidden = true;
    $("#deleteProvider").hidden = true;
    $("#providerNote").textContent = "";
    showProviderEditor();
    applyProviderPreset(chosen);
    if (isFreeImagePreset()) {
      state.providerDirty = false;
      const badge = $("#providerEditorStatus");
      badge.className = "status-badge checking";
      badge.textContent = "免填密钥 · 直接保存";
    } else {
      renderProviderSaveIntent(
        providerWillBeDefault(form.elements.service_kind.value, ""),
        form.elements.service_kind.value,
      );
      markProviderClean("尚未保存");
    }
  }

  function beginNewProviderForKind(serviceKind) {
    const kind = KIND_META[serviceKind] ? serviceKind : "chat";
    beginNewProvider(KIND_META[kind].defaultPreset, kind);
  }

  function editProvider(providerId) {
    const service = (state.bootstrap?.providers || []).find((item) => item.id === providerId);
    if (!service) { beginNewProvider(); return; }
    const form = $("#providerForm");
    const kind = KIND_META[service.service_kind] ? service.service_kind : "chat";
    form.elements.provider_id.value = service.id;
    form.elements.service_kind.value = kind;
    syncProviderKindTabs(kind);
    rebuildPresetSelect(kind, providerPresetFor(service), {isEditing: true});
    $("#providerThinkingRow").hidden = kind !== "chat";
    form.elements.api_base.value = service.api_base || "";
    form.elements.model.value = service.model || "";
    form.elements.api_key.value = "";
    syncProviderIcon();
    syncFreeImageEditorState();
    syncProviderThinkingControl(service.thinking_enabled !== false);
    clearProviderModels();
    $("#providerModelHint").textContent = "";
    $("#providerEditorTitle").textContent = service.name;
    $("#apiKeyHint").textContent = service.api_key_configured ? "已安全保存；留空不会覆盖" : "尚未配置 API Key / Token Plan";
    $("#testProvider").hidden = !service.configured;
    $("#deleteProvider").hidden = false;
    $("#providerNote").textContent = "";
    renderProviderSaveIntent(Boolean(service.is_default), service.service_kind || "chat");
    markProviderClean("已保存");
    showProviderEditor();
  }

  function setProviderFilter(filterKind) {
    activeProviderFilter = filterKind === "all" || KIND_META[filterKind] ? filterKind : "all";
    renderProviderServices();
  }

  function openModelServicesForKind(kind) {
    const targetKind = KIND_META[kind] ? kind : "chat";
    const hasConfigured = visibleProviderServices().some(
      (item) => (item.service_kind || "chat") === targetKind,
    );
    activeProviderFilter = targetKind;
    renderProviderServices();
    if (!hasConfigured) {
      beginNewProviderForKind(targetKind);
    }
  }

  const cardSignatures = new WeakMap();

  function setText(node, text) {
    if (node.textContent !== text) node.textContent = text;
  }

  function createProviderCard(item) {
    const card = document.createElement("article");
    card.className = "provider-service";
    card.dataset.providerCard = item.id;
    card.dataset.motionKey = "provider:" + item.id;
    card.innerHTML = `
      <header class="provider-card-header">
        <div class="provider-card-title">
          <span class="provider-logo provider-brand-logo" aria-hidden="true"></span>
          <div class="provider-service-copy"><strong></strong><span class="provider-card-host"></span></div>
        </div>
        <div class="provider-card-status-row">
          <details class="provider-card-menu">
            <summary title="更多操作">${icon("i-more")}</summary>
            <div class="provider-card-menu-popover" role="menu">
              ${item.is_free ? "" : `<button type="button" role="menuitem" data-provider-edit="${escapeHtml(item.id)}">编辑服务</button>`}
              <button class="danger" type="button" role="menuitem" data-provider-delete="${escapeHtml(item.id)}">删除服务</button>
            </div>
          </details>
        </div>
      </header>
      <div class="provider-service-body">
        <div class="provider-card-tags">
          <span class="provider-kind-tag"></span>
          <span class="provider-card-status" tabindex="-1"></span>
          <span class="provider-key-missing">缺少 API Key / Token Plan</span>
        </div>
      </div>
      <footer class="provider-service-actions">
        ${item.is_free ? "" : `<button class="provider-card-action" type="button" data-provider-edit="${escapeHtml(item.id)}">${icon("i-edit")}编辑</button>`}
        <button class="provider-card-action" type="button" data-provider-test="${escapeHtml(item.id)}">${icon("i-zap")}<span class="action-label">测试</span></button>
        <button class="provider-card-action primary" type="button">${icon("i-check")}<span class="action-label"></span></button>
        <button class="provider-card-action danger" type="button" data-provider-delete="${escapeHtml(item.id)}" aria-label="删除服务" title="删除服务">${icon("i-trash")}<span>删除</span></button>
        <span class="provider-card-test" role="status"><span class="provider-test-label"></span></span>
      </footer>`;
    return card;
  }

  function providerCardIdentity(service) {
    return {
      host: service.is_free ? "" : providerEndpointHost(service.api_base),
      preset: providerPresetFor(service),
    };
  }

  function patchProviderCard(card, item) {
    const kind = item.service_kind || "chat";
    const {host, preset} = providerCardIdentity(item);
    const active = Boolean(item.is_default || item.is_default_embedding);
    const statusText = active ? (item.is_default_embedding ? "默认向量" : "使用中")
      : item.configured ? "备用" : "待完善";
    const signature = JSON.stringify([item.name, item.model || item.name, kind, host, preset, statusText,
      Boolean(item.configured), Boolean(item.is_free), Boolean(item.thinking_enabled)]);
    if (cardSignatures.get(card) === signature) return;

    card.classList.toggle("active", active);
    const logo = $(".provider-logo", card);
    if (logo.dataset.preset !== preset) {
      logo.dataset.preset = preset;
      logo.innerHTML = providerIconMarkup(preset);
    }
    setText($(".provider-service-copy strong", card), item.model || item.name);
    const endpoint = $(".provider-card-host", card);
    if (endpoint.title !== host) {
      endpoint.title = host;
      setText(endpoint, host);
    }
    const summary = $("summary", card);
    const label = `打开 ${item.name} 操作菜单`;
    if (summary.getAttribute("aria-label") !== label) summary.setAttribute("aria-label", label);
    const tag = $(".provider-kind-tag", card);
    if (tag.dataset.providerKind !== kind) tag.dataset.providerKind = kind;
    setText(tag, item.is_free ? (kind === "image" ? "免费生图" : "免费对话") : providerCapabilityLabel(kind));
    const status = $(".provider-card-status", card);
    const statusClass = "provider-card-status " + (active ? "active" : item.configured ? "ready" : "incomplete");
    if (status.className !== statusClass) status.className = statusClass;
    setText(status, statusText);
    const missing = $(".provider-key-missing", card);
    if (missing.hidden !== Boolean(item.configured)) missing.hidden = Boolean(item.configured);

    let thinking = $(".provider-thinking-switch", card);
    if (kind === "chat") {
      if (!thinking) {
        $(".provider-service-body", card).insertAdjacentHTML("beforeend", `
          <div class="provider-thinking-control"><span><strong>思考模式</strong></span>
            <button class="provider-thinking-switch" type="button" role="switch" data-provider-thinking="${escapeHtml(item.id)}"><span aria-hidden="true"></span></button>
          </div>`);
        thinking = $(".provider-thinking-switch", card);
      }
      const name = item.name + "思考模式";
      if (thinking.getAttribute("aria-label") !== name) thinking.setAttribute("aria-label", name);
      const checked = String(Boolean(item.thinking_enabled));
      if (thinking.getAttribute("aria-checked") !== checked) thinking.setAttribute("aria-checked", checked);
    } else thinking?.parentElement.remove();

    const action = $(".provider-card-action.primary", card);
    const canSwitch = kind === "chat" || kind === "embedding";
    action.hidden = !canSwitch;
    delete action.dataset.providerDefault;
    delete action.dataset.providerEmbeddingDefault;
    if (canSwitch && !active) {
      action.dataset[kind === "embedding" ? "providerEmbeddingDefault" : "providerDefault"] = item.id;
    }
    setText($(".action-label", action), kind === "embedding" ? "设为默认" : "切换使用");
    cardSignatures.set(card, signature);
  }

  function updateProviderFilterBar(items) {
    const counts = {all: items.length, chat: 0, image: 0, embedding: 0, voice: 0};
    items.forEach((item) => {
      const kind = KIND_META[item.service_kind] ? item.service_kind : "chat";
      counts[kind] += 1;
    });
    const labels = {all: "全部", chat: "聊天模型", image: "图片模型", embedding: "向量模型", voice: "语音模型"};
    $$("#providerKindFilter [data-provider-filter]").forEach((button) => {
      const key = button.dataset.providerFilter;
      const active = key === activeProviderFilter;
      button.classList.toggle("active", active);
      button.setAttribute("aria-selected", String(active));
      const count = counts[key] ?? 0;
      const text = count > 0 || key === "all"
        ? `${labels[key]} <span class="kind-count">${count}</span>`
        : labels[key];
      if (button.innerHTML !== text) button.innerHTML = text;
    });
  }

  function renderProviderServices() {
    const list = $("#providerServiceList");
    const items = visibleProviderServices();
    const scroller = $(".content-scroll");
    const pageTop = scroller.scrollTop;
    const status = $("#providerStatus");
    const current = items.find((item) => item.is_default);
    const badge = "status-badge " + (current ? "success" : "checking");
    if (status.className !== badge) status.className = badge;
    setText(status, `${items.length} 项服务`);
    updateProviderFilterBar(items);
    providerGridMotion ??= window.managerMotion?.trackGrid(list);

    if (!items.length) {
      if (!$(".provider-empty-state", list)) {
        list.innerHTML = `<div class="provider-empty-state">
          <div class="provider-empty-visual" aria-hidden="true"><span></span><i></i><span></span></div>
          <h3>还没有模型服务</h3>
          <div class="provider-empty-actions">
            <button class="button primary" type="button" data-provider-create>新建聊天模型</button>
            <button class="button secondary" type="button" data-provider-create-kind="image">新建图片模型</button>
            <button class="button secondary" type="button" data-provider-create-kind="embedding">新建向量模型</button>
          </div>
        </div>`;
      }
    } else {
      let grid = $(".provider-service-cards", list);
      if (!grid) {
        list.innerHTML = `
          <div class="provider-list-toolbar">
            <div class="provider-toolbar-summary"><span class="provider-toolbar-dot" aria-hidden="true"></span><strong></strong></div>
            <div class="provider-batch-actions"><button class="button secondary small" type="button" data-provider-test-all>测试所有模型</button><span class="provider-batch-status" role="status"></span></div>
          </div>
          <div class="provider-service-cards">
            <button class="provider-add-card" type="button" data-motion-key="provider-add" data-provider-create>
              <span class="provider-add-icon" aria-hidden="true">${icon("i-plus")}</span>
              <strong>添加模型服务</strong><small>连接其他模型</small>
            </button>
          </div>`;
        grid = $(".provider-service-cards", list);
      }
      const gridTop = grid.scrollTop;
      $(".provider-toolbar-dot", list).classList.toggle("active", Boolean(current));
      setText($(".provider-toolbar-summary strong", list), current ? `${current.model || current.name} 正在回复` : "请选择回复模型");

      // The server may put the new default first. Keep mounted cards in their original slots.
      const existing = new Map($$("[data-provider-card]", grid).map((card) => [card.dataset.providerCard, card]));
      const add = $(".provider-add-card", grid);
      const addMeta = KIND_META[activeProviderFilter];
      setText($("strong", add), addMeta ? addMeta.addLabel : "添加模型服务");
      setText($("small", add), addMeta ? addMeta.addHint : "选择聊天、图片或向量模型");
      for (const item of items) {
        const card = existing.get(item.id) || createProviderCard(item);
        patchProviderCard(card, item);
        const kind = item.service_kind || "chat";
        const shouldHide = activeProviderFilter !== "all" && kind !== activeProviderFilter;
        if (card.hidden !== shouldHide) card.hidden = shouldHide;
        if (!card.parentNode) grid.insertBefore(card, add);
        existing.delete(item.id);
      }
      for (const card of existing.values()) card.remove();
      providerTests.refresh();
      if (grid.scrollTop !== gridTop) grid.scrollTop = gridTop;
    }
    providerGridMotion?.refresh();
    if (scroller.scrollTop !== pageTop) scroller.scrollTop = pageTop;
    renderHomeSetupAlerts();
  }

  async function switchDefaultProvider(providerId, button, embedding) {
    if (button.disabled || providerMutationBusy) return;
    const flag = embedding ? "is_default_embedding" : "is_default";
    const label = $(".action-label", button);
    const original = label.textContent;
    const focused = document.activeElement === button;
    beginProviderMutation();
    button.disabled = true;
    label.textContent = "切换中…";
    try {
      // api already shows the bridge receipt. Only supplement pending setup instructions.
      const result = embedding
        ? await api("set_default_embedding_provider", providerId)
        : await api("set_default_provider", providerId);
      if (result.id !== providerId) throw new Error("未能确认切换结果，请重新读取模型列表。");
      applyProviderServices(state.bootstrap.providers.map((item) => ({...item, [flag]: item.id === result.id})));
      if (embedding && result.apply_state === "pending_enable") toast("启用长期记忆后使用默认向量模型。");
      if (embedding && result.apply_state === "pending_setup") toast("长期记忆准备就绪后使用默认向量模型。");
      await refreshProviderServices(embedding ? "默认向量模型已切换" : "回复模型已切换", {
        confirmed: (item) => item.id === providerId && item[flag],
      });
    } catch (error) {
      reportError(error);
    } finally {
      button.disabled = false;
      setText(label, original);
      finishProviderMutation();
      if (focused && document.activeElement === document.body && button.isConnected) {
        const card = button.closest("[data-provider-card]");
        const target = card.classList.contains("active") ? $(".provider-card-status", card) : button;
        target.focus({preventScroll: true});
      }
    }
  }

  function setProviderDefault(providerId, button) {
    return switchDefaultProvider(providerId, button, false);
  }

  function setDefaultEmbeddingProvider(providerId, button) {
    return switchDefaultProvider(providerId, button, true);
  }

  async function discoverProviderModels() {
    const form = $("#providerForm");
    const button = $("#discoverProviderModels");
    if (button.disabled) return;
    const generation = ++providerModelDiscoveryGeneration;
    const values = Object.fromEntries(new FormData(form));
    const current = () => generation === providerModelDiscoveryGeneration
      && state.activePage === "settings" && state.settingsSection === "model"
      && state.providerScreen === "editor"
      && ["provider_id", "preset", "service_kind", "api_base", "api_key"].every(
        (name) => form.elements[name].value === values[name],
      );
    const original = button.textContent;
    resetProviderModelDiscovery = () => { button.disabled = false; button.textContent = original; };
    button.disabled = true;
    button.textContent = "读取中…";
    $("#providerModelHint").textContent = "正在验证地址和密钥，并读取模型列表…";
    try {
      const data = await api("discover_provider_models", values);
      if (!current()) return;
      if (typeof data.api_base === "string" && data.api_base !== form.elements.api_base.value) {
        form.elements.api_base.value = data.api_base;
        updateProviderDirty();
      }
      const items = Array.isArray(data.items) ? data.items : [];
      const deduped = [...new Set(items.map((model) => String(model).trim()).filter(Boolean))];
      const kind = values.service_kind || "chat";
      const matcher = kind === "embedding" ? EMBEDDING_MODEL_RE : kind === "image" ? IMAGE_MODEL_RE : null;
      state.providerModels = matcher
        ? [...deduped.filter((m) => matcher.test(m)), ...deduped.filter((m) => !matcher.test(m))]
        : deduped;
      state.providerModelFiltering = false;
      state.providerModelFocus = -1;
      renderProviderModelOptions(true);
      $("#providerModelHint").textContent = `已读取 ${state.providerModels.length} 个模型；可从下方完整列表选择，也可以继续手动填写。`;
    } catch (error) {
      if (!current()) return;
      reportError(error);
      $("#providerModelHint").textContent = error.message;
    } finally {
      if (generation === providerModelDiscoveryGeneration) {
        resetProviderModelDiscovery?.();
        resetProviderModelDiscovery = null;
      }
    }
  }

  function clearProviderModels() {
    providerModelDiscoveryGeneration += 1;
    resetProviderModelDiscovery?.();
    resetProviderModelDiscovery = null;
    state.providerModels = [];
    state.providerModelFiltering = false;
    state.providerModelFocus = -1;
    const options = $("#providerModelOptions");
    const input = $("#providerModelInput");
    if (options) {
      options.innerHTML = "";
      options.hidden = true;
    }
    $("#providerModelCombobox")?.classList.remove("open-above");
    input?.setAttribute("aria-expanded", "false");
  }

  function providerModelMatches() {
    const keyword = state.providerModelFiltering
      ? $("#providerModelInput")?.value.trim().toLocaleLowerCase("zh-CN") || ""
      : "";
    return state.providerModels.filter((model) => !keyword || model.toLocaleLowerCase("zh-CN").includes(keyword));
  }

  function renderProviderModelOptions(open = false) {
    const input = $("#providerModelInput");
    const options = $("#providerModelOptions");
    const combobox = $("#providerModelCombobox");
    if (!input || !options) return;
    const wasExpanded = input.getAttribute("aria-expanded") === "true";
    const items = providerModelMatches();
    state.providerModelFocus = Math.min(state.providerModelFocus, items.length - 1);
    options.innerHTML = items.length ? items.map((model, index) => `
      <button type="button" role="option" aria-selected="${input.value === model}" class="model-option ${state.providerModelFocus === index ? "focused" : ""}" data-model="${escapeHtml(model)}">${escapeHtml(model)}</button>
    `).join("") : '<span class="model-option-empty">没有匹配的模型，可继续手动填写</span>';
    const expanded = open && state.providerModels.length > 0;
    input.setAttribute("aria-expanded", String(expanded));
    if (!expanded) {
      options.hidden = true;
      options.style.maxHeight = "";
      combobox?.classList.remove("open-above");
    } else if (combobox) {
      const triggerRect = input.getBoundingClientRect();
      const scrollOwnerRect = input.closest(".content-scroll")?.getBoundingClientRect();
      const boundaryTop = Math.max(0, scrollOwnerRect?.top ?? 0);
      const boundaryBottom = Math.min(window.innerHeight, scrollOwnerRect?.bottom ?? window.innerHeight);
      const spaceAbove = Math.max(0, triggerRect.top - boundaryTop - 8);
      const spaceBelow = Math.max(0, boundaryBottom - triggerRect.bottom - 8);
      const openAbove = !wasExpanded
        ? (spaceBelow < 220 && spaceAbove > spaceBelow)
        : combobox.classList.contains("open-above");
      const available = openAbove ? spaceAbove : spaceBelow;
      const clamped = Math.max(108, Math.min(248, Math.floor(available)));
      combobox.classList.toggle("open-above", openAbove);
      options.style.maxHeight = `${clamped}px`;
      options.hidden = false;
    } else {
      options.hidden = false;
    }
    if (expanded && state.providerModelFocus >= 0) {
      $(".model-option.focused", options)?.scrollIntoView({block: "nearest"});
    }
  }

  function chooseProviderModel(model) {
    const input = $("#providerModelInput");
    if (!input) return;
    input.value = model;
    input.dispatchEvent(new Event("input", {bubbles: true}));
    state.providerModelFiltering = false;
    state.providerModelFocus = -1;
    renderProviderModelOptions(false);
    input.focus({preventScroll: true});
  }

  function bindProviderModelCombobox() {
    const input = $("#providerModelInput");
    const options = $("#providerModelOptions");
    if (!input || !options) return;
    input.addEventListener("focus", () => {
      state.providerModelFiltering = false;
      state.providerModelFocus = -1;
      renderProviderModelOptions(true);
    });
    input.addEventListener("click", () => {
      if (!options.hidden) return;
      state.providerModelFiltering = false;
      state.providerModelFocus = -1;
      renderProviderModelOptions(true);
    });
    input.addEventListener("input", () => {
      state.providerModelFiltering = true;
      state.providerModelFocus = -1;
      renderProviderModelOptions(true);
    });
    input.addEventListener("keydown", (event) => {
      if (event.isComposing) return;
      if (!["ArrowDown", "ArrowUp", "Enter", "Escape"].includes(event.key)) return;
      if (event.key === "Escape") {
        renderProviderModelOptions(false);
        return;
      }
      const items = providerModelMatches();
      if (!items.length) return;
      if (event.key === "Enter") {
        if (state.providerModelFocus < 0) return;
        event.preventDefault();
        chooseProviderModel(items[state.providerModelFocus]);
        return;
      }
      event.preventDefault();
      const direction = event.key === "ArrowDown" ? 1 : -1;
      state.providerModelFocus = (state.providerModelFocus + direction + items.length) % items.length;
      renderProviderModelOptions(true);
    });
    options.addEventListener("mousedown", (event) => event.preventDefault());
    options.addEventListener("click", (event) => {
      const option = event.target.closest("[data-model]");
      if (option) {
        event.preventDefault();
        chooseProviderModel(option.dataset.model);
      }
    });
    document.addEventListener("click", (event) => {
      if (!event.target.closest("#providerModelCombobox")) renderProviderModelOptions(false);
    });
  }

  function deleteProvider(providerId) {
    const service = (state.bootstrap?.providers || []).find((item) => item.id === providerId);
    if (!service) return;
    const replacementKind = service.is_default ? "chat" : (service.service_kind || "chat");
    const alternatives = (state.bootstrap?.providers || []).filter((item) => item.id !== providerId && item.configured && (item.service_kind || "chat") === replacementKind);
    const references = Array.isArray(service.references) ? service.references : [];
    const needsReplacement = service.is_default || service.is_default_embedding || references.length > 0;
    if (needsReplacement && !alternatives.length) {
      toast("当前模型仍在被机器人或功能使用。请先添加另一个可用模型，再删除它。", "error");
      return;
    }
    const replacementUsers = [...new Set([...(service.is_default ? ["机器人回复"] : []), ...(service.is_default_embedding ? ["长期记忆"] : []), ...references])].join("、");
    confirmAction({
      title: "删除模型服务？",
      subject: {label: "将删除的模型", value: service.name},
      message: needsReplacement
        ? "此模型正在使用中。确认后先切换到下方的接替模型，再删除上方模型。"
        : "仅删除上方模型服务，不会删除功能或聊天记录。",
      confirmText: needsReplacement ? "切换并删除" : "确认删除",
      field: needsReplacement ? {
        label: `删除后，${replacementUsers}改用`,
        type: "select",
        value: alternatives[0]?.id || "",
        options: alternatives.map((item) => ({value: item.id, label: item.name})),
      } : null,
      onConfirm: async (replacementId) => {
        if (providerMutationBusy) throw new Error("模型配置正在更新，请稍后重试。");
        beginProviderMutation();
        try {
          await api("delete_provider", providerId, replacementId || "");
          providerTests.invalidate(providerId);
          applyProviderServices(state.bootstrap.providers
            .filter((item) => item.id !== providerId)
            .map((item) => item.id === replacementId ? {
              ...item,
              is_default: service.is_default || item.is_default,
              is_default_embedding: service.is_default_embedding || item.is_default_embedding,
              references: [...new Set([...(item.references || []), ...references])],
            } : item));
          markProviderClean();
          showProviderOverview(true);
          toast("模型服务已删除。");
          await refreshProviderServices("模型服务已删除");
        } finally { finishProviderMutation(); }
      },
    });
  }

  async function setProviderThinking(providerId, button) {
    const service = (state.bootstrap?.providers || []).find((item) => item.id === providerId);
    if (!service || button.disabled || providerMutationBusy) return;
    beginProviderMutation();
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    try {
      const result = await api("set_provider_thinking", providerId, !service.thinking_enabled);
      providerTests.invalidate(providerId);
      applyProviderServices(state.bootstrap.providers.map((item) => item.id === result.id ? {
        ...item, thinking_enabled: result.thinking_enabled,
        thinking_supported: result.thinking_supported ?? item.thinking_supported,
      } : item));
      await refreshProviderServices("思考模式已保存");
    } catch (error) {
      reportError(error);
    } finally {
      button.disabled = false;
      button.removeAttribute("aria-busy");
      finishProviderMutation();
    }
  }

  function deleteSelectedProvider() {
    deleteProvider($("#providerForm").elements.provider_id.value);
  }

  return {
    addFreeModel,
    applyProviderPreset,
    beginNewProvider,
    beginNewProviderForKind,
    bindProviderModelCombobox,
    clearProviderModels,
    clearProviderTest,
    deleteProvider,
    deleteSelectedProvider,
    discoverProviderModels,
    editProvider,
    guardProviderDraft,
    isProviderSaving: () => providerSaveBusy || providerMutationBusy || providerReadBusy || providerTests.isBusy(),
    inferProviderModalities,
    loadFreeImageCatalog,
    openModelServicesForKind,
    openProviderPortal,
    providerCapabilityLabel,
    providerThinkingSupported,
    reloadProviderServices,
    renderProviderServices,
    requestProviderOverview,
    saveProvider,
    selectProviderKind,
    setProviderDefault,
    setProviderFilter,
    setProviderThinking,
    showProviderOverview,
    syncProviderServiceKind,
    syncProviderThinkingControl,
    testSelectedProvider,
    testProviderCard: providerTests.testProviderCard,
    testAllProviders: providerTests.testAllProviders,
    setDefaultEmbeddingProvider,
    updateProviderDirty,
  };
};
