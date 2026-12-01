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

const grid = document.querySelector("#accounts");
const template = document.querySelector("#account-card");
const refreshButton = document.querySelector("#refresh");
const serviceError = document.querySelector("#service-error");
const cards = new Map();
const requested = new Map();
const activeStates = new Set(["launching", "waiting_scan", "qr_ready", "checking_session"]);
let refreshing;

async function request(path, data) {
  const options = { cache: "no-store", signal: AbortSignal.timeout(6000) };
  if (data !== undefined) {
    options.method = "POST";
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  return response.json();
}

function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

function reasonText(reason, nextAction) {
  if (!reason) return "";
  return reasons[reason] || ("原因：" + reason + (nextAction ? "。建议：" + nextAction : ""));
}

function localTime(value) {
  if (!value) return "暂无验证记录";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "暂无验证记录" : "最近检查 " + date.toLocaleString("zh-CN", { hour12: false });
}

function holdText(hold) {
  if (!hold) return "";
  if (hold.status === "paused") return "此平台已暂停。请在平台客户端核对账号状态。";
  const labels = {
    cooldown: "冷却中", platform_interval: "距下次可登录", platform_hour: "本小时次数已用完",
    platform_day: "今日次数已用完", platform_rate_limit: "平台限制请求频率",
  };
  const label = labels[hold.status === "cooldown" ? hold.status : hold.reason] || "暂不可登录";
  if (!hold.retry_after_seconds) return label;
  const seconds = hold.retry_after_seconds;
  const remaining = seconds < 60 ? seconds + " 秒" : Math.ceil(seconds / 60) + " 分钟";
  return label + " · " + remaining;
}

function clearQR(card) {
  card.qr.hidden = true;
  card.qr.removeAttribute("src");
}

function createCard(platform) {
  const cardElement = template.content.firstElementChild.cloneNode(true);
  const elements = {};
  for (const name of ["avatar", "badge", "checked", "session", "phase", "countdown", "detail",
    "qr", "hold", "feedback", "scan", "desktop", "cancel", "logout"]) {
    elements[name] = cardElement.querySelector("." + name);
  }
  const [name, mark] = platforms[platform] || [platform, platform.slice(0, 1)];
  setText(cardElement.querySelector("h3"), name);
  setText(elements.avatar, mark);
  elements.scan.onclick = () => act(platform, elements, "login");
  elements.desktop.onclick = () => act(platform, elements, "desktop");
  elements.cancel.onclick = () => act(platform, elements, "cancel");
  elements.logout.onclick = () => {
    if (window.confirm("退出 " + name + " 并清除此平台在本机保存的登录资料？")) {
      act(platform, elements, "logout", { confirm: platform });
    }
  };
  grid.append(cardElement);
  cards.set(platform, elements);
  return elements;
}

async function act(platform, card, action, data = {}) {
  if (card.pending) return;
  card.pending = true;
  for (const name of ["scan", "desktop", "cancel", "logout"]) card[name].disabled = true;
  card.feedback.hidden = true;
  if (action === "cancel") {
    requested.delete(platform);
    clearQR(card);
  }
  try {
    const result = await request("/accounts/" + platform + "/" + action, data);
    if (action === "login" && result.session_id && result.mode === "web") {
      requested.set(platform, result.session_id);
    }
    if (result.reason) {
      setText(card.feedback, reasonText(result.reason, result.next_action));
      card.feedback.hidden = false;
    }
  } catch {
    setText(card.feedback, "操作未能完成。请检查本机账号服务是否正在运行。");
    card.feedback.hidden = false;
  } finally {
    card.pending = false;
    await refresh();
  }
}

async function render(platform, account, environment) {
  const card = cards.get(platform) || createCard(platform);
  const session = account.session;
  const active = session && activeStates.has(session.state);
  const enabled = account.state !== "not_configured";
  const hold = !active && account.login_hold;
  card.badge.dataset.state = account.state;
  setText(card.badge, badges[account.state] || "未知");
  setText(card.checked, localTime(account.last_checked_at));
  card.scan.hidden = !enabled || !!active;
  card.scan.disabled = !!card.pending || !!hold;
  card.desktop.hidden = !enabled || !!active || !environment.desktop_window_available;
  card.desktop.disabled = !!card.pending || !!hold;
  card.cancel.hidden = !active;
  card.cancel.disabled = !!card.pending;
  card.logout.hidden = !enabled || !!active || !account.profile_present;
  card.logout.disabled = !!card.pending;
  card.session.hidden = !session && !account.last_failure;
  setText(card.phase, session ? (phases[session.state] || "等待状态") : "最近一次检查");
  setText(card.countdown, active && session.seconds_remaining !== null ? "本次会话剩余 " + session.seconds_remaining + " 秒" : "");
  const guidance = session && active
    ? (session.state === "qr_ready" ? "扫码后请在手机上确认。" :
      session.mode === "desktop" ? "在采集机打开的窗口内操作。" : "")
    : reasonText(session?.reason || (session?.state === "success" ? "" : account.last_failure), session?.next_action);
  setText(card.detail, guidance);
  setText(card.hold, holdText(hold));
  card.hold.hidden = !hold;
  if (!active) requested.delete(platform);
  const sessionId = requested.get(platform);
  if (!sessionId || !session || session.state !== "qr_ready" || session.session_id !== sessionId) {
    clearQR(card);
    return;
  }

  try {
    const value = await request("/accounts/" + platform + "/login/status?session_id=" + encodeURIComponent(sessionId));
    if (requested.get(platform) !== sessionId || !value.qr_png) {
      clearQR(card);
      return;
    }
    const source = "data:image/png;base64," + value.qr_png;
    if (card.qr.getAttribute("src") !== source) card.qr.setAttribute("src", source);
    card.qr.hidden = false;
  } catch {
    clearQR(card);
  }
}

async function load() {
  refreshButton.disabled = true;
  try {
    const result = await request("/accounts");
    if (!result.accounts || !result.environment) throw new Error("account status unavailable");
    serviceError.hidden = true;
    const environment = result.environment;
    setText(document.querySelector("#environment-title"),
      !environment.web_qr_available ? "还没有启用平台" :
      environment.desktop_window_available ? "网页扫码与桌面窗口可用" : "网页扫码可用 · 账号服务未连接交互桌面");
    setText(document.querySelector("#environment-detail"),
      !environment.web_qr_available ? "请在启动服务时指定已启用平台的采集配置。" :
      "扫码请使用对应平台的手机 App。若平台要求在登录页完成验证，请使用采集机上的桌面窗口。");
    const accounts = Object.entries(result.accounts);
    const enabled = accounts.filter(([, entry]) => entry.state !== "not_configured").length;
    const verified = accounts.filter(([, entry]) => entry.state === "last_check_verified").length;
    setText(document.querySelector("#counts"), "已启用 " + enabled + " 个 · 上次验证通过 " + verified + " 个");
    await Promise.all(accounts.map(([platform, entry]) => render(platform, entry, environment)));
  } catch {
    setText(serviceError, "无法读取最新状态。请确认账号服务仍在运行，再刷新页面。");
    serviceError.hidden = false;
    cards.forEach(clearQR);
  } finally {
    refreshButton.disabled = false;
  }
}

function refresh() {
  if (!refreshing) refreshing = load().finally(() => { refreshing = undefined; });
  return refreshing;
}

refreshButton.onclick = refresh;
refresh();
window.setInterval(refresh, 2000);
