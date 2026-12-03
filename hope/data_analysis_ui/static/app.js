"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const token = $('meta[name="hope-token"]').content;
const ORIGINAL = "overview_original";
const state = {meta: null, productMeta: null, originalMeta: null, originalLoading: false, product: null, report: "overview", busy: false,
  pages: {}, controls: new Map(), generation: 0, rowsRequest: 0};
const percentKeys = new Set(["calc_roas", "calc_roi_d0", "calc_cum_roi", "calc_roi_d3", "calc_roi_d7", "calc_rr_d1", "calc_rr_d3", "calc_rr_d7", "calc_fill_rate", "calc_show_rate", "calc_ctr"]);
const moneyKeys = new Set(["revenue", "estEarning", "nuERevenue", "cumRevenue", "adsCost", "amount", "calc_cost", "calc_profit", "calc_cpi", "calc_dnu_cpi", "calc_arpu_d0", "calc_event_revenue", "calc_ecpm"]);
const decimalKeys = new Set(["calc_aipu", "calc_aipu_d0", "calc_events_per_user", "calc_avg_duration"]);
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const activeMeta = () => state.report === ORIGINAL ? state.originalMeta : state.productMeta;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function api(path, body) {
  let response;
  try {
    response = await fetch(path, {method: body === undefined ? "GET" : "POST", cache: "no-store",
      headers: {"X-Hope-Token": token, ...(body === undefined ? {} : {"Content-Type": "application/json"})},
      ...(body === undefined ? {} : {body: JSON.stringify(body)})});
  } catch {
    throw {code: "LOCAL_SERVICE_UNAVAILABLE", message: "无法连接本地服务。请确认启动窗口仍在运行，然后刷新页面。"};
  }
  if (!response.ok) {
    const value = await response.json().catch(() => ({}));
    throw value.error || {code: "REQUEST_FAILED", message: "本地请求未完成，请重试。"};
  }
  return response;
}

function showError(error) {
  const box = $("#error");
  box.replaceChildren(element("strong", "", error.code || "ERROR"), element("span", "", error.message || "查询失败，请重试。"));
  box.hidden = false;
}

let toastTimer;
function toast(message) {
  const box = $("#toast");
  box.textContent = message;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, 3600);
}

function connection(status) {
  const box = $("#connection");
  box.className = `connection ${status}`;
  $("span", box).textContent = {connected: "已连接", connecting: "连接中", disconnected: "未连接", verification: "需要验证"}[status] || "未连接";
  $("#connect").replaceChildren(document.createTextNode(state.meta ? "重新连接 " : "连接平台 "), element("span", "", "↗"));
}

function setBusy(busy, stage = "正在查询…") {
  state.busy = busy;
  $("#progress").hidden = !busy;
  $("#progress-text").textContent = stage;
  $("#connect").disabled = busy;
  $("#product").disabled = busy || !state.meta;
  $("#product-search").disabled = busy || !state.meta;
  $("#query-button").disabled = busy || !activeMeta();
  $("#reset").disabled = busy || !state.meta;
  $$("[data-days]").forEach(button => { button.disabled = !activeMeta(); });
}

async function runJob(path, body) {
  $("#error").hidden = true;
  setBusy(true);
  try {
    const submitted = await (await api(path, body)).json();
    while (true) {
      const job = await (await api(`/api/jobs/${submitted.id}`)).json();
      $("#progress-text").textContent = job.stage;
      if (job.status === "error") throw job.error;
      if (job.status === "done") return {id: job.id, result: job.result};
      await sleep(800);
    }
  } finally {
    try { connection((await (await api("/api/status")).json()).connection); } catch { connection("disconnected"); }
    setBusy(false);
  }
}

function initialPage(kind) {
  const meta = state.meta;
  return {start: kind === "logs" ? meta.yesterday : meta.default_start, end: meta.yesterday,
    filters: {}, groups: [...meta.reports[kind].default_groups], limit: 1000, mode: "LATEST",
    result: null, job: null, page: 1, size: 50, search: "", sort: null, desc: false, visible: null, revision: 0,
    productIds: [], rowView: "online", showEvents: false};
}

function renderProducts(search = "") {
  const needle = search.trim().toLocaleLowerCase();
  const choices = state.meta.products.filter(p => `${p.name} ${p.id}`.toLocaleLowerCase().includes(needle));
  const select = $("#product");
  select.replaceChildren();
  if (!choices.length) select.append(new Option("没有匹配的产品", ""));
  for (const product of choices) select.append(new Option(product.name, product.id, false, product.id === state.product));
  if (choices.length && !choices.some(p => p.id === state.product)) {
    const option = new Option("请选择搜索结果", "", true, true);
    option.disabled = true;
    select.prepend(option);
  }
}

