"use strict";

const platforms = {
  bili: ["哔哩哔哩", "B"], xhs: ["小红书", "红"], dy: ["抖音", "抖"],
  ks: ["快手", "快"], wb: ["微博", "微"], tieba: ["百度贴吧", "贴"], zhihu: ["知乎", "知"],
};
const badges = {
  not_configured: "未启用", login_in_progress: "登录中", not_logged_in: "未登录",
  last_check_verified: "上次验证通过", unverified: "待验证",
};
const phases = {
  launching: "正在启动浏览器", waiting_scan: "正在加载登录页", qr_ready: "请用手机扫码",
  checking_session: "正在验证登录结果", success: "登录验证通过", failed: "登录未完成",
  timeout: "扫码已超时", cancelled: "登录已取消",
};
const reasons = {
  no_desktop_session: "账号服务无法打开桌面窗口。可用网页扫码，或在采集机桌面内启动账号服务。",
  qrcode_not_found: "平台没有提供可显示的二维码。允许打开窗口时，可在平台窗口内检查。",
  browser_launch_failed: "浏览器未启动。请在运行服务的环境下执行 media_watch doctor。",
  crawler_setup_failed: "采集环境缺少依赖。请执行 media_watch doctor。",
  relogin_required: "来自其他系统的登录资料已保留并隔离。请重新扫码。",
  profile_unsafe: "登录资料目录不可用，请检查路径和权限。",
  reset_profile_and_relogin: "浏览器无法打开这份旧登录资料。备份后可清除资料并重新登录。",
  node_runtime_unavailable: "账号服务找不到 Node.js。安装 Node.js 后，请在能运行 node --version 的环境中重启服务。",
  post_login_check_failed: "平台没有确认登录成功。请检查手机是否还有确认步骤。",
  login_interaction_required: "平台需要手动验证。请在采集机的桌面会话里打开平台窗口完成验证。",
  timeout: "本次扫码等待已结束。请等下方显示的限制解除后再试。",
  login_unverified: "平台没有确认登录成功。",
  platform_access_restricted: "平台要求验证或限制了访问。请到平台客户端确认账号状态。",
  platform_rate_limit: "请求已到平台限制，请等冷却后再试。",
  platform_paused: "此平台的采集已暂停，请先核对平台状态。",
  platform_cooldown: "此平台还在冷却，请稍后再试。",
  profile_in_use: "登录资料正在使用，请等当前任务结束。",
  profile_locked: "登录资料正在使用，请等当前任务结束。",
  profile_removed: "已清除此平台的本机登录资料。",
  login_in_progress: "请先取消正在进行的登录。",
  profile_removal_failed: "无法清除登录资料，请检查目录权限。",
  local_login_failed: "本机登录流程出错，请执行 media_watch doctor。",
  crawler_exit: "采集器提前退出，请执行 media_watch doctor。",
  crawler_timeout: "加载登录页超时。请检查浏览器环境和采集机网络。",
  guard_unavailable: "无法读取采集限制，请检查数据目录权限。",
  http_budget: "本次登录达到了请求上限，请稍后再试。",
};

