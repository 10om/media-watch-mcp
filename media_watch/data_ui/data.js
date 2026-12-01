"use strict";
const labels = {
  workspace: ["数据控制台", "Data console"], readonly: ["本机索引 · 只读", "Local index · Read only"],
  overview: ["总览", "Overview"], items: ["内容", "Items"], tags: ["标签", "Tags"], tables: ["数据表", "Tables"],
  rubric: ["评分规则", "Rubric"], allRules: ["全部规则", "All rubrics"],
  keyword: ["标题或条目 ID", "Title or item ID"], source: ["来源", "Source"], allSources: ["所有来源", "All sources"],
  tagState: ["打标状态", "Tag status"], allStates: ["所有状态", "Any status"], tagged: ["已打标", "Tagged"],
  untagged: ["未打标", "Untagged"], search: ["筛选", "Filter"], counts: ["来源分布", "Items by source"],
  values: ["价值分布", "Value distribution"], runs: ["最近采集记录", "Recent collection runs"],
  observed: ["最近观测", "Last observed"], title: ["标题", "Title"], author: ["作者", "Author"],
  published: ["发布时间", "Published"], duration: ["时长", "Duration"], value: ["价值", "Value"],
  original: ["打开原文", "Open original"], detail: ["条目详情", "Item details"], back: ["返回列表", "Back to items"],
  coverage: ["覆盖范围", "Coverage"], evidence: ["证据", "Evidence"], queries: ["发现关键词", "Discovery queries"],
  revisions: ["历史版本", "Revisions"], activeTags: ["当前生效标签", "Effective tags"],
  showing: ["当前版本", "Viewing revision"], previous: ["上一页", "Previous"], next: ["下一页", "Next"],
  empty: ["暂无记录", "No records"], loading: ["正在读取索引…", "Reading index…"],
  unavailable: ["无法读取索引。请检查数据库路径并用当前版本初始化或升级。", "Cannot read the index. Check its path and initialize or upgrade it with this release."],
  badRubric: ["请输入有效的评分规则名称。", "Enter a valid rubric name."],
  batches: ["按日打标批次", "Daily assessment batches"], fields: ["标签字段使用量", "Label field usage"],
  labels: ["标签分布", "Label distribution"], sample: ["样本（最多 50 行）", "Sample (up to 50 rows)"],
  rows: ["行数", "Rows"], high: ["高", "High"], medium: ["中", "Medium"], low: ["低", "Low"],
  narrow: ["按规则查看独立评分。选择全部时，每条内容仅计一次。", "Choose a rubric to inspect its scores. Across all rubrics, each item is counted once."],
};
const $ = (selector) => document.querySelector(selector);
const text = (key) => (labels[key] || [key, key])[lang];
let lang = 0;
try {
  lang = localStorage.getItem("mw-data-language") === "en" || (
    !localStorage.getItem("mw-data-language") && !navigator.language.startsWith("zh")
  ) ? 1 : 0;
} catch (_) { /* The page can run without local storage. */ }
const result = $("#result");
const state = { view: "overview", offset: 0, batchOffset: 0, source: "", keyword: "", tagged: "",
  ref: "", snapshot: "", revOffset: 0, evidenceOffset: 0, queryOffset: 0, table: "items" };
let request = 0;
const el = (name, content, className) => {
  const node = document.createElement(name);
  if (content !== undefined) node.textContent = content;
  if (className) node.className = className;
  return node;
};
const stringify = (value) => value == null || value === "" ? "—" :
  typeof value === "object" ? JSON.stringify(value, null, 2) : String(value);