async function loadProduct(product) {
  state.product = product;
  state.productMeta = null;
  const generation = ++state.generation;
  for (const kind of Object.keys(state.meta.reports)) {
    if (kind !== ORIGINAL || !state.pages[kind]) state.pages[kind] = initialPage(kind);
  }
  renderPage();
  const {result} = await runJob("/api/options", {product_id: product});
  if (generation !== state.generation) return;
  state.productMeta = result;
  renderPage();
  setBusy(false);
}

async function connect(force = false) {
  connection("connecting");
  try {
    let metadata;
    if (!force) {
      let current = await (await api("/api/meta")).json();
      if (current.active_job) {
        setBusy(true, "等待正在进行的平台请求…");
        let job;
        do { await sleep(800); job = await (await api(`/api/jobs/${current.active_job}`)).json(); } while (job.status === "running");
        current = await (await api("/api/meta")).json();
        setBusy(false);
      }
      if (current.connection === "connected") metadata = current.metadata;
    }
    if (!metadata) metadata = (await runJob("/api/connect", {})).result;
    state.meta = metadata;
    state.originalMeta = null;
    state.pages[ORIGINAL] = initialPage(ORIGINAL);
    $("#timezone").textContent = `平台时区 · UTC${metadata.utc_offset >= 0 ? "+" : ""}${metadata.utc_offset}`;
    const product = metadata.products.some(p => p.id === state.product) ? state.product : metadata.products[0].id;
    renderProducts();
    $("#product").value = product;
    connection("connected");
    await loadProduct(product);
    if (state.report === ORIGINAL) await loadOriginal();
  } catch (error) {
    setBusy(false);
    connection(error.code === "VERIFICATION_REQUIRED" ? "verification" : "disconnected");
    showError(error);
  }
}

async function loadOriginal() {
  if (state.originalMeta || state.originalLoading) return;
  state.originalLoading = true;
  try {
    while (state.busy) await sleep(200);
    if (state.report !== ORIGINAL) return;
    const {result} = await runJob("/api/options", {report: ORIGINAL, product_ids: []});
    state.originalMeta = result;
    if (state.report === ORIGINAL) renderPage();
    setBusy(false);
  } catch (error) { showError(error); }
  finally { state.originalLoading = false; }
}

function originalChoices(key) {
  const page = state.pages[ORIGINAL];
  const options = state.originalMeta?.options[ORIGINAL][key] || [];
  const selected = parent => state.controls.get(parent)?.peek() || (parent === "product_ids" ? page.productIds : page.filters[parent]) || [];
  const matches = options.filter(option => Object.entries(option.parents || {}).every(([parent, values]) => {
    const selection = selected(parent);
    return !selection.length || values.includes("0") || values.includes("-1") || selection.some(v => values.includes(v));
  }));
  return [...new Map(matches.map(o => [o.value, o])).values()];
}

function originalGroup(value, text) {
  const input = element("input");
  input.type = "checkbox"; input.value = value; input.dataset.originalGroup = value;
  input.checked = state.pages[ORIGINAL].groups.includes(value); input.disabled = !activeMeta();
  input.title = `按 ${text} 分组；不控制筛选是否生效`;
  input.setAttribute("aria-label", `按 ${text} 分组`);
  input.addEventListener("change", () => { state.pages[ORIGINAL].revision++; updateScopeCaption(); });
  return input;
}