const copy = {
  skip: ["跳到主要内容", "Skip to main content"],
  title: ["平台账号", "Platform accounts"],
  sourceNav: ["来源与能力", "Sources and capabilities"],
  description: ["管理 MediaCrawler 登录。API、订阅和浏览器导入见「来源与能力」。", "Manage MediaCrawler sign-ins. See Sources and capabilities for APIs, feeds and browser imports."],
  refresh: ["刷新状态", "Refresh"],
  platforms: ["平台", "Platforms"],
  filterLabel: ["筛选平台", "Filter platforms"],
  all: ["全部", "All"],
  attention: ["待处理", "Needs attention"],
  verified: ["已验证", "Verified"],
  stepOpen: ["打开登录页", "Open sign-in page"],
  stepScan: ["扫码确认", "Scan and confirm"],
  stepVerify: ["验证会话", "Verify session"],
  scan: ["网页扫码", "Show sign-in QR"],
  desktop: ["打开登录窗口", "Open sign-in window"],
  cancel: ["取消登录", "Cancel sign-in"],
  technical: ["技术详情", "Technical details"],
  logout: ["清除登录资料", "Clear saved sign-in"],
  environment: ["采集环境", "Collector environment"],
  qrAlt: ["平台登录二维码", "Platform sign-in QR code"],
  qrHint: ["二维码仅在当前登录会话中有效。", "This QR code is valid only for the current sign-in session."],
  confirmCopy: ["清除后，再次采集可能需要重新登录。", "You may need to sign in again before the next collection."],
  keep: ["保留资料", "Keep sign-in"],
  confirmLogout: ["确认清除", "Clear saved sign-in"],
  loading: ["正在连接本机服务", "Connecting to local service"],
  online: ["本机服务在线", "Local service online"],
  offline: ["连接中断", "Connection lost"],
  offlineDetail: ["无法读取最新状态。请确认账号服务已启动，再刷新。", "Status could not be loaded. Check that the account service is running, then refresh."],
  emptyAttention: ["没有待处理的平台。", "No platforms need attention."],
  emptyVerified: ["还没有验证通过的平台。", "No platforms have been verified."],
  emptyAll: ["采集配置没有提供平台列表。", "The collector did not provide any platforms."],
  never: ["暂无检查记录", "No recorded check"],
  profile: ["本机已保存登录资料", "Sign-in profile saved locally"],
  noProfile: ["暂无本机登录资料", "No local sign-in profile"],
  disabledTitle: ["此平台未启用", "This platform is disabled"],
  disabledHelp: ["在采集配置中启用此平台后，这里就会出现登录入口。", "Enable this platform in the collector configuration to sign in here."],
  ready: ["可以开始登录", "Ready to sign in"],
  readyHelp: ["在网页查看二维码，用对应平台的手机 App 扫码。", "Show the QR code here and scan it with the platform's app."],
  verifiedHelp: ["平台最近一次确认了登录会话。", "The platform accepted the session at the last verification."],
  windowHelp: ["请在采集机弹出的平台窗口完成登录。", "Finish sign-in in the window opened on the collector."],
  openingHelp: ["登录页加载好后会在这里显示二维码。", "The QR code will appear here after the sign-in page loads."],
  scanHelp: ["用对应平台的手机 App 扫码，并在手机上确认。", "Scan with the platform's app and confirm on your phone."],
  otherPage: ["二维码显示在发起这次登录的页面。", "The QR code is shown on the page that started this sign-in."],
  verifyHelp: ["正在向平台确认登录是否成功。", "Checking whether the platform accepted the session."],
  cancelledHelp: ["本次登录已结束。可在平台允许时重新发起。", "This sign-in has ended. You can start again when the platform permits it."],
  pending: ["正在提交操作…", "Submitting…"],
  cancelling: ["正在取消并结束浏览器进程…", "Cancelling and closing the browser…"],
  cleared: ["已清除本机保存的登录资料。", "The local sign-in profile was cleared."],
  actionFailed: ["操作未完成。请确认账号服务仍在运行。", "The action did not finish. Check that the account service is running."],
  environmentNone: ["请使用已启用平台的采集配置启动账号服务。", "Start the account service with a collector configuration that enables platforms."],
  environmentDesktop: ["当前进程可打开桌面窗口。平台要求手动验证时，可以在该窗口完成。", "The service can open a desktop window for platform verification."],
  environmentHeadless: ["当前进程无法打开窗口。仍可尝试网页扫码，需要交互验证时请在采集机桌面启动账号服务。", "The service cannot open a window. You can try web QR sign-in. Start the service from the desktop if the platform needs interaction."],
};