function button(label, callback, className = "") {
  const control = el("button", label, className);
  control.type = "button";
  control.addEventListener("click", callback);
  return control;
}
function link(url) {
  try {
    const parsed = new URL(url);
    if (!["http:", "https:"].includes(parsed.protocol) || parsed.username || parsed.password) return null;
    const anchor = el("a", text("original"));
    anchor.href = parsed.href;
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer";
    return anchor;
  } catch (_) { return null; }
}
function table(headers, rows) {
  if (!rows.length) return el("p", text("empty"), "empty");
  const holder = el("div", undefined, "scroll");
  const t = el("table");
  const head = t.createTHead().insertRow();
  for (const title of headers) {
    const th = el("th", title);
    th.scope = "col";
    head.append(th);
  }
  const body = t.createTBody();
  for (const entries of rows) {
    const row = body.insertRow();
    for (const entry of entries) {
      const td = row.insertCell();
      if (entry instanceof Node) td.append(entry);
      else td.textContent = stringify(entry);
    }
  }
  holder.append(t);
  return holder;
}
function panel(title, ...nodes) {
  const part = el("section", undefined, "panel");
  part.append(el("h2", title), ...nodes);
  return part;
}
function recordTable(records, columns) {
  return table(columns.map((key) => text(key)), records.map((record) => columns.map((key) => record[key])));
}
function stats(entries) {
  const grid = el("div", undefined, "stats");
  for (const [key, value] of entries) {
    const card = el("div", undefined, "stat");
    card.append(el("span", text(key)), el("strong", stringify(value)));
    grid.append(card);
  }
  return grid;
}
function pager(current, next, step, onChange) {
  const wrapper = el("div", undefined, "pagination");
  const prev = button(text("previous"), () => onChange(Math.max(0, current - step)));
  const more = button(text("next"), () => onChange(next));
  prev.disabled = current === 0;
  more.disabled = next == null;
  if (!prev.disabled || !more.disabled) wrapper.append(prev, more);
  return wrapper;
}
function page(field, value) { state[field] = value; render(); }
function overview(data) {
  result.append(stats([["items", data.items], ["tagged", data.tagged], ["untagged", data.untagged],
    ["tags", data.tags], ["observed", data.last_observed]]));
  result.append(el("p", text("narrow"), "empty"));
  const grid = el("div", undefined, "grid");
  grid.append(panel(text("counts"), recordTable(data.sources, ["source", "source_kind", "items", "last_success"])),
    panel(text("values"), table([text("value"), text("items")], data.values.map((v) => [text(v.value), v.items]))));
  result.append(grid, panel(text("runs"), recordTable(data.runs, ["name", "observed_at", "status", "reason"])));
}
function list(data) {
  result.append(panel(text("items"), table(["title", "source", "author", "published", "duration", "value"].map(text),
    data.items.map((item) => {
      const title = button(item.title || item.native_id, () => {
        Object.assign(state, { ref: item.item_ref, snapshot: "", revOffset: 0, evidenceOffset: 0, queryOffset: 0 });
        render();
      }, "text-button");
      const titleCell = el("div");
      titleCell.append(title);
      const original = link(item.url);
      if (original) titleCell.append(el("br"), original);
      return [titleCell, item.source, item.author_name || item.author_id, item.published_at,
        item.duration_s == null ? null : item.duration_s + " s", item.value ? el("span", text(item.value), "value") : null];
    })), pager(state.offset, data.next_offset, 25, (value) => page("offset", value))));
}
function details(data) {
  if (data.status !== "ok") { result.append(el("p", text("empty"), "empty")); return; }
  const top = el("article", undefined, "panel");
  top.append(button(text("back"), () => page("ref", "")), el("h2", data.title || data.native_id, "detail-title"));
  const metadata = el("div", undefined, "metadata");
  for (const value of [data.source, data.native_id, data.author_name || data.author_id, data.published_at,
    data.duration_s == null ? null : data.duration_s + " s", text("showing") + " " + data.snapshot_ref]) {
    if (value != null) metadata.append(el("span", value));
  }
  const original = link(data.url);
  if (original) metadata.append(original);
  top.append(metadata);
  const evidence = panel(text("evidence"));
  for (const [section, entries] of Object.entries(data.evidence)) {
    const group = el("details");
    group.open = ["body", "transcript", "comments"].includes(section);
    group.append(el("summary", section + " · " + entries.length));
    for (const entry of entries) {
      const quote = el("blockquote", entry.text || stringify(entry.value));
      group.append(quote);
      if (entry.text && entry.value) {
        const extra = el("details");
        extra.append(el("summary", "ID: " + entry.id), el("pre", stringify(entry.value)));
        group.append(extra);
      }
    }
    evidence.append(group);
  }
  if (!Object.keys(data.evidence).length) evidence.append(el("p", text("empty"), "empty"));
  evidence.append(pager(state.evidenceOffset, data.next_evidence_offset, 50, (value) => page("evidenceOffset", value)));
  const tagRows = Object.entries(data.tags).flatMap(([rubric, info]) =>
    Object.entries(info).map(([key, label]) => [rubric, key, label.value, label.origin, label.model]));
  result.append(top, evidence, panel(text("coverage"), table(["section", "state", "reason"], Object.entries(data.coverage)
    .map(([name, info]) => [name, info.state, info.reason]))),
    panel(text("activeTags"), table(["rubric", "name", "value", "origin", "model"], tagRows)),
    panel(text("queries"), recordTable(data.queries, ["query", "first_seen", "last_seen"]),
      pager(state.queryOffset, data.next_query_offset, 50, (value) => page("queryOffset", value))),
    panel(text("revisions"), table(["seq", "observed_at", text("title")], data.revisions.map((rev) => [
      button(String(rev.seq), () => { state.evidenceOffset = 0; page("snapshot", rev.seq); }, "text-button"),
      rev.observed_at, rev.title,
    ])), pager(state.revOffset, data.next_offset, 25, (value) => page("revOffset", value))));
}
function tagList(data) {
  result.append(stats([["untagged", data.untagged]]),
    panel(text("labels"), recordTable(data.labels, ["rubric", "model", "origin", "name", "value", "active", "total"]),
      pager(state.offset, data.next_offset, 50, (value) => page("offset", value))),
    panel(text("fields"), recordTable(data.field_usage, ["name", "active", "total"])),
    panel(text("batches"), recordTable(data.batches, ["day", "rubric", "model", "assessed"]),
      pager(state.batchOffset, data.next_batch_offset, 50, (value) => page("batchOffset", value))));
}
const pickSource = $("#source");
const rubricInput = $("#rubric");
function sourceOptions(data) {
  pickSource.length = 1;
  for (const row of data.sources) pickSource.add(new Option(row.source, row.source));
  pickSource.value = state.source;
}
function browseTables(data, summary) {
  const select = el("select");
  for (const [key, count] of Object.entries(summary.tables)) select.add(new Option(key + " (" + count + ")", key));
  select.value = state.table;
  select.setAttribute("aria-label", text("tables"));
  select.addEventListener("change", () => page("table", select.value));
  result.append(panel(text("tables"), select), panel(text("sample"), table(data.columns, data.rows)));
}
async function api(path, args = {}) {
  const params = new URLSearchParams({ rubric: rubricInput.value.trim(), ...args });
  const response = await fetch("/api/" + path + "?" + params, { cache: "no-store" });
  if (!response.ok) throw Error("index");
  return response.json();
}
const statusNode = $("#status");
async function render() {
  const latest = ++request;
  $("#heading").textContent = text(state.ref && state.view === "items" ? "detail" : state.view);
  $("#filters").hidden = state.view !== "items" || !!state.ref;
  for (const node of document.querySelectorAll("[data-view]")) {
    if (node.dataset.view === state.view) node.setAttribute("aria-current", "page");
    else node.removeAttribute("aria-current");
  }
  result.replaceChildren();
  statusNode.removeAttribute("data-error");
  if (!rubricInput.validity.valid) {
    statusNode.textContent = text("badRubric");
    statusNode.setAttribute("data-error", "");
    return;
  }
  statusNode.textContent = text("loading");
  try {
    let draw;
    if (state.view === "overview") {
      const data = await api("summary"); draw = () => overview(data);
    } else if (state.view === "items" && state.ref) {
      const data = await api("item", { ref: state.ref, snapshot: state.snapshot, offset: state.revOffset,
        evidence_offset: state.evidenceOffset, query_offset: state.queryOffset });
      draw = () => details(data);
    } else if (state.view === "items") {
      const params = { offset: state.offset, source: state.source, q: state.keyword, tagged: state.tagged };
      const [data, summary] = await Promise.all([api("items", params), api("summary")]);
      draw = () => { sourceOptions(summary); list(data); };
    } else if (state.view === "tags") {
      const data = await api("tags", { offset: state.offset, batch_offset: state.batchOffset });
      draw = () => tagList(data);
    } else {
      const [data, summary] = await Promise.all([api("table", { name: state.table }), api("summary")]);
      draw = () => browseTables(data, summary);
    }
    if (latest !== request) return;
    statusNode.textContent = "";
    draw();
  } catch (_) {
    if (latest !== request) return;
    statusNode.textContent = text("unavailable");
    statusNode.setAttribute("data-error", "");
  }
}
function language() {
  document.documentElement.lang = lang ? "en" : "zh-CN";
  document.title = "Media Watch · " + text("workspace");
  $("#language").textContent = lang ? "中文" : "English";
  $("#language").lang = lang ? "zh-CN" : "en";
  document.querySelectorAll("[data-i]").forEach((node) => { node.textContent = text(node.dataset.i); });
  document.querySelectorAll("[data-placeholder]").forEach((node) => { node.placeholder = text(node.dataset.placeholder); });
}
$("#language").addEventListener("click", () => {
  lang = 1 - lang;
  try { localStorage.setItem("mw-data-language", lang ? "en" : "zh-CN"); } catch (_) { /* optional preference */ }
  language();
  render();
});
for (const node of document.querySelectorAll("[data-view]")) {
  node.addEventListener("click", () => {
    Object.assign(state, { view: node.dataset.view, ref: "", offset: 0, batchOffset: 0 });
    render();
  });
}
function search() {
  Object.assign(state, { offset: 0, keyword: $("#keyword").value.trim(), source: pickSource.value, tagged: $("#tagged").value });
  render();
}
$("#search").addEventListener("click", search);
$("#keyword").addEventListener("keydown", (event) => { if (event.key === "Enter") search(); });
rubricInput.addEventListener("change", () => {
  state.offset = 0;
  state.batchOffset = 0;
  render();
});
language();
render();