function makeFilter(spec, values, options) {
  const kind = state.report, page = state.pages[kind];
  const choices = () => typeof options === "function" ? options() : options;
  const wrapper = element("div", "field");
  const inputId = `filter-${state.report}-${spec.key}`;
  const label = element("label", "", spec.label);
  label.htmlFor = inputId;
  const control = element("div", "multi-input");
  const input = element("input");
  input.id = inputId;
  input.autocomplete = "off";
  input.placeholder = "全部";
  input.title = spec.hint || "多个值用逗号分隔，回车添加；也可从选项中选择。";
  input.disabled = !activeMeta();
  control.append(input, element("span", "input-chevron", "⌄"));
  const tokens = element("div", "tokens");
  const menu = element("div", "choice-menu");
  menu.hidden = true;
  let chosen = spec.single ? [] : [...(values || [])];
  if (spec.single) input.value = values || "";
  const lookup = new Map(choices().map(o => [String(o.value), o.label]));
  const resolveValue = value => {
    const option = choices().find(o => o.value === value || o.label === value);
    return option ? option.value : value;
  };
  const changed = () => {
    page.revision++;
    if (kind === ORIGINAL && kind === state.report) {
      const children = {product_ids: ["versions", "accounts", "campaigns", "ad_groups"], buyers: ["accounts", "campaigns", "ad_groups"],
        sources: ["accounts", "campaigns", "ad_groups"], accounts: ["campaigns", "ad_groups"], campaigns: ["ad_groups"]};
      for (const key of children[spec.key] || []) state.controls.get(key)?.set([]);
    }
    if (kind === state.report) updateScopeCaption();
  };
  function renderTokens() {
    tokens.replaceChildren();
    for (const value of chosen) {
      const chip = element("span", "token");
      const text = element("span", "", lookup.get(value) || value);
      text.title = value;
      const remove = element("button", "", "×");
      remove.type = "button";
      remove.setAttribute("aria-label", `移除 ${value}`);
      remove.addEventListener("click", () => { chosen = chosen.filter(v => v !== value); renderTokens(); changed(); });
      chip.append(text, remove); tokens.append(chip);
    }
  }
  function commit() {
    if (spec.single) return;
    const typed = input.value.trim();
    if (!typed) return;
    for (const value of typed.split(/[,，;；\n]+/).map(v => v.trim()).filter(Boolean)) {
      const resolved = String(resolveValue(value));
      if (!chosen.includes(resolved)) chosen.push(resolved);
    }
    input.value = "";
    renderTokens(); changed();
  }
  function showChoices() {
    const needle = input.value.trim().toLocaleLowerCase();
    const pool = choices();
    const matches = pool.filter(o => !chosen.includes(String(o.value)) && `${o.label} ${o.value}`.toLocaleLowerCase().includes(needle));
    menu.replaceChildren();
    if (!matches.length) {
      menu.append(element("small", "", pool.length ? "没有匹配项，可输入值后按回车添加。" : (spec.hint || "输入值后按回车添加，多个值用逗号分隔。")));
    }
    for (const option of matches.slice(0, 60)) {
      const button = element("button", "", option.label);
      button.type = "button";
      button.title = option.value;
      button.addEventListener("click", () => {
        if (spec.single) input.value = option.value;
        else { chosen.push(String(option.value)); input.value = ""; renderTokens(); }
        menu.hidden = true; changed(); input.focus();
      });
      menu.append(button);
    }
    if (matches.length > 60) menu.append(element("small", "", "输入文字搜索更多选项…"));
    menu.hidden = false;
  }
  input.addEventListener("focus", showChoices);
  input.addEventListener("input", () => { changed(); showChoices(); });
  input.addEventListener("keydown", event => {
    if (event.key === "Enter") { event.preventDefault(); commit(); menu.hidden = true; }
    if (event.key === "Escape") menu.hidden = true;
  });
  wrapper.addEventListener("focusout", () => setTimeout(() => {
    if (!wrapper.contains(document.activeElement)) { commit(); menu.hidden = true; }
  }, 120));
  renderTokens();
  wrapper.append(label, control, tokens, menu);
  const set = (values, notify = false) => {
    chosen = [...values]; input.value = ""; renderTokens(); menu.hidden = true; if (notify) changed();
  };
  if (kind === ORIGINAL && spec.key === "product_ids") {
    const actions = element("span", "select-actions");
    for (const [text, all] of [["全选", true], ["清空", false]]) {
      const button = element("button", "", text); button.type = "button"; button.disabled = !activeMeta();
      button.addEventListener("click", () => set(all ? choices().map(o => o.value) : [], true)); actions.append(button);
    }
    label.append(actions);
  }
  return {node: wrapper, set, peek: () => spec.single ? input.value.trim() : [...chosen],
    get: () => { commit(); return spec.single ? input.value.trim() : [...chosen]; }};
}

function saveForm() {
  const page = state.pages[state.report];
  if (!page) return;
  page.start = $("#start-date").value;
  page.end = $("#end-date").value;
  if (state.report === ORIGINAL) page.productIds = state.controls.get("product_ids").get();
  page.filters = Object.fromEntries([...state.controls].filter(([key]) => key !== "product_ids").map(([key, control]) => [key, control.get()]));
  page.groups = $$(state.report === ORIGINAL ? "[data-original-group]:checked" : "#groups input:checked").map(input => input.value);
  page.limit = Number($("#log-limit").value);
  page.mode = $("#log-mode").value;
}

function updateScopeCaption() {
  if (!state.meta || !state.pages[state.report]) return;
  const product = state.meta.products.find(p => p.id === state.product);
  const partial = $("#end-date").value === state.meta.platform_today;
  const page = state.pages[state.report];
  const modified = page.result && (page.revision !== page.resultRevision);
  const appScope = state.report === ORIGINAL ? (() => { const ids = state.controls.get("product_ids")?.peek() || page.productIds; return ids.length ? `已选 ${ids.length} 个 App` : "全部有权限的 App"; })() : `${product?.name || "请选择产品"} · ID ${state.product || "—"}`;
  $("#scope-caption").textContent = `${appScope}${partial ? " · 当日未结束" : ""}${modified ? " · 筛选已变更，请重新查询" : ""}`;
}