const englishPlatforms = {bili: "Bilibili", xhs: "Xiaohongshu", dy: "Douyin", ks: "Kuaishou", wb: "Weibo", tieba: "Baidu Tieba", zhihu: "Zhihu"};
const englishBadges = ["Disabled", "Signing in", "Signed out", "Last check passed", "Unverified"];
const englishPhases = ["Starting browser", "Loading sign-in page", "Scan with your phone", "Verifying session", "Sign-in verified", "Sign-in incomplete", "Sign-in timed out", "Sign-in cancelled"];
const reasonGroups = {
  no_desktop_session: "Open the account service from the collector's desktop, or try web QR sign-in.",
  qrcode_not_found: "The platform did not provide a usable QR code. Check the sign-in window if available.",
  browser_launch_failed: "The browser did not start. Run media_watch doctor in the service environment.",
  crawler_setup_failed: "A local collector dependency is missing. Run media_watch doctor.",
  relogin_required: "The profile from a different operating system was moved aside. Sign in again.",
  profile_unsafe: "The profile location is unusable. Check its path and permissions.",
  reset_profile_and_relogin: "The browser could not open this legacy profile. Back it up before clearing it and signing in again.",
  node_runtime_unavailable: "Install Node.js and restart the service where node --version works.",
  post_login_check_failed: "The platform did not verify the session. Check for confirmation steps in its app.",
  login_unverified: "The platform did not verify the session.",
  login_interaction_required: "Open the platform's sign-in window on the collector and complete verification there.",
  platform_access_restricted: "The platform restricted access. Check the account in its official app.",
  platform_rate_limit: "The platform limited requests. Wait before trying again.",
  profile_in_use: "Wait for the collection using this profile to finish.",
  profile_locked: "Wait for the collection using this profile to finish.",
  profile_removed: "The local profile was cleared.",
  guard_unavailable: "Check permissions on the collector's data directory.",
  crawler_timeout: "The sign-in page took too long to load. Check the collector's network and browser.",
  http_budget: "This attempt reached its request limit.",
  timeout: "The sign-in window expired. Check the retry time below.",
};
const statusCodes = {
  login_qr_not_found: "qrcode_not_found", login_session_unverified: "post_login_check_failed",
  platform_block_signal: "platform_access_restricted", login_timeout: "timeout", busy: "profile_in_use",
};

const byId = (id) => document.getElementById(id);
const elements = {};
for (const id of ["accounts", "empty", "counts", "connection", "refresh", "language", "service-error",
  "detail-panel", "platform-mark", "detail-title", "checked", "badge", "phase", "countdown", "detail",
  "steps", "qr-area", "hold", "feedback", "scan", "desktop", "cancel", "technical", "technical-code",
  "profile", "logout", "environment", "environment-detail", "confirm", "confirm-title"]) {
  elements[id] = byId(id);
}
const qrImage = new Image(224, 224);
const filters = document.querySelectorAll("[data-filter]");
const activeStates = new Set(["launching", "waiting_scan", "qr_ready", "checking_session"]);
const rows = new Map();
const requests = new Map();
const pending = new Set();
const messages = new Map();
let data, selected, refreshing, confirmation, capabilityData;
let healthy = false;
let filter = "all";
let english = false;
try { english = localStorage.getItem("mw-account-language") === "en"; } catch {}
const text = (key) => copy[key][Number(english)];
const choose = (zh, en) => english ? en : zh;
const nameOf = (platform) => choose(platforms[platform]?.[0], englishPlatforms[platform]) || platform;
const badgeOf = (state) => english ? englishBadges[Object.keys(badges).indexOf(state)] : badges[state];
const phaseOf = (state) => english ? englishPhases[Object.keys(phases).indexOf(state)] : phases[state];

function setText(element, value) {
  if (element.textContent !== value) element.textContent = value;
}

function translatePage() {
  document.documentElement.lang = choose("zh-CN", "en");
  document.title = text("title") + " · Media Watch";
  for (const el of document.querySelectorAll("[data-copy]")) setText(el, text(el.dataset.copy));
  for (const el of document.querySelectorAll("[data-label]")) el.setAttribute("aria-label", text(el.dataset.label));
  qrImage.alt = text("qrAlt");
  elements.language.lang = choose("en", "zh-CN");
  setText(elements.language, choose("English", "中文"));
}

async function request(path, data) {
  const options = { cache: "no-store", signal: AbortSignal.timeout(6000) };
  if (data !== undefined) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  if (!response.ok && data === undefined) throw new Error("Account service unavailable");
  return response.json();
}

function reasonText(reason) {
  const key = statusCodes[reason] || reason;
  return choose(reasons[key], reasonGroups[key]) ||
    choose("请检查采集环境。具体原因可在技术详情中查看。", "Check the collector environment. See technical details for the reason.");
}

function holdText(hold) {
  if (hold.status === "paused") return choose("采集已暂停。请到平台客户端核对账号状态。", "Collection paused. Check your account in the platform app.");
  const labels = {
    cooldown: choose("冷却中", "Cooling down"), platform_interval: choose("距下次可登录", "Next attempt in"),
    platform_hour: choose("本小时次数已用完", "Hourly limit reached"),
    platform_day: choose("今日次数已用完", "Daily limit reached"),
  };
  const label = labels[hold.status === "cooldown" ? hold.status : hold.reason] || choose("暂不可登录", "Sign-in temporarily unavailable");
  const seconds = hold.retry_after_seconds;
  if (!seconds) return label;
  return label + " · " + (seconds < 60 ? seconds + choose(" 秒", " sec") : Math.ceil(seconds / 60) + choose(" 分钟", " min"));
}

const sourceDetails = {
  youtube: ["YouTube", "视频搜索、评论采样", "Video search and sampled comments", "search_youtube / fetch_youtube_comments"],
  reddit: ["Reddit", "跨社区搜索，需有效 OAuth 凭据", "Cross-community search with OAuth credentials", "search_reddit_site"],
  amap: ["高德地图 / AMap", "地点和商户查询", "Place and business lookup", "search_amap_places"],
  reddit_atom: ["Reddit Atom", "跟踪已配置的社区", "Track configured communities", "create_reddit_monitor"],
  youtube_rss: ["YouTube RSS", "跟踪已知频道的新视频", "Track new videos from a known channel", "media_watch poll CONFIG"],
  github_releases: ["GitHub Releases", "跟踪指定公开仓库的发版", "Track releases from selected public repositories", "media_watch poll CONFIG"],
  hacker_news_rss: ["Hacker News RSS", "轮询首页 Feed", "Poll the front-page feed", "media_watch poll CONFIG"],
  rss_atom: ["RSS / Atom", "跟踪已知订阅地址", "Track known feed URLs", "media_watch poll CONFIG"],
  x: ["X / Twitter", "导入浏览器已读的原帖和有限评论", "Import observed posts and sampled comments", "import_browser_observations"],
  wechat: ["微信公众号 / WeChat", "导入已读的公开文章", "Import excerpts from public articles", "import_web_observations"],
  open_web: ["公开网页 / Public web", "导入公开页证据摘录", "Import public-page excerpts", "import_web_observations"],
  agent_reach: ["Agent-Reach", "导入已有结构化结果", "Import existing structured results", "import_agent_reach_result"],
  local_json: ["本地 JSON / Local JSON", "从本地导出文件导入内容和媒体引用", "Import content and media references from local exports", "media_watch ingest FILE"],
};

function capabilityElement(tag, content) {
  const node = document.createElement(tag);
  if (content !== undefined) node.textContent = content;
  return node;
}