function renderPage() {
  const kind = state.report;
  const original = kind === ORIGINAL;
  document.body.classList.toggle("original-page", original);
  $(".product-label").hidden = $(".product-picker").hidden = original;
  const spec = state.meta?.reports[kind];
  $$(".nav-item").forEach(button => button.classList.toggle("active", button.dataset.report === kind));
  if (!spec) return;
  const page = state.pages[kind];
  $("#page-title").replaceChildren(document.createTextNode(spec.title), element("span", "title-dot"));
  $("#breadcrumb-name").textContent = spec.title;
  $("#eyebrow").textContent = spec.eyebrow;
  $("#page-subtitle").textContent = spec.subtitle;
  $("#results-title").firstChild.textContent = original ? "Result " : "数据明细 ";
  $("#column-picker summary").firstChild.textContent = original ? "Custom Column " : "列设置 ";
  $("#metric-note").textContent = `${spec.note} 金额使用平台报表币种，未做汇率转换。`;
  $("#logs-controls").hidden = kind !== "logs";
  $("#advanced").hidden = original;
  $("#original-actions").hidden = !original;
  $("#group-section").hidden = kind === "logs";
  $("#start-date").disabled = $("#end-date").disabled = !activeMeta();
  $("#date-filter-label").replaceChildren(...(original ? [originalGroup("event_date", "Date"), document.createTextNode(" Date")] : [document.createTextNode("平台日期")]));
  updateOriginalButtons();
  $("#start-date").value = page.start;
  $("#end-date").value = page.end;
  $("#start-date").max = $("#end-date").max = state.meta.platform_today;
  $("#log-limit").value = page.limit;
  $("#log-mode").value = page.mode;
  $("#common-filters").replaceChildren();
  $("#advanced-filters").replaceChildren();
  state.controls.clear();
  if (original) {
    const control = makeFilter({key: "product_ids", label: "App", hint: "留空表示全部有权限的 App；可多选。"}, page.productIds, () => originalChoices("products"));
    state.controls.set("product_ids", control);
    $("label", control.node).prepend(originalGroup("product_id", "App"));
    $("#common-filters").append(control.node);
  }
  const nativeGroups = {countries: "country", versions: "app_version_name", brands: "brand", buyers: "user_id", sources: "source",
    accounts: "account_id", campaigns: "campaign_id", ad_groups: "ad_group_id", channels: "channel"};
  for (const field of spec.filters) {
    const choices = original ? () => originalChoices(field.options) : state.productMeta?.options[kind][field.options] || [];
    const control = makeFilter(field, page.filters[field.key], choices);
    state.controls.set(field.key, control);
    if (original) {
      const group = nativeGroups[field.key];
      const label = $("label", control.node);
      label.firstChild.textContent = ` ${spec.groups[group] || field.label}`;
      if (spec.groups[group]) label.prepend(originalGroup(group, spec.groups[group]));
    }
    $(field.advanced ? "#advanced-filters" : "#common-filters").append(control.node);
  }
  $("#groups").replaceChildren();
  for (const [value, text] of Object.entries(spec.groups)) {
    const label = element("label");
    const checkbox = element("input");
    checkbox.type = "checkbox"; checkbox.value = value; checkbox.checked = page.groups.includes(value);
    checkbox.disabled = !activeMeta();
    checkbox.addEventListener("change", () => { page.revision++; updateScopeCaption(); });
    label.append(checkbox, document.createTextNode(text)); $("#groups").append(label);
  }
  $("#table-search").value = page.search;
  $("#page-size").value = page.size;
  updateShortcuts(); updateScopeCaption(); renderResult();
  $("#query-button").disabled = state.busy || !activeMeta();
  $$("[data-days]").forEach(button => { button.disabled = !activeMeta(); });
}

function updateOriginalButtons() {
  const page = state.pages[ORIGINAL];
  if (!page) return;
  $("#show-event").textContent = page.showEvents ? "Hide Event" : "Show Event";
  $("#show-event").setAttribute("aria-pressed", String(page.showEvents));
  $("#show-all").textContent = page.rowView === "all" ? "仅看上线包" : "Show All";
  $("#show-all").setAttribute("aria-pressed", String(page.rowView === "all"));
  $("#row-view-caption").textContent = `当前：${page.rowView === "all" ? "全部包（含下线）" : "上线包"} · 勾选项控制分组，所选值始终用于筛选。`;
}

function updateShortcuts() {
  const start = $("#start-date").value, end = $("#end-date").value;
  $$("[data-days]").forEach(button => {
    const days = Number(button.dataset.days);
    const expectedEnd = days === 0 ? state.meta.platform_today : state.meta.yesterday;
    const expectedStart = days === 0 ? expectedEnd : shiftDay(expectedEnd, -(days-1));
    button.classList.toggle("selected", start === expectedStart && end === expectedEnd);
  });
}

function shiftDay(day, amount) {
  const date = new Date(`${day}T12:00:00Z`);
  date.setUTCDate(date.getUTCDate() + amount);
  return date.toISOString().slice(0, 10);
}

function format(value, key, column) {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "object") return JSON.stringify(value);
  if (typeof value === "boolean") return value ? "true" : "false";
  if (typeof value !== "number") return String(value);
  if (!Number.isFinite(value)) return "—";
  if (column?.format === "percent") return new Intl.NumberFormat("zh-CN", {style: "percent", minimumFractionDigits: column.digits ?? 2, maximumFractionDigits: column.digits ?? 2}).format(value);
  if (column?.digits !== undefined) return new Intl.NumberFormat("zh-CN", {minimumFractionDigits: column.digits, maximumFractionDigits: column.digits}).format(value);
  if (percentKeys.has(key)) return new Intl.NumberFormat("zh-CN", {style: "percent", minimumFractionDigits: 2, maximumFractionDigits: 2}).format(value);
  if (moneyKeys.has(key) || decimalKeys.has(key)) return new Intl.NumberFormat("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2}).format(value);
  if (/Id$|^id$|^eventDate$|^dateTime$|^eventHour$/.test(key)) return String(value);
  return new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 3}).format(value);
}

function displayValue(value, key, result, column) {
  if (key === "eventDate" || key === "dateTime") {
    const text = String(value ?? "");
    return /^\d{8}$/.test(text) ? `${text.slice(0,4)}-${text.slice(4,6)}-${text.slice(6,8)}` : format(value, key);
  }
  const optionKeys = {country: "country", countryCode: "country", userType: "userType", adType: "adType",
    adSource: "adSource", source: "adSource", adUnionId: "placements", adUnionType: "adUnionType", adUnitId: "units",
    adPlatform: "adPlatform", unitId: "local_units", mbrType: "mbrType", productId: "products", userId: "buyers",
    accountId: "accounts", campaignId2: "campaigns", adGroupId2: "ad_groups"};
  const choices = result.labels?.[optionKeys[key]];
  const choice = choices?.find(o => String(o.value) === String(value));
  return choice ? choice.label : format(value, key, column);
}

function renderResult() {
  const page = state.pages[state.report];
  const result = page?.result;
  ++state.rowsRequest;
  $("#data-table thead").replaceChildren();
  $("#data-table tbody").replaceChildren();
  $("#cards").replaceChildren();
  const cards = result?.cards || (state.meta?.reports[state.report].cards || []).map(key => ({key, label: state.meta.labels[key], value: null}));
  for (const card of cards) {
    const clickable = result?.chart_metrics.includes(card.key);
    const node = element("div", `metric-card${clickable ? " clickable" : ""}`);
    const label = element("div", "metric-label", card.label);
    label.append(element("span", "", clickable ? "↗" : "·"));
    node.append(label, element("div", `metric-value${card.value < 0 ? " negative" : ""}`, format(card.value, card.key)),
      element("div", "metric-hint", result ? "平台独立总计" : "等待查询"));
    if (clickable) {
      node.tabIndex = 0; node.setAttribute("role", "button"); node.setAttribute("aria-label", `查看${card.label}趋势`);
      const selectMetric = () => { $("#chart-metric").value = card.key; drawChart(); };
      node.addEventListener("click", selectMetric);
      node.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); selectMetric(); } });
    }
    $("#cards").append(node);
  }
  $("#cards").hidden = cards.length === 0;
  $("#warnings").replaceChildren();
  for (const warning of result?.warnings || []) $("#warnings").append(element("p", "", `ⓘ ${warning}`));
  $("#warnings").hidden = !result?.warnings.length;
  $("#row-count").textContent = (result?.row_count || 0).toLocaleString();
  $("#chart-panel").hidden = !result?.trend.length;
  $("#table-wrap").hidden = !result || (!result.row_count && !result.total);
  $("#empty-state").hidden = !!result && (!!result.row_count || !!result.total);
  $("#pagination").hidden = !result || !result.row_count;
  $("#table-search").disabled = !result;
  $$(".export").forEach(button => { button.disabled = !result; });
  if (!result) {
    $("#updated-at").textContent = "尚未查询 · 本地工作空间";
    $("#column-list").replaceChildren();
    $("#empty-state h3").textContent = "从一次查询开始";
    $("#empty-state p").textContent = "选择产品与日期，查询结果会显示在这里。";
    return;
  }
  $("#empty-state h3").textContent = "这个范围暂无数据";
  $("#empty-state p").textContent = "可以调整日期或筛选条件后重新查询。";
  $("#updated-at").textContent = `查询于 ${new Date(result.fetched_at).toLocaleTimeString("zh-CN")} · ${result.scope.start} — ${result.scope.end}`;
  $("#chart-metric").replaceChildren();
  for (const key of result.chart_metrics) $("#chart-metric").append(new Option(state.meta.labels[key] || key, key));
  drawChart(); renderColumns(); loadRows();
}