function renderCapabilities() {
  const status = byId("capability-status");
  const root = byId("capability-content");
  if (!capabilityData) {
    status.textContent = choose("正在检查本机来源配置…", "Checking local source configuration…");
    return;
  }
  if (capabilityData === "unavailable") {
    status.textContent = choose("无法读取来源清单。可用 MCP 的 get_capabilities 查询。", "Sources unavailable here. Call get_capabilities over MCP.");
    return;
  }
  status.textContent = choose("状态来自账号服务的本机配置。请用 get_capabilities 核对 Hermes 当前连接。",
    "Status reflects this account service. Call get_capabilities from Hermes to check its connection.");
  const {source_catalog: catalog, source_tools: tools, readiness, poller, access_modes: modes} = capabilityData;
  const groups = {
    api: choose("官方 API", "Official APIs"),
    subscription: choose("订阅与定时采集", "Subscriptions and polling"),
    browser: choose("浏览器与外部导入", "Browser and external imports"),
  };
  const grid = capabilityElement("div");
  grid.className = "capability-grid";
  for (const [group, sources] of Object.entries(catalog)) {
    const card = capabilityElement("section");
    const list = capabilityElement("ul");
    card.append(capabilityElement("h3", groups[group]), list);
    for (const id of sources) {
      if (!sourceDetails[id]) continue;
      const [name, zh, en, tool] = sourceDetails[id];
      const row = capabilityElement("li");
      let state = "";
      if (group === "api") {
        const entry = readiness.official_apis[id];
        state = entry.credentials === "missing" ? choose("缺凭据", "Credentials missing") :
          entry.status === "eligible_unverified" ? choose("凭据已配置，待验证", "Configured, unverified") : entry.status;
      } else if (id === "reddit_atom") {
        state = readiness.reddit_atom.communities.length + choose(" 个社区", " communities");
      } else if (id === "github_releases") {
        state = poller.release_sources_registered.length + choose(" 个已登记来源", " registered sources");
      } else if (id === "hacker_news_rss") {
        state = poller.hacker_news_example_registered ? choose("示例来源已登记", "Example source registered") :
          choose("可配置订阅", "Feed may be configured");
      } else if (id === "rss_atom") {
        state = poller.schedules_registered + choose(" 个已登记轮询目标（合计）", " registered poll targets (total)");
      }
      row.append(capabilityElement("strong", name), capabilityElement("p", choose(zh, en)),
        capabilityElement("code", tools[id]?.join(" / ") || tool));
      if (state) row.append(capabilityElement("small", state));
      list.append(row);
    }
    grid.append(card);
  }
  const details = capabilityElement("details");
  details.className = "capability-access";
  details.append(capabilityElement("summary", choose("Hermes 连接与 Ego 技术详情", "Hermes connection and Ego details")));
  const access = capabilityElement("ul");
  access.append(
    capabilityElement("li", choose("本地 stdio MCP 提供研究、监控、媒体处理和证据导入工具。", "Local stdio exposes research, monitoring, media processing, and import tools.")),
    capabilityElement("li", choose("默认 HTTP 读取索引和已有任务。", "Default HTTP reads the index and existing jobs.")),
    capabilityElement("li", choose("Bearer 鉴权额外开放 ", "Bearer authentication also enables ") +
      modes.authenticated_queue.additional_tools.join(", ")),
    capabilityElement("li", choose("Ego 由 Agent 宿主调用。读取原帖后，通过本地 MCP 提交浏览器实际观察到的内容。", "The agent host runs Ego and sends observed content to the local MCP after reading the original page.")),
  );
  details.append(access, capabilityElement("p", choose("实际工具清单", "Actual tool list")),
    capabilityElement("code", "get_capabilities → tool_names"));
  root.replaceChildren(grid, details);
}

async function loadCapabilities() {
  try {
    const result = await request("/capabilities");
    capabilityData = result.source_catalog ? result : "unavailable";
  } catch {
    capabilityData = "unavailable";
  }
  renderCapabilities();
}

function listingStatus(account) {
  if (account.state === "not_configured") return [badgeOf(account.state), "neutral"];
  if (account.session && activeStates.has(account.session.state)) return [badgeOf("login_in_progress"), "active"];
  if (account.login_hold?.status === "paused") return [choose("已暂停", "Paused"), "error"];
  if (account.login_hold?.status === "cooldown") return [choose("冷却中", "Cooling down"), "warn"];
  if (account.state === "last_check_verified") return [badgeOf(account.state), "good"];
  return [badgeOf(account.state), "warn"];
}

function createRow(platform) {
  const li = document.createElement("li");
  const button = document.createElement("button");
  button.className = "account-row";
  button.type = "button";
  button.setAttribute("aria-controls", "detail-panel");
  const mark = document.createElement("span");
  mark.className = "platform-mark";
  mark.setAttribute("aria-hidden", "true");
  mark.textContent = platforms[platform]?.[1] || platform.slice(0, 1);
  const name = document.createElement("span");
  name.className = "row-name";
  const status = document.createElement("span");
  status.className = "row-state";
  button.append(mark, name, status);
  li.append(button);
  elements.accounts.append(li);
  button.onclick = () => {
    selected = platform;
    resetDetail();
    render();
    if (window.matchMedia("(max-width: 730px)").matches || button.matches(":focus-visible")) {
      elements["detail-title"].focus();
    }
    showQR();
  };
  return {li, button, name, status};
}

function clearQR() {
  elements["qr-area"].hidden = true;
  qrImage.remove();
  qrImage.removeAttribute("src");
}

function resetDetail() {
  clearQR();
  elements.technical.open = false;
}

function renderDetail(account, environment) {
  const session = account.session;
  const message = messages.get(selected);
  const active = session && activeStates.has(session.state);
  const enabled = account.state !== "not_configured";
  const hold = !active && account.login_hold;
  const verified = account.state === "last_check_verified";
  const reason = session?.reason || (!active && !verified && account.last_failure) || "";
  const timestamp = account.last_checked_at && new Date(account.last_checked_at);
  setText(elements["detail-title"], nameOf(selected));
  setText(elements["platform-mark"], platforms[selected]?.[1] || selected.slice(0, 1));
  setText(elements.checked, timestamp && !Number.isNaN(timestamp.getTime())
    ? choose("最近检查 ", "Last checked ") + timestamp.toLocaleString(choose("zh-CN", "en"), {hour12: false})
    : text("never"));
  const [label, tone] = listingStatus(account);
  setText(elements.badge, label);
  elements.badge.dataset.tone = tone;
  let title = verified ? phaseOf("success") : text("ready");
  let guidance = verified ? text("verifiedHelp") : text("readyHelp");
  if (!enabled) {
    title = text("disabledTitle");
    guidance = text("disabledHelp");
  } else if (active) {
    title = phaseOf(session.state);
    guidance = text(session.state === "checking_session" ? "verifyHelp" :
      session.mode === "desktop" ? "windowHelp" :
      session.state === "qr_ready" ? (requests.has(selected) ? "scanHelp" : "otherPage") : "openingHelp");
    if (session.state === "waiting_scan" && session.qr_not_found && environment.desktop_window_available) {
      guidance = reasonText("qrcode_not_found");
    }
  } else if (reason) {
    title = phaseOf(session?.state) || phaseOf("failed");
    guidance = reasonText(session?.next_action === "reset_profile_and_relogin" ? session.next_action : reason);
  } else if (session?.state === "cancelled") {
    title = phaseOf("cancelled");
    guidance = text("cancelledHelp");
  } else if (hold && !verified) {
    title = choose("等待平台允许登录", "Sign-in temporarily unavailable");
    guidance = "";
  }
  setText(elements.phase, title);
  setText(elements.detail, guidance);
  const timeLeft = active && Number.isFinite(session.seconds_remaining);
  elements.countdown.hidden = !timeLeft;
  setText(elements.countdown, timeLeft ? choose("会话剩余 ", "Session time left: ") + session.seconds_remaining + choose(" 秒", " sec") : "");
  const progress = !active ? 3 : session.state === "checking_session" ? 2 : session.state === "qr_ready" ? 1 : 0;
  elements.steps.hidden = !active && !verified;
  for (const [index, step] of Array.from(elements.steps.children).entries()) {
    step.dataset.complete = String(index < progress);
    if (index === progress) step.setAttribute("aria-current", "step");
    else step.removeAttribute("aria-current");
  }
  elements.hold.hidden = !hold;
  setText(elements.hold, hold ? holdText(hold) : "");
  elements.feedback.hidden = !message;
  elements.feedback.dataset.tone = message?.reason ? "error" : "good";
  setText(elements.feedback, message ? (message.key ? text(message.key) : reasonText(message.reason)) : "");
  const technical = message?.reason || reason;
  elements.technical.hidden = !technical;
  setText(elements["technical-code"], [technical, message?.action || session?.next_action,
    session?.setup_error_hint].filter(Boolean).join(" · "));
  setText(elements.profile,
    account.profile_status === "profile_incompatible" ? choose("这份资料来自其他操作系统", "Profile from another operating system") :
    account.profile_status === "profile_legacy_unverified" ? choose("旧资料 · 来源系统未知", "Legacy profile · Origin unknown") :
    text(account.profile_present ? "profile" : "noProfile"));
  const blocked = !healthy || pending.has(selected);
  elements.scan.hidden = !enabled || !!active;
  elements.desktop.hidden = !enabled || !!active || !environment.desktop_window_available;
  elements.scan.disabled = elements.desktop.disabled = blocked || !!hold;
  elements.cancel.hidden = !active;
  elements.cancel.disabled = blocked || message?.key === "cancelling";
  elements.logout.hidden = !enabled || !!active || !account.profile_present;
  elements.logout.disabled = blocked;
}