function renderColumns() {
  const page = state.pages[state.report];
  if (!page.result) return;
  if (!page.visible) page.visible = new Set(page.result.columns.filter(c => c.visible || (state.report === ORIGINAL && c.event && page.showEvents)).map(c => c.key));
  $("#column-list").replaceChildren();
  for (const column of page.result.columns) {
    const label = element("label");
    const checkbox = element("input");
    checkbox.type = "checkbox"; checkbox.checked = page.visible.has(column.key);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) page.visible.add(column.key); else page.visible.delete(column.key);
      loadRows();
    });
    label.title = column.formula || column.key;
    label.append(checkbox, document.createTextNode(column.label)); $("#column-list").append(label);
  }
}

async function loadRows() {
  const kind = state.report, page = state.pages[kind];
  if (!page?.result || !page.job) return;
  const ticket = ++state.rowsRequest;
  const params = new URLSearchParams({page: page.page, size: page.size, search: page.search, row_view: page.rowView, ...(page.sort ? {sort: page.sort, desc: page.desc ? "1" : "0"} : {})});
  try {
    const data = await (await api(`/api/jobs/${page.job}/rows?${params}`)).json();
    if (ticket !== state.rowsRequest || kind !== state.report) return;
    page.page = data.page;
    const columns = page.result.columns.filter(c => page.visible.has(c.key));
    const head = $("#data-table thead"), body = $("#data-table tbody");
    const header = element("tr");
    header.append(element("th", "", "#"));
    for (const column of columns) {
      const cell = element("th", "", column.label);
      cell.setAttribute("aria-label", column.label);
      cell.setAttribute("aria-sort", page.sort === column.key ? (page.desc ? "descending" : "ascending") : "none");
      cell.title = `${column.formula || column.key} · 点击排序`;
      cell.tabIndex = 0;
      cell.append(element("span", "sort-marker", page.sort === column.key ? (page.desc ? "↓" : "↑") : "↕"));
      const sort = () => { page.desc = page.sort === column.key ? !page.desc : false; page.sort = column.key; page.page = 1; loadRows(); };
      cell.addEventListener("click", sort);
      cell.addEventListener("keydown", event => { if (event.key === "Enter") sort(); });
      header.append(cell);
    }
    head.replaceChildren(header); body.replaceChildren();
    if (kind === ORIGINAL) {
      const main = element("tr", "main-group-header"), cell = element("th", "", "Main");
      cell.colSpan = columns.length + 1; main.append(cell); head.prepend(main);
    }
    function appendRow(row, index, total = false) {
      const tr = element("tr", total ? "total-row" : "");
      tr.append(element("td", "", total ? "合计" : String(index)));
      for (const column of columns) {
        const value = row[column.key];
        const td = element("td", `${typeof value === "string" || typeof value === "object" ? "text" : ""}${typeof value === "number" && value < 0 ? " negative" : ""}`, total && column.key === "eventDate" ? "Total" : displayValue(value, column.key, page.result, column));
        td.title = `${column.formula ? column.formula + " · " : ""}${typeof value === "object" ? JSON.stringify(value) : String(value ?? "")}`;
        tr.append(td);
      }
      if (!total) {
        tr.addEventListener("click", () => {
          const detail = {...row};
          if (typeof detail.params === "string") { try { detail.params = JSON.parse(detail.params); } catch { /* exact text remains */ } }
          $("#row-detail").textContent = JSON.stringify(detail, null, 2);
          $("#row-dialog").showModal();
        });
      }
      body.append(tr);
    }
    if (data.summary) appendRow(data.summary, 0, true);
    data.rows.forEach((row, index) => appendRow(row, (data.page-1)*data.size + index+1));
    const present = !!data.summary || data.unfiltered_total > 0;
    $("#table-wrap").hidden = !present; $("#empty-state").hidden = present;
    $("#pagination").hidden = data.unfiltered_total === 0;
    $("#row-count").textContent = data.unfiltered_total.toLocaleString();
    $("#page-info").textContent = `共 ${data.total.toLocaleString()} 条${page.search ? "匹配记录" : "明细"} · 点击记录查看详情`;
    $("#page-number").textContent = `${data.page} / ${data.pages}`;
    $("#previous").disabled = data.page <= 1;
    $("#next").disabled = data.page >= data.pages;
  } catch (error) { if (ticket === state.rowsRequest) showError(error); }
}