function render() {
  elements.connection.dataset.tone = healthy ? "good" : data ? "error" : "neutral";
  setText(elements.connection, text(healthy ? "online" : data || !elements["service-error"].hidden ? "offline" : "loading"));
  setText(elements["service-error"], text("offlineDetail"));
  if (!data) return;
  const accounts = Object.entries(data.accounts);
  const enabledCount = accounts.filter(([, value]) => value.state !== "not_configured").length;
  const verifiedCount = accounts.filter(([, value]) => value.state === "last_check_verified").length;
  setText(elements.counts, choose("已启用 " + enabledCount + " · 已验证 " + verifiedCount, enabledCount + " enabled · " + verifiedCount + " verified"));
  const shown = accounts.filter(([, value]) => filter === "all" ||
    (filter === "verified" ? value.state === "last_check_verified" :
      value.state !== "not_configured" && (value.state !== "last_check_verified" || value.login_hold?.status === "paused")));
  const displayed = new Set(shown.map(([platform]) => platform));
  if (!displayed.has(selected)) {
    selected = (shown.find(([, value]) => value.session && activeStates.has(value.session.state)) ||
      shown.find(([, value]) => !["not_configured", "last_check_verified"].includes(value.state)) || shown[0])?.[0];
    resetDetail();
  }
  for (const [platform, account] of accounts) {
    if (!rows.has(platform)) rows.set(platform, createRow(platform));
    const row = rows.get(platform);
    row.li.hidden = !displayed.has(platform);
    row.button.setAttribute("aria-current", String(selected === platform));
    setText(row.name, nameOf(platform));
    const [label, tone] = listingStatus(account);
    setText(row.status, label);
    row.status.dataset.tone = tone;
    if (account.session && !activeStates.has(account.session.state) && !pending.has(platform)) {
      requests.delete(platform);
      if (messages.get(platform)?.key === "cancelling") messages.delete(platform);
    }
  }
  elements.empty.hidden = shown.length > 0;
  setText(elements.empty, text({all: "emptyAll", attention: "emptyAttention", verified: "emptyVerified"}[filter]));
  elements["detail-panel"].hidden = !selected;
  if (selected) renderDetail(data.accounts[selected], data.environment);
  elements.environment.hidden = false;
  setText(elements["environment-detail"], text(!data.environment.web_qr_available ? "environmentNone" :
    data.environment.desktop_window_available ? "environmentDesktop" : "environmentHeadless"));
}

async function showQR() {
  const platform = selected;
  const session = data?.accounts[platform]?.session;
  const sessionId = requests.get(platform);
  if (!healthy || document.hidden || !sessionId || session?.session_id !== sessionId || session.state !== "qr_ready") {
    clearQR();
    return;
  }
  try {
    const value = await request("/accounts/" + platform + "/login/status?session_id=" + encodeURIComponent(sessionId));
    if (document.hidden || selected !== platform || requests.get(platform) !== sessionId) return;
    if (!value.qr_png) {
      clearQR();
      return;
    }
    const source = "data:image/png;base64," + value.qr_png;
    if (qrImage.getAttribute("src") !== source) qrImage.src = source;
    if (!qrImage.isConnected) elements["qr-area"].prepend(qrImage);
    elements["qr-area"].hidden = false;
  } catch {
    if (selected === platform && requests.get(platform) === sessionId) clearQR();
  }
}

async function act(platform, action) {
  if (!healthy || pending.has(platform)) return;
  pending.add(platform);
  messages.set(platform, {key: action === "cancel" ? "cancelling" : "pending"});
  if (action === "cancel") {
    requests.delete(platform);
    clearQR();
  }
  render();
  try {
    const body = action === "logout" ? {confirm: platform} : {};
    const result = await request("/accounts/" + platform + "/" + action, body);
    if (action === "login" && result.session_id && result.mode === "web") requests.set(platform, result.session_id);
    if (result.status !== "ok") {
      messages.set(platform, {reason: result.reason, action: result.next_action});
    } else if (action === "logout") messages.set(platform, {key: "cleared"});
    else if (action !== "cancel") messages.delete(platform);
  } catch {
    messages.set(platform, {key: "actionFailed", reason: "transport_error"});
  } finally {
    pending.delete(platform);
    if (refreshing) await refreshing;
    await refresh();
    if (selected === platform && document.activeElement === document.body) elements.phase.focus();
  }
}

async function load() {
  elements.refresh.disabled = true;
  try {
    const result = await request("/accounts");
    if (!result.accounts || !result.environment) throw new Error("Missing account data");
    data = result;
    healthy = true;
    elements["service-error"].hidden = true;
    render();
    await showQR();
  } catch {
    healthy = false;
    elements["service-error"].hidden = false;
    clearQR();
    render();
  } finally {
    elements.refresh.disabled = false;
  }
}

function refresh() {
  if (!refreshing) refreshing = load().finally(() => { refreshing = undefined; });
  return refreshing;
}

for (const button of filters) button.onclick = () => {
  filter = button.dataset.filter;
  for (const other of filters) other.setAttribute("aria-pressed", String(button === other));
  render();
  showQR();
};
for (const [id, action] of Object.entries({scan: "login", desktop: "desktop", cancel: "cancel"})) {
  elements[id].onclick = () => { if (selected) act(selected, action); };
}
elements.logout.onclick = () => {
  confirmation = selected;
  setText(elements["confirm-title"], choose("清除 " + nameOf(selected) + " 的登录资料？", "Clear saved sign-in for " + nameOf(selected) + "?"));
  elements.confirm.returnValue = "";
  elements.confirm.showModal();
};
elements.confirm.addEventListener("close", () => {
  if (elements.confirm.returnValue === "logout" && confirmation) act(confirmation, "logout");
  confirmation = undefined;
});
elements.language.onclick = () => {
  english = !english;
  try { localStorage.setItem("mw-account-language", english ? "en" : "zh"); } catch {}
  translatePage();
  render();
  renderCapabilities();
};
elements.refresh.onclick = () => { refresh(); loadCapabilities(); };
translatePage();
refresh();
renderCapabilities();
loadCapabilities();
window.setInterval(() => { if (!document.hidden) refresh(); }, 2000);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) clearQR();
  else refresh();
});