function drawChart() {
  const result = state.pages[state.report]?.result;
  if (!result?.trend.length) return;
  const metric = $("#chart-metric").value;
  $("#chart-legend").textContent = state.meta.labels[metric] || metric;
  $("#chart-range").textContent = `${result.scope.start} — ${result.scope.end}`;
  const points = result.trend.map(row => ({date: String(row[result.date_field]), value: row[metric]}));
  const numeric = points.filter(p => typeof p.value === "number" && Number.isFinite(p.value));
  const chart = $("#chart"); chart.replaceChildren();
  if (!numeric.length) { chart.append(element("div", "empty-state", "该指标暂无可绘制的数据")); return; }
  const ns = "http://www.w3.org/2000/svg";
  const svgNode = (tag, attrs = {}, text) => {
    const node = document.createElementNS(ns, tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const svg = svgNode("svg", {viewBox: "0 0 1000 240", role: "img", "aria-label": `${state.meta.labels[metric] || metric}日期趋势`});
  const left = 68, right = 970, top = 18, bottom = 202;
  let min = Math.min(0, ...numeric.map(p => p.value)), max = Math.max(...numeric.map(p => p.value));
  if (max === min) max = min+1;
  const margin = (max-min)*.08; max += margin; if (min < 0) min -= margin;
  const x = i => points.length === 1 ? (left+right)/2 : left+i*(right-left)/(points.length-1);
  const y = value => bottom-(value-min)/(max-min)*(bottom-top);
  const defs = svgNode("defs"), gradient = svgNode("linearGradient", {id: "trend-fill", x1: "0", y1: "0", x2: "0", y2: "1"});
  gradient.append(svgNode("stop", {offset: "0%", "stop-color": "#7ca46b", "stop-opacity": ".15"}), svgNode("stop", {offset: "100%", "stop-color": "#7ca46b", "stop-opacity": "0"}));
  defs.append(gradient); svg.append(defs);
  for (let i = 0; i <= 4; i++) {
    const value = min+(max-min)*i/4, position = y(value);
    svg.append(svgNode("line", {x1: left, x2: right, y1: position, y2: position, class: "gridline"}), svgNode("text", {x: left-13, y: position+3, "text-anchor": "end"}, format(value, metric)));
  }
  let segment = [];
  function drawSegment() {
    if (!segment.length) return;
    const coordinates = segment.map(p => `${p.x},${p.y}`).join(" ");
    svg.append(svgNode("polygon", {points: `${segment[0].x},${bottom} ${coordinates} ${segment[segment.length-1].x},${bottom}`, fill: "url(#trend-fill)"}),
      svgNode("polyline", {points: coordinates, class: "trend-line"}));
    segment = [];
  }
  points.forEach((point, index) => {
    if (typeof point.value === "number" && Number.isFinite(point.value)) segment.push({x: x(index), y: y(point.value)});
    else drawSegment();
  });
  drawSegment();
  points.forEach((point, index) => {
    if (typeof point.value === "number" && Number.isFinite(point.value)) {
      const circle = svgNode("circle", {cx: x(index), cy: y(point.value), r: points.length < 20 ? 3 : 2, class: "trend-dot"});
      circle.append(svgNode("title", {}, `${point.date}: ${format(point.value, metric)}`)); svg.append(circle);
    }
    if (index % Math.max(1, Math.ceil(points.length/7)) === 0 || index === points.length-1) {
      svg.append(svgNode("text", {x: x(index), y: 229, "text-anchor": "middle"}, `${point.date.slice(4,6)}/${point.date.slice(6,8)}`));
    }
  });
  chart.append(svg);
}

async function query(event) {
  event.preventDefault();
  if (!activeMeta() || state.busy) return;
  saveForm();
  const kind = state.report, page = state.pages[kind], generation = state.generation, revision = page.revision;
  const request = {report: kind, ...(kind === ORIGINAL ? {product_ids: page.productIds} : {product_id: state.product}), start: page.start, end: page.end, groups: page.groups,
    filters: page.filters, ...(kind === "logs" ? {limit: page.limit, mode: page.mode} : {})};
  try {
    const job = await runJob("/api/queries", request);
    if (generation !== state.generation || revision !== page.revision) { toast("查询完成，但筛选已变更，请重新查询。"); return; }
    page.result = job.result; page.job = job.id; page.resultRevision = revision;
    page.page = 1; page.sort = null; page.desc = false; page.visible = null; page.search = "";
    if (kind === state.report) { renderResult(); updateScopeCaption(); }
  } catch (error) { showError(error); }
}

$("#query-form").addEventListener("submit", query);
$("#connect").addEventListener("click", () => connect(true));
$("#product-search").addEventListener("input", event => renderProducts(event.target.value));
$("#product").addEventListener("change", event => { if (event.target.value) loadProduct(event.target.value).catch(showError); });
$("#navigation").addEventListener("click", event => {
  const button = event.target.closest("[data-report]");
  if (!button || !state.meta || button.dataset.report === state.report) return;
  saveForm(); state.report = button.dataset.report; $("#error").hidden = true; renderPage();
  if (state.report === ORIGINAL) loadOriginal();
});
$("#reset").addEventListener("click", () => {
  if (!state.meta) return;
  state.pages[state.report] = initialPage(state.report); renderPage();
});
$("#show-event").addEventListener("click", () => {
  const page = state.pages[ORIGINAL]; if (state.report !== ORIGINAL || !page) return;
  page.showEvents = !page.showEvents;
  if (page.result) {
    if (!page.visible) renderColumns();
    for (const column of page.result.columns.filter(c => c.event)) {
      if (page.showEvents) page.visible.add(column.key); else page.visible.delete(column.key);
    }
    renderColumns(); loadRows();
  }
  updateOriginalButtons();
});
$("#show-all").addEventListener("click", () => {
  const page = state.pages[ORIGINAL]; if (state.report !== ORIGINAL || !page) return;
  page.rowView = page.rowView === "online" ? "all" : "online"; page.page = 1;
  updateOriginalButtons(); loadRows();
});
for (const input of [$("#start-date"), $("#end-date"), $("#log-limit"), $("#log-mode")]) {
  input.addEventListener("change", () => { if (!state.meta) return; state.pages[state.report].revision++; updateShortcuts(); updateScopeCaption(); });
}
$$("[data-days]").forEach(button => button.addEventListener("click", () => {
  if (!state.meta) return;
  const days = Number(button.dataset.days), end = days === 0 ? state.meta.platform_today : state.meta.yesterday;
  $("#end-date").value = end; $("#start-date").value = days === 0 ? end : shiftDay(end, -(days-1));
  state.pages[state.report].revision++; updateShortcuts(); updateScopeCaption();
}));
$("#chart-metric").addEventListener("change", drawChart);
let searchTimer;
$("#table-search").addEventListener("input", event => {
  const kind = state.report, text = event.target.value;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { if (state.report !== kind) return; const page = state.pages[kind]; page.search = text; page.page = 1; loadRows(); }, 250);
});
$("#page-size").addEventListener("change", event => { const page = state.pages[state.report]; page.size = Number(event.target.value); page.page = 1; loadRows(); });
$("#previous").addEventListener("click", () => { state.pages[state.report].page--; loadRows(); });
$("#next").addEventListener("click", () => { state.pages[state.report].page++; loadRows(); });
$("#close-dialog").addEventListener("click", () => $("#row-dialog").close());
$("#row-dialog").addEventListener("click", event => { if (event.target === $("#row-dialog")) $("#row-dialog").close(); });
$$(".export").forEach(button => button.addEventListener("click", async () => {
  const page = state.pages[state.report]; if (!page?.job) return;
  try {
    const response = await api(`/api/jobs/${page.job}/export`, {format: button.dataset.format, row_view: page.rowView});
    const blob = await response.blob();
    const name = /filename="([^"]+)"/.exec(response.headers.get("Content-Disposition") || "")?.[1] || `hope.${button.dataset.format}`;
    const link = document.createElement("a"), url = URL.createObjectURL(blob);
    link.href = url; link.download = name; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast("已导出当前查询的全部返回记录。");
  } catch (error) { showError(error); }
}));
document.addEventListener("click", event => {
  if (!event.target.closest(".field")) $$(".choice-menu").forEach(menu => { menu.hidden = true; });
  if (!event.target.closest(".column-picker")) $("#column-picker").open = false;
});

connect();
// Refresh only the local clock metadata, never the platform report itself.
setInterval(async () => {
  if (!state.meta || state.busy) return;
  try {
    const current = await (await api("/api/meta")).json();
    if (!current.metadata) return;
    for (const key of ["platform_today", "yesterday", "default_start"]) state.meta[key] = current.metadata[key];
    $("#start-date").max = $("#end-date").max = state.meta.platform_today;
    updateShortcuts(); updateScopeCaption(); connection(current.connection);
  } catch { /* A failed clock check does not erase a visible report. */ }
}, 60000);
