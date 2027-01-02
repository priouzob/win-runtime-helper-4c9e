// Chess Assistant Pro - ui/app.js
let bridge = null;
let currentState = {
  mode: "elo_1500",
  custom_elo: 1800,
  stockfish_depth: 16,
  play_as_color: "auto",
  chesscom_username: "",
  active_browser_profile: "default",
  browser_profiles: [],
  account_badges: {},
  sale_statuses: {},
  sale_details: {},
  ollama_model: "qwen2.5:7b-instruct-q4_K_M",
  lc0_weights: "",
  overlay_enabled: true,
  overlay_opacity: 0.90,
  show_threats: true,
  stealth_preset: "balanced",
  maia_hybrid: true,
  exclude_from_capture: true,
  discreet_title: false,
  only_my_turn: false,
  humanize_moves: true,
  target_winrate: 100,
  adaptive_timing: true,
  auto_move: false,
  opening_repertoire_white: "e4",
  opening_repertoire_black: "auto",
  minimize_to_tray: false,
  panic_hidden: false,
  last_tab: "analysis",
  running: false,
  autopilot_profile_id: "default",
  autopilot_time_control: "10",
  autopilot_target_elo: 2000,
  autopilot_target_winrate: 100,
  autopilot_headless: true,
  autopilot_stealth_preset: "balanced",
  autopilot_max_games: 15,
  autopilot_queue_enabled: false,
  autopilot_max_concurrent: 0,
  autopilot_max_relogin_attempts: 3,
  autopilot_pool_excluded: [],
  autopilot_smart_quota_allocation: true,
  autopilot_smart_quota_max_elo: 2200,
  autopilot_auto_publish_on_goal: true,
  autopilot_auto_publish_delay_sec: 60,
  autopilot_g2g_reserve_enabled: true,
  autopilot_g2g_reserve_pct: 20,
  autopilot_calibrate_bullet_rapid: true,
  autopilot_sell_on_opening_loss: true,
  auto_fill_refund_reserve: false,
  refund_reserve_per_tier: 2,
  default_mail_provider: "outlook",
  gaming_mode_enabled: false,
  autopilot_proxy_pool: [],
  autopilot_proxies_enabled: true,
  default_fresh_skill_level: "tournament",
  pool_state: null,
  market_quotas: null,
};
let historyFilter = "all";
let lastGamePayload = null;
let chartHoverSeries = [];
let toastTimer = null;
let lastChesscomElo = null;
let activeDeliveryPid = "";

function openDeliveryModalFor(pid) {
  if (!pid || pid === "default") return;
  activeDeliveryPid = pid;
  if ($("deliveryModal")) $("deliveryModal").classList.remove("hidden");
  if ($("delivBlockText")) $("delivBlockText").value = "Chargement des logs...";
  if ($("btnMarkSoldAndCopy")) {
    $("btnMarkSoldAndCopy").disabled = false;
    $("btnMarkSoldAndCopy").textContent = "Passer en Vendu & Copier les logs";
  }
  if (bridge && bridge.get_account_delivery_preview) {
    bridge.get_account_delivery_preview(pid);
  }
}

function renderDeliveryModal(p) {
  if (!p) return;
  activeDeliveryPid = String(p.profile_id || activeDeliveryPid || "");
  if ($("deliveryModalTitle")) {
    const uname = p.username || activeDeliveryPid;
    $("deliveryModalTitle").textContent = p.label && p.label !== uname ? `${p.label} · ${uname}` : uname;
  }
  if ($("deliveryModalSub")) {
    $("deliveryModalSub").textContent = p.has_listing
      ? "Offre Eldorado active : cliquer « Passer en Vendu » supprimera aussi l'annonce sur Eldorado."
      : "Copie les identifiants exacts pour le client / remplacement et passe le compte en Vendu.";
  }
  if ($("delivEloBadge")) $("delivEloBadge").textContent = p.elo_summary || "Non classé";
  const stPill = $("delivStatusPill");
  if (stPill) {
    const st = String(p.status || "ready").toLowerCase();
    const lblMap = { listed: "En vente", sold: "Vendu", refund_reserve: "Réserve refund", refund_delivered: "Refund livré", ready: "Prêt" };
    stPill.className = `sale-pill ${st}`;
    stPill.textContent = lblMap[st] || st;
  }
  if ($("delivNoteInput") && p.note !== undefined) {
    $("delivNoteInput").value = p.note || "";
  }
  if ($("delivBlockText")) {
    $("delivBlockText").value = p.delivery_block || "";
  }
  const soldBtn = $("btnMarkSoldAndCopy");
  if (soldBtn) {
    const alreadySold = p.status === "sold" || p.status === "refund_delivered";
    soldBtn.disabled = alreadySold;
    soldBtn.textContent = alreadySold ? "Déjà Vendu" : "Passer en Vendu & Copier les logs";
  }
}

function playAlertChime() {
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const now = ctx.currentTime;
    [660, 880].forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now + idx * 0.13);
      gain.gain.setValueAtTime(0.08, now + idx * 0.13);
      gain.gain.exponentialRampToValueAtTime(0.001, now + idx * 0.13 + 0.18);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + idx * 0.13);
      osc.stop(now + idx * 0.13 + 0.19);
    });
    setTimeout(() => { try { ctx.close(); } catch {} }, 600);
  } catch {}
}

let toastPinnedUntil = 0;

function showToast(text, kind = "info", onClickFn = null, durationMs = 2800) {
  const bar = $("toastBar");
  if (!bar) return;
  if (!onClickFn && Date.now() < toastPinnedUntil) {
    return;
  }
  toastPinnedUntil = typeof onClickFn === "function" ? (Date.now() + durationMs) : 0;
  bar.textContent = text;
  bar.className = `toast-bar ${kind}`;
  bar.style.cursor = typeof onClickFn === "function" ? "pointer" : "";
  bar.onclick = typeof onClickFn === "function"
    ? () => {
        toastPinnedUntil = 0;
        bar.classList.add("hidden");
        bar.onclick = null;
        onClickFn();
      }
    : null;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toastPinnedUntil = 0;
    bar.classList.add("hidden");
    bar.onclick = null;
    bar.style.cursor = "";
  }, durationMs);
}

const MODE_LABELS = {
  stockfish_max: "Stockfish Max",
  stockfish_api: "Stockfish API",
  elo_1500: "ELO 1500",
  elo_2000: "ELO 2000",
  elo_custom: "ELO Personnalisé",
  llm_local: "LLM / GPU Local",
};

const $ = (id) => document.getElementById(id);

function updateSecBadge() {
  const el = $("secBadge");
  if (!el) return;
  el.classList.remove("off", "panic");
  if (currentState.panic_hidden) {
    el.textContent = "PANIQUE F9";
    el.classList.add("panic");
  } else if (currentState.exclude_from_capture !== false) {
    el.textContent = "WDA · F9";
  } else {
    el.textContent = "WDA OFF";
    el.classList.add("off");
  }
}

function pushConfig() {
  if (!bridge) return;
  bridge.update_config(JSON.stringify({
    mode: currentState.mode,
    custom_elo: currentState.custom_elo,
    stockfish_depth: currentState.stockfish_depth,
    play_as_color: currentState.play_as_color,
    chesscom_username: ($("chesscomUserInput") ? $("chesscomUserInput").value.trim() : currentState.chesscom_username) || "",
    ollama_model: $("ollamaModel").value.trim(),
    lc0_weights: $("lc0Weights").value.trim(),
    overlay_enabled: $("chkOverlay").checked,
    overlay_opacity: currentState.overlay_opacity,
    show_threats: $("chkThreats").checked,
    stealth_preset: currentState.stealth_preset,
    maia_hybrid: $("chkMaiaHybrid").checked,
    exclude_from_capture: $("chkExcludeCapture").checked,
    discreet_title: $("chkDiscreetTitle").checked,
    only_my_turn: $("chkOnlyMyTurn").checked,
    humanize_moves: $("chkHumanize").checked,
    target_winrate: Number(currentState.target_winrate || 100),
    adaptive_timing: $("chkTiming").checked,
    auto_move: $("chkAutoMove").checked,
    opening_repertoire_white: $("repWhite").value,
    opening_repertoire_black: $("repBlack").value,
    minimize_to_tray: $("chkMinimizeTray").checked,
    last_tab: currentState.last_tab,
    autopilot_profile_id: currentState.autopilot_profile_id,
    autopilot_time_control: currentState.autopilot_time_control,
    autopilot_target_elo: Number(currentState.autopilot_target_elo || 2000),
    autopilot_target_winrate: Number(currentState.autopilot_target_winrate || 100),
    autopilot_headless: !!currentState.autopilot_headless,
    autopilot_stealth_preset: currentState.autopilot_stealth_preset || "balanced",
    autopilot_max_games: Number(currentState.autopilot_max_games || 15),
    autopilot_queue_enabled: !!($("chkApQueue") ? $("chkApQueue").checked : currentState.autopilot_queue_enabled),
    autopilot_max_concurrent: Number(currentState.autopilot_max_concurrent ?? 0),
    autopilot_max_relogin_attempts: Number(currentState.autopilot_max_relogin_attempts ?? 3),
    autopilot_pool_excluded: Array.isArray(currentState.autopilot_pool_excluded) ? currentState.autopilot_pool_excluded : [],
    autopilot_smart_quota_allocation: !!($("chkApSmartQuotas") ? $("chkApSmartQuotas").checked : currentState.autopilot_smart_quota_allocation),
    autopilot_smart_quota_max_elo: Number(currentState.autopilot_smart_quota_max_elo || 2200),
    autopilot_auto_publish_on_goal: !!($("chkApAutoPublish") ? $("chkApAutoPublish").checked : currentState.autopilot_auto_publish_on_goal),
    autopilot_g2g_reserve_enabled: !!($("chkApG2gReserve") ? $("chkApG2gReserve").checked : currentState.autopilot_g2g_reserve_enabled !== false),
    autopilot_g2g_reserve_pct: Math.max(0, Math.min(100, Number($("apG2gReservePct") ? $("apG2gReservePct").value : (currentState.autopilot_g2g_reserve_pct ?? 20)))),
    autopilot_calibrate_bullet_rapid: !!($("chkApCalibrateModes") ? $("chkApCalibrateModes").checked : currentState.autopilot_calibrate_bullet_rapid !== false),
    autopilot_sell_on_opening_loss: !!($("chkApSellOpeningLoss") ? $("chkApSellOpeningLoss").checked : currentState.autopilot_sell_on_opening_loss !== false),
    auto_fill_refund_reserve: !!($("chkRefundAutoFill") ? $("chkRefundAutoFill").checked : currentState.auto_fill_refund_reserve),
    refund_reserve_per_tier: Math.max(0, Math.min(20, Number($("refundPerTierInput") ? $("refundPerTierInput").value : (currentState.refund_reserve_per_tier ?? 2)))),
    default_mail_provider: currentState.default_mail_provider || "outlook",
    gaming_mode_enabled: !!($("chkGamingMode") ? $("chkGamingMode").checked : currentState.gaming_mode_enabled),
    autopilot_proxies_enabled: !!($("chkApProxiesEnabled") ? $("chkApProxiesEnabled").checked : currentState.autopilot_proxies_enabled !== false),
    default_fresh_skill_level: ($("selResSkillLevel") ? $("selResSkillLevel").value : (currentState.default_fresh_skill_level || "tournament")),
  }));
}

function updateModeUI() {
  document.querySelectorAll(".mode-tile").forEach((el) => {
    el.classList.toggle("active", el.dataset.mode === currentState.mode);
  });
  $("activeModeLabel").textContent = MODE_LABELS[currentState.mode] || currentState.mode;
  $("eloDrawer").classList.toggle("hidden", currentState.mode !== "elo_custom");
  $("llmDrawer").classList.toggle("hidden", currentState.mode !== "llm_local");

  $("eloSlider").value = currentState.custom_elo;
  $("eloReadout").textContent = `${currentState.custom_elo} ELO`;
  document.querySelectorAll("#eloChips .chip").forEach((c) => {
    c.classList.toggle("active", Number(c.dataset.elo) === currentState.custom_elo);
  });
  updateTargetBandLabel();
}

function updateTargetBandLabel() {
  const el = $("statTargetBand");
  if (!el) return;
  if (currentState.mode === "stockfish_max" || currentState.mode === "stockfish_api") {
    el.textContent = "Cible moteur : 94–99% · ACPL < 15";
    return;
  }
  const elo = currentState.mode === "elo_2000" ? 2000 : currentState.mode === "elo_custom" ? currentState.custom_elo : 1500;
  let txt = "";
  if (elo < 1050) txt = "Cible ~1000 : 64–74% · ACPL 65–95";
  else if (elo < 1300) txt = "Cible ~1200 : 73–82% · ACPL 45–65";
  else if (elo < 1550) txt = "Cible ~1500 : 79–86% · ACPL 34–48";
  else if (elo < 1850) txt = "Cible ~1750 : 84–90% · ACPL 24–36";
  else if (elo < 2150) txt = "Cible ~2000 : 88–93% · ACPL 16–26";
  else txt = "Cible 2200+ : 92–97% · ACPL 8–18";
  el.textContent = txt;
}

function renderChesscomProfile(data) {
  const lineEl = $("chesscomRatingsLine");
  const badgeEl = $("chesscomCapsBadge");
  const listEl = $("chesscomReviewedList");
  const calBtn = $("btnCalibrateChesscom");
  const inp = $("chesscomUserInput");
  if (!data || !lineEl || !badgeEl || !listEl) return;

  if (data.username && inp && !inp.value.trim()) {
    inp.value = data.username;
    currentState.chesscom_username = data.username;
  }

  if (!data.ok) {
    lineEl.textContent = data.error || "Impossible de lire le profil Chess.com.";
    badgeEl.textContent = "CAPS : —";
    badgeEl.className = "sec-badge off";
    listEl.classList.add("hidden");
    if (calBtn) calBtn.classList.add("hidden");
    return;
  }

  const r = data.ratings || {};
  const parts = [];
  if (r.rapid) parts.push(`Rapide ${r.rapid}`);
  if (r.blitz) parts.push(`Blitz ${r.blitz}`);
  if (r.bullet) parts.push(`Bullet ${r.bullet}`);
  lineEl.textContent = parts.length > 0 ? `${data.username} : ${parts.join(" · ")}` : `${data.username} : aucun classement classé trouvé`;

  lastChesscomElo = r.rapid || r.blitz || r.bullet || null;
  if (calBtn) calBtn.classList.toggle("hidden", !lastChesscomElo);

  if (data.caps_avg !== null && data.caps_avg !== undefined) {
    badgeEl.textContent = `CAPS Chess.com : ${data.caps_avg.toFixed(1)}% (${data.caps_count})`;
    badgeEl.className = "sec-badge";
  } else {
    badgeEl.textContent = "CAPS : 0 bilan";
    badgeEl.className = "sec-badge off";
  }

  const games = data.reviewed_games || [];
  listEl.innerHTML = "";
  listEl.classList.remove("hidden");
  if (games.length === 0) {
    const empty = document.createElement("div");
    empty.className = "pv-empty";
    empty.style.padding = "6px 0";
    empty.textContent = "Aucune partie récente bilannée sur Chess.com (clique « Bilan de la partie » après une partie sur Chess.com pour la voir ici).";
    listEl.appendChild(empty);
    return;
  }
  games.forEach((g) => {
    const row = document.createElement("div");
    row.className = "recent-game-row";
    const pill = document.createElement("span");
    const wdl = g.wdl || "?";
    pill.className = `wdl-pill wdl-${wdl}`;
    pill.textContent = wdl;
    const label = document.createElement("span");
    const tc = g.time_class ? g.time_class.charAt(0).toUpperCase() + g.time_class.slice(1) : "Partie";
    label.textContent = `${tc}${g.my_rating ? ` (${g.my_rating})` : ""}`;
    const acc = document.createElement("span");
    acc.style.fontWeight = "600";
    acc.textContent = `CAPS ${g.my_acc.toFixed(1)}%`;
    const dt = document.createElement("span");
    dt.style.color = "var(--text-muted)";
    dt.textContent = g.date || "";
    row.append(pill, label, acc, dt);
    listEl.appendChild(row);
  });
}

function getAccountBadgeInfo(username, pid = "") {
  const badges = currentState.account_badges || {};
  const uKey = (username || "").trim().toLowerCase();
  const pKey = (pid || "").trim().toLowerCase();
  const det = pid ? (currentState.sale_details || {})[pid] : null;
  const raw = (uKey && badges[uKey]) || (pKey && badges[pKey]) || null;
  if (det && det.banned) {
    return Object.assign({}, raw || {}, { banned: true, manual_ban: true });
  }
  return raw;
}

function formatAccountBadgeText(username, pid = "") {
  const info = getAccountBadgeInfo(username, pid);
  if (!info) return "";
  if (info.banned) return "BAN";
  const modes = Array.isArray(info.modes) ? info.modes : [];
  if (!modes.length) return "";
  return modes.map((m) => `${m.code} ${m.rating}`).join(" · ");
}

function createAccountBadgeNode(username, pid = "") {
  const info = getAccountBadgeInfo(username, pid);
  if (!info) return null;
  if (info.banned) {
    const span = document.createElement("span");
    span.className = "account-badge account-badge-ban";
    span.textContent = "BAN";
    span.title = "Compte restreint / banni sur Chess.com (clique ⊘ pour inverser)";
    return span;
  }
  const modes = Array.isArray(info.modes) ? info.modes : [];
  if (!modes.length) return null;
  const span = document.createElement("span");
  span.className = "account-badge";
  span.textContent = modes.map((m) => `${m.code} ${m.rating}`).join(" · ");
  span.title = modes.map((m) => `${m.label} : ${m.rating} ELO`).join(" · ");
  return span;
}

let accountSearchQuery = "";
let accountFilterKind = "all";
let accountPage = 1;
const SIDEBAR_PAGE_SIZE = 20;
let selectedPublishPids = new Set();
let lastReserveSnapshot = null;
let selectedReserveEntryId = 0;
let reserveModalFilter = "all";
let reserveModalSearch = "";
let pendingReserveSecretId = 0;

function escReserveHtml(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function copyReserveText(val, label) {
  const txt = String(val || "").trim();
  if (!txt) {
    showToast(`Rien à copier (${label || "champ vide"})`, "warn");
    return;
  }
  if (bridge && bridge.copy_text) {
    bridge.copy_text(txt, label || "Texte");
    return;
  }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(txt).then(
      () => showToast(`${label || "Texte"} copié`, "ok"),
      () => showToast("Impossible de copier automatiquement", "warn")
    );
  }
}

let lastAutoSelectedCreatorKey = "";
let lastReserveListKey = "";

function getDisplayedReserveCreds() {
  const res = lastReserveSnapshot || {};
  const creator = res.creator || {};
  const entries = Array.isArray(res.entries) ? res.entries : [];
  const busy = !!res.busy;
  if (busy && (creator.email || creator.username || creator.chess_password)) {
    return {
      id: Number(creator.entry_id || 0),
      email: creator.email || "",
      email_password: creator.email_password || "",
      chess_password: creator.chess_password || "",
      username: creator.username || "",
      mail_provider: creator.mail_provider || "",
      mail_provider_url: creator.mail_provider_url || "",
      code: creator.code || "",
      status: creator.stage || "in_progress",
    };
  }
  let target = null;
  if (selectedReserveEntryId > 0) {
    target = entries.find((e) => Number(e.id || 0) === Number(selectedReserveEntryId)) || null;
  }
  if (!target && Number(creator.entry_id || 0) > 0) {
    target = entries.find((e) => Number(e.id || 0) === Number(creator.entry_id)) || null;
  }
  if (!target) {
    target = entries.find((e) => e.status === "in_progress") || entries[0] || null;
  }
  if (target) {
    const fetched = res.fetched_code && Number(res.fetched_code.entry_id || 0) === Number(target.id || 0)
      ? res.fetched_code.code
      : "";
    return {
      id: Number(target.id || 0),
      email: target.email || "",
      email_password: target.email_password || "",
      chess_password: target.chess_password || "",
      username: target.chess_username || ((Number(creator.entry_id || 0) === Number(target.id || 0)) ? (creator.username || "") : ""),
      mail_provider: target.mail_provider || "",
      mail_provider_url: target.mail_provider_url || target.email_provider_url || "",
      code: (Number(creator.entry_id || 0) === Number(target.id || 0) ? (creator.code || "") : "") || fetched || "",
      status: target.status || "",
    };
  }
  if (creator.email || creator.username || creator.chess_password) {
    return {
      id: Number(creator.entry_id || 0),
      email: creator.email || "",
      email_password: creator.email_password || "",
      chess_password: creator.chess_password || "",
      username: creator.username || "",
      mail_provider: creator.mail_provider || "",
      mail_provider_url: creator.mail_provider_url || "",
      code: creator.code || "",
      status: creator.stage || "",
    };
  }
  return null;
}

function fmtRelativeOnline(unixTs) {
  const ts = Number(unixTs || 0);
  if (!ts) return "Activité inconnue";
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (diff < 120) return "En ligne récemment";
  if (diff < 3600) return `Vu il y a ${Math.floor(diff / 60)} min`;
  if (diff < 86400) return `Vu il y a ${Math.floor(diff / 3600)} h`;
  const days = Math.floor(diff / 86400);
  return days === 1 ? "Vu hier" : `Vu il y a ${days} j`;
}

function renderSoldAccountsMonitor() {
  const list = $("soldAccountsList");
  if (!list) return;
  const profiles = Array.isArray(currentState.browser_profiles) ? currentState.browser_profiles : [];
  const saleMap = currentState.sale_statuses || {};
  const detailsMap = currentState.sale_details || {};
  const items = [];
  profiles.forEach((p) => {
    const pid = p.id || "default";
    if (saleMap[pid] === "sold") {
      items.push({ pid, username: p.username || "", label: p.label || pid, detail: detailsMap[pid] || {} });
    }
  });
  Object.keys(saleMap).forEach((k) => {
    if (k.startsWith("sold_archive_") && saleMap[k] === "sold") {
      const det = detailsMap[k] || {};
      items.push({ pid: k, username: k.replace(/^sold_archive_/, ""), label: "Archivé", detail: det });
    }
  });
  if (!items.length) {
    list.innerHTML = '<div class="pv-empty">Aucun compte marqué Vendu pour le moment.</div>';
    return;
  }
  list.innerHTML = "";
  items.forEach((item) => {
    const uname = item.username || "";
    const badge = getAccountBadgeInfo(uname);
    const isBanned = !!(badge && badge.banned);
    const row = document.createElement("div");
    row.className = `sold-monitor-row${isBanned ? " is-banned" : ""}`;

    const info = document.createElement("div");
    info.className = "sold-monitor-info";

    const title = document.createElement("div");
    title.className = "sold-monitor-title";
    const nameSpan = document.createElement("span");
    nameSpan.textContent = uname || item.label;
    const tag = document.createElement("span");
    tag.className = `sold-status-tag${isBanned ? " banned" : ""}`;
    tag.textContent = isBanned ? "BANNI après vente" : "Compte sain";
    title.append(nameSpan, tag);
    const bTxt = formatAccountBadgeText(uname);
    if (bTxt && !isBanned) {
      const bSpan = document.createElement("span");
      bSpan.className = "account-badge";
      bSpan.textContent = bTxt;
      title.appendChild(bSpan);
    }

    const sub = document.createElement("div");
    sub.className = "sold-monitor-sub";
    const parts = [];
    if (item.detail.order_id) parts.push(`Commande #${item.detail.order_id}`);
    if (item.detail.sold_at) parts.push(`Vendu le ${String(item.detail.sold_at).slice(0, 10)}`);
    if (badge && badge.last_online) parts.push(fmtRelativeOnline(badge.last_online));
    if (item.detail.chess_email) parts.push(item.detail.chess_email);
    sub.textContent = parts.join(" · ") || "Suivi Chess.com prêt";

    info.append(title, sub);
    row.appendChild(info);

    if (uname) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-sm";
      btn.textContent = "Voir sur Chess.com ↗";
      btn.addEventListener("click", () => {
        if (bridge && bridge.open_member_profile) bridge.open_member_profile(uname);
      });
      row.appendChild(btn);
    }
    list.appendChild(row);
  });
}

function _isProfileReadyStatus(p, pst) {
  const pid = p.id || "default";
  if (!pid || pid === "default") return false;
  const badge = getAccountBadgeInfo(p.username || "", pid);
  const isBanned = !!(badge && badge.banned);
  const sStat = (currentState.sale_statuses || {})[pid] || "";
  const gStat = String(((currentState.sale_details || {})[pid] || {}).g2g_status || "").toLowerCase();
  if (isBanned || sStat === "listed" || sStat === "sold" || sStat === "refund_reserve" || sStat === "refund_delivered" || gStat === "listed" || gStat === "sold") return false;
  const readyList = (currentState.market_quotas && Array.isArray(currentState.market_quotas.ready_accounts))
    ? currentState.market_quotas.ready_accounts
    : [];
  if (readyList.some((r) => String(r.profile_id || "") === pid)) return true;
  const qState = (currentState.pool_state && currentState.pool_state.states_by_profile && currentState.pool_state.states_by_profile[pid]) || "";
  const blitz = Number((badge && badge.blitz) || (pst && pst.current_rating) || 0);
  return !!(p.username && p.username.trim()) && (qState === "goal_reached" || blitz >= 2000);
}

function renderBulkSelectionBar() {
  const bar = $("accBulkBar");
  const cntEl = $("accBulkCount");
  const pubBtn = $("btnBulkPublish");
  if (!bar) return;
  const count = selectedPublishPids.size;
  bar.classList.toggle("hidden", count === 0);
  if (cntEl) cntEl.textContent = `${count} sélectionné${count > 1 ? "s" : ""}`;
  if (pubBtn) {
    pubBtn.textContent = `Publier (${count})`;
    pubBtn.disabled = count === 0;
  }
}

function _profileMatchesFilter(p, pst) {
  const disp = ((p.username && p.username.trim()) || p.label || p.id || "").toLowerCase();
  const label = (p.label || "").toLowerCase();
  if (accountSearchQuery && !disp.includes(accountSearchQuery) && !label.includes(accountSearchQuery)) {
    return false;
  }
  const badge = getAccountBadgeInfo(p.username || "", p.id || "");
  const isBanned = !!(badge && badge.banned);
  const isRun = !!(pst && pst.running);
  const sStat = (currentState.sale_statuses || {})[p.id || "default"] || "";
  const gStat = String(((currentState.sale_details || {})[p.id || "default"] || {}).g2g_status || "").toLowerCase();
  if (accountFilterKind === "ready") return _isProfileReadyStatus(p, pst);
  if (accountFilterKind === "running") return isRun;
  if (accountFilterKind === "banned") return isBanned;
  if (accountFilterKind === "sold") return sStat === "sold" || sStat === "refund_delivered" || gStat === "sold";
  if (accountFilterKind === "sale") return !isBanned && (sStat === "listed" || gStat === "listed");
  if (accountFilterKind === "ok") return !isBanned;
  return !isBanned && sStat !== "sold" && sStat !== "refund_delivered" && gStat !== "sold";
}

function showReservePasswords(visible) {
  $("resCredChessPw").type = $("resCredMailPw").type = visible ? "text" : "password";
  const toggle = $("toggleReservePasswords");
  toggle.textContent = visible ? "Masquer les mots de passe" : "Voir les mots de passe";
  toggle.setAttribute("aria-pressed", String(visible));
}

function renderReserveUI(res) {
  if (!res || typeof res !== "object") return;
  lastReserveSnapshot = res;
  const st = res.stats || {};
  const avail = Number(st.available || 0);
  const created = Number(st.created || 0);
  if ($("resAvailBadge")) $("resAvailBadge").textContent = String(avail);
  if ($("apResAvail")) $("apResAvail").textContent = String(avail);
  if ($("apResCreated")) $("apResCreated").textContent = String(created);
  if ($("resStatAvail")) $("resStatAvail").textContent = `${avail} dispo`;
  if ($("resStatProg")) $("resStatProg").textContent = `${Number(st.in_progress || 0)} en cours`;
  if ($("resStatCreated")) $("resStatCreated").textContent = `${Number(st.created || 0)} créés`;
  if ($("resStatFailed")) $("resStatFailed").textContent = `${Number(st.failed || 0)} mis de côté`;
  if ($("resStatDelivered")) $("resStatDelivered").textContent = `${Number(st.delivered_eldorado || 0)} livrés`;
  if ($("resListFilterBar")) {
    $("resListFilterBar").querySelectorAll("[data-res-filter]").forEach((btn) => {
      const f = btn.getAttribute("data-res-filter") || "all";
      btn.classList.toggle("active", f === reserveModalFilter);
      if (f === "available") {
        btn.textContent = `Dispo (${avail})`;
      } else if (f === "in_progress") {
        btn.textContent = `En cours (${Number(st.in_progress || 0)})`;
      } else if (f === "created") {
        btn.textContent = `Créés (${created})`;
      } else if (f === "failed") {
        btn.textContent = `Mis de côté (${Number(st.failed || 0)})`;
      }
    });
  }

  const creator = res.creator || {};
  const busy = !!res.busy;
  const creatorKey = `${creator.stage || ""}:${Number(creator.entry_id || 0)}`;
  if (
    Number(creator.entry_id || 0) > 0 &&
    (busy || (creatorKey !== lastAutoSelectedCreatorKey && (creator.stage === "created" || creator.stage === "account_detected")))
  ) {
    selectedReserveEntryId = Number(creator.entry_id || 0);
    lastAutoSelectedCreatorKey = creatorKey;
  }
  const activeCreds = getDisplayedReserveCreds();
  if ($("btnResCreateAuto")) {
    $("btnResCreateAuto").disabled = busy;
    $("btnResCreateAuto").textContent = busy
      ? "Création en cours sur Chrome..."
      : `Créer le prochain compte (${avail} dispo)`;
  }
  if ($("btnResCreateAll")) {
    $("btnResCreateAll").disabled = busy || avail === 0;
    $("btnResCreateAll").textContent = `Tout créer (${avail})`;
  }
  if ($("btnResStopTop")) {
    const inProgCnt = Number(st.in_progress || 0);
    $("btnResStopTop").classList.toggle("hidden", !busy && inProgCnt === 0);
  }
  if ($("resLiveMsg")) {
    $("resLiveMsg").textContent = creator.message || "En attente — clique sur le bouton vert pour réserver un e-mail et lancer l'inscription Chess.com.";
  }

  const credsPanel = $("resCredsPanel");
  if (credsPanel) {
    const showCreds = !!(activeCreds && (activeCreds.email || activeCreds.chess_password || activeCreds.username));
    credsPanel.classList.toggle("hidden", !showCreds);
    if (!showCreds || $("resCredEmail").value !== (activeCreds.email || "")) {
      showReservePasswords(false);
    }
    if (showCreds) {
      if ($("resCredsTitle")) {
        const prefix = activeCreds.id ? `#${activeCreds.id} · ` : "";
        const stTxt = activeCreds.status ? ` (${activeCreds.status})` : "";
        $("resCredsTitle").textContent = `${prefix}Identifiants du compte${stTxt}`;
      }
      if ($("resCredsProvider")) {
        const provTxt = (activeCreds.mail_provider || (activeCreds.email || "").split("@")[1] || "MAIL").toUpperCase();
        $("resCredsProvider").textContent = provTxt;
      }
      if ($("resCredEmail")) $("resCredEmail").value = activeCreds.email || "";
      if ($("resCredChessPw")) $("resCredChessPw").value = activeCreds.chess_password || "(généré au lancement)";
      if ($("resCredMailPw")) $("resCredMailPw").value = activeCreds.email_password || "";
      if ($("resCredUsername") && document.activeElement !== $("resCredUsername")) {
        $("resCredUsername").value = activeCreds.username || "";
      }
      if ($("resCredCodeRow") && $("resCredCodeVal")) {
        const hasCode = !!(activeCreds.code && String(activeCreds.code).trim());
        $("resCredCodeRow").classList.toggle("hidden", !hasCode);
        $("resCredCodeVal").textContent = activeCreds.code || "";
      }
      if ($("btnResOpenMail")) $("btnResOpenMail").disabled = !(activeCreds.id || activeCreds.mail_provider_url);
      if ($("btnResFetchCode")) $("btnResFetchCode").disabled = !activeCreds.id;
    }
  }

  if ($("resLiveActions")) {
    const actionEid = Number((activeCreds && activeCreds.id) || creator.entry_id || 0);
    const actionStatus = String((activeCreds && activeCreds.status) || creator.stage || "");
    const canAct = busy || actionStatus === "loop_paused" || (actionEid > 0 && !["created", "delivered_eldorado", "failed", "available"].includes(actionStatus));
    $("resLiveActions").classList.toggle("hidden", !canAct);
  }

  const modalOpen = $("reserveModal") && !$("reserveModal").classList.contains("hidden");
  const selectedRow = (Array.isArray(res.entries) ? res.entries : []).find((r) => Number(r.id || 0) === Number((activeCreds && activeCreds.id) || 0));
  if (
    modalOpen &&
    selectedRow &&
    Number(selectedRow.id || 0) > 0 &&
    !selectedRow.email_password &&
    !selectedRow.chess_password &&
    (selectedRow.has_email_password || selectedRow.has_chess_password) &&
    pendingReserveSecretId !== Number(selectedRow.id || 0) &&
    bridge &&
    bridge.get_reserve_entry
  ) {
    pendingReserveSecretId = Number(selectedRow.id || 0);
    bridge.get_reserve_entry(pendingReserveSecretId);
  }
  const list = $("resModalList");
  if (list && modalOpen) {
    const allEntries = Array.isArray(res.entries) ? res.entries : [];
    const byStatus = reserveModalFilter === "all"
      ? allEntries
      : allEntries.filter((r) => String(r.status || "") === reserveModalFilter);
    const q = reserveModalSearch.trim().toLowerCase();
    const qClean = q.startsWith("@") || q.startsWith("#") ? q.slice(1) : q;
    const entries = !qClean
      ? byStatus
      : byStatus.filter((r) => {
          const idTxt = String(r.id || "");
          const email = String(r.email || "").toLowerCase();
          const uname = String(r.chess_username || "").toLowerCase();
          const pid = String(r.profile_id || "").toLowerCase();
          const reason = String(r.failure_reason || "").toLowerCase();
          return (
            email.includes(qClean) ||
            uname.includes(qClean) ||
            idTxt === qClean ||
            `#${idTxt}`.includes(q) ||
            pid.includes(qClean) ||
            reason.includes(qClean)
          );
        });
    if ($("btnResSearchClear")) {
      $("btnResSearchClear").classList.toggle("hidden", !reserveModalSearch.trim());
    }
    const activeIdNum = Number((activeCreds && activeCreds.id) || 0);
    const listKey = JSON.stringify({
      f: reserveModalFilter,
      q: reserveModalSearch,
      sel: activeIdNum,
      rows: entries.map((r) => [
        Number(r.id || 0),
        String(r.status || ""),
        String(r.email || ""),
        String(r.chess_username || ""),
        String(r.retry_after || ""),
        String(r.failure_reason || ""),
        (r.chess_password || r.has_chess_password) ? 1 : 0,
      ]),
    });
    if (listKey !== lastReserveListKey) {
      lastReserveListKey = listKey;
      if (!entries.length) {
        if (qClean) {
          list.innerHTML = '<div class="pv-empty">Aucun compte ne correspond à cette recherche.</div>';
        } else {
          list.innerHTML = reserveModalFilter === "failed"
            ? '<div class="pv-empty">Aucun e-mail bloqué / mis de côté pour le moment.</div>'
            : '<div class="pv-empty">Aucune adresse dans la réserve pour ce filtre.</div>';
        }
      } else {
        list.innerHTML = entries.map((r) => {
          const rawRetry = String(r.retry_after || "");
          const isDeferred = r.status === "available" && rawRetry.length >= 16;
          const cls = r.status === "created" || r.status === "delivered_eldorado" ? "ok" : (r.status === "failed" ? "err" : (r.status === "in_progress" || isDeferred ? "warn" : ""));
          const selCls = Number(r.id || 0) === activeIdNum ? " selected" : "";
          const retryClock = isDeferred ? rawRetry.slice(11, 16) : "";
          const right = r.chess_username ? `@${escReserveHtml(r.chess_username)}` : (isDeferred ? `En attente (${escReserveHtml(retryClock)})` : escReserveHtml(r.failure_reason || r.status));
          const pwTag = (r.chess_password || r.has_chess_password) ? " · MDP ✓" : "";
          return `<div class="res-entry-row ${cls}${selCls}" data-entry-id="${Number(r.id || 0)}" title="Cliquer pour voir/copier email et mots de passe"><span>#${Number(r.id || 0)} · ${escReserveHtml(r.email)}${pwTag}</span><span>${right}</span></div>`;
        }).join("");
        list.querySelectorAll(".res-entry-row[data-entry-id]").forEach((rowEl) => {
          rowEl.addEventListener("click", () => {
            const eid = Number(rowEl.getAttribute("data-entry-id") || 0);
            if (!eid) return;
            selectedReserveEntryId = eid;
            if ($("resCredUsername")) $("resCredUsername").blur();
            renderReserveUI(lastReserveSnapshot);
          });
        });
      }
    }
  }
}

function _buildProfileCard(pid) {
  const card = document.createElement("div");
  card.dataset.profileId = pid;
  card.setAttribute("role", "option");
  card.tabIndex = 0;
  card.title = "Clic : sélectionner · Double-clic : ouvrir Chrome";

  const top = document.createElement("div");
  top.className = "acc-card-top";
  const nameWrap = document.createElement("div");
  nameWrap.className = "acc-card-name-wrap";
  const bulkCheck = document.createElement("input");
  bulkCheck.type = "checkbox";
  bulkCheck.className = "acc-bulk-check hidden";
  bulkCheck.title = "Sélectionner ce compte pour publication groupée";
  bulkCheck.addEventListener("click", (e) => e.stopPropagation());
  bulkCheck.addEventListener("change", () => {
    if (bulkCheck.checked) selectedPublishPids.add(pid);
    else selectedPublishPids.delete(pid);
    renderBulkSelectionBar();
    renderBrowserProfiles();
    renderMarketQuotas();
  });
  const dot = document.createElement("span");
  dot.className = "account-dot";
  const nameEl = document.createElement("span");
  nameEl.className = "acc-card-name";
  nameWrap.append(bulkCheck, dot, nameEl);
  top.appendChild(nameWrap);

  const bottom = document.createElement("div");
  bottom.className = "acc-card-bottom";
  const meta = document.createElement("div");
  meta.className = "acc-card-meta";
  const metaText = document.createElement("span");
  metaText.className = "acc-card-meta-text";
  meta.appendChild(metaText);

  const actions = document.createElement("div");
  actions.className = "acc-card-actions";

  const apBtn = document.createElement("button");
  apBtn.type = "button";
  apBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    currentState.active_browser_profile = pid;
    currentState.autopilot_profile_id = pid;
    renderBrowserProfiles();
    if (bridge && bridge.select_browser_profile) bridge.select_browser_profile(pid);
    if (bridge && bridge.toggle_autopilot_for) bridge.toggle_autopilot_for(pid);
  });
  actions.appendChild(apBtn);

  const openBtn = document.createElement("button");
  openBtn.type = "button";
  openBtn.className = "acc-mini-btn";
  openBtn.textContent = "↗";
  openBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const pRef = card._profileRef || {};
    const curSale = (currentState.sale_statuses || {})[pid] || "";
    if (curSale === "sold" && pRef.username && bridge && bridge.open_member_profile) {
      bridge.open_member_profile(pRef.username);
      return;
    }
    currentState.active_browser_profile = pid;
    currentState.autopilot_profile_id = pid;
    renderBrowserProfiles();
    if (bridge && bridge.launch_browser_profile) bridge.launch_browser_profile(pid);
  });
  actions.appendChild(openBtn);

  const banBtn = document.createElement("button");
  banBtn.type = "button";
  banBtn.textContent = "⊘";
  banBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (bridge && bridge.toggle_account_banned) bridge.toggle_account_banned(pid);
  });
  actions.appendChild(banBtn);

  if (pid !== "default") {
    const delivBtn = document.createElement("button");
    delivBtn.type = "button";
    delivBtn.className = "acc-mini-btn delivery";
    delivBtn.textContent = "📋";
    delivBtn.title = "Voir les logs / Passer en Vendu (livraison manuelle / remplacement)";
    delivBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      openDeliveryModalFor(pid);
    });
    actions.appendChild(delivBtn);

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "acc-mini-btn del";
    delBtn.textContent = "×";
    delBtn.title = "Supprimer ce profil";
    delBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (bridge && bridge.delete_browser_profile) bridge.delete_browser_profile(pid);
    });
    actions.appendChild(delBtn);
  }

  bottom.append(meta, actions);
  card.append(top, bottom);

  const selectCard = () => {
    currentState.active_browser_profile = pid;
    currentState.autopilot_profile_id = pid;
    renderBrowserProfiles();
    if ($("apProfileSelect")) $("apProfileSelect").value = pid;
    _renderApLogList(pid);
    renderAutopilotState(apStatesByProfile[pid] || { profile_id: pid, running: false, phase: "idle", status: "Inactif", wins: 0, draws: 0, losses: 0, games_played: 0, max_games: currentState.autopilot_max_games || 15, target_elo: currentState.autopilot_target_elo || 2000 });
    if (bridge && bridge.select_browser_profile) bridge.select_browser_profile(pid);
  };
  card.addEventListener("click", selectCard);
  card.addEventListener("keydown", (e) => {
    if (e.target !== card) return;
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      selectCard();
    }
  });
  card.addEventListener("dblclick", (e) => {
    if (e.target.closest("button, input")) return;
    selectCard();
    if (bridge && bridge.launch_browser_profile) bridge.launch_browser_profile(pid);
  });

  card._refs = { top, nameEl, bulkCheck, meta, metaText, apBtn, openBtn, banBtn, badgeNode: null, pillNode: null };
  return card;
}

function _buildSidebarPageWindow(cur, total) {
  if (total <= 5) {
    return Array.from({ length: total }, (_, i) => i + 1);
  }
  const pages = [1];
  if (cur > 3) pages.push("…");
  for (let p = Math.max(2, cur - 1); p <= Math.min(total - 1, cur + 1); p++) {
    pages.push(p);
  }
  if (cur < total - 2) pages.push("…");
  pages.push(total);
  return pages;
}

function _renderSidebarPager(totalFiltered, totalPages) {
  const pager = $("accSidebarPager");
  if (!pager) return;
  if (totalFiltered <= SIDEBAR_PAGE_SIZE) {
    pager.classList.add("hidden");
    pager.innerHTML = "";
    return;
  }
  pager.classList.remove("hidden");
  pager.innerHTML = "";
  const makeBtn = (label, targetPage, disabled, isActive = false, title = "") => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `sidebar-page-btn${isActive ? " active" : ""}`;
    btn.textContent = String(label);
    btn.disabled = !!disabled;
    if (title) btn.title = title;
    btn.addEventListener("click", () => {
      accountPage = targetPage;
      const list = $("accountChips");
      if (list) list.scrollTop = 0;
      renderBrowserProfiles();
    });
    return btn;
  };
  pager.appendChild(makeBtn("‹", accountPage - 1, accountPage <= 1, false, "Page précédente"));
  const wrap = document.createElement("div");
  wrap.className = "sidebar-pager-pages";
  _buildSidebarPageWindow(accountPage, totalPages).forEach((p) => {
    if (p === "…") {
      const sp = document.createElement("span");
      sp.className = "sidebar-page-ellipsis";
      sp.textContent = "…";
      wrap.appendChild(sp);
    } else {
      wrap.appendChild(makeBtn(p, p, false, p === accountPage, `Page ${p}/${totalPages}`));
    }
  });
  pager.appendChild(wrap);
  pager.appendChild(makeBtn("›", accountPage + 1, accountPage >= totalPages, false, "Page suivante"));
}

function renderBrowserProfiles() {
  const container = $("accountChips");
  const launchLbl = $("btnLaunchLabel");
  if (!container) return;
  const profiles = Array.isArray(currentState.browser_profiles) && currentState.browser_profiles.length > 0
    ? currentState.browser_profiles
    : [{ id: "default", label: "Compte principal", username: currentState.chesscom_username || "" }];
  const activeId = currentState.active_browser_profile || "default";

  // Sort: running first, then selected, then original order
  const filtered = profiles.filter((p) => _profileMatchesFilter(p, apStatesByProfile[p.id || "default"]));
  const totalPages = Math.max(1, Math.ceil(filtered.length / SIDEBAR_PAGE_SIZE));
  accountPage = Math.max(1, Math.min(totalPages, accountPage));
  const pageStart = (accountPage - 1) * SIDEBAR_PAGE_SIZE;
  const pageItems = filtered.slice(pageStart, pageStart + SIDEBAR_PAGE_SIZE);

  if ($("accTotalCount")) {
    $("accTotalCount").textContent = accountSearchQuery || accountFilterKind !== "all" || filtered.length !== profiles.length
      ? `${filtered.length}/${profiles.length}`
      : String(profiles.length);
  }

  let activeName = "ce compte";
  let activeUsername = "";

  profiles.forEach((p) => {
    if (p.id === activeId) {
      activeName = (p.username && p.username.trim()) || p.label || p.id;
      activeUsername = p.username || "";
    }
  });

  if (pageItems.length === 0) {
    if (container.children.length !== 1 || !container.firstElementChild.classList.contains("pv-empty")) {
      container.innerHTML = "";
      const empty = document.createElement("div");
      empty.className = "pv-empty";
      empty.style.padding = "14px 8px";
      empty.style.textAlign = "center";
      empty.textContent = "Aucun compte pour ce filtre.";
      container.appendChild(empty);
    }
  } else {
    const emptyEl = container.querySelector(".pv-empty");
    if (emptyEl) emptyEl.remove();

    const existingMap = new Map();
    Array.from(container.children).forEach((el) => {
      if (el.dataset && el.dataset.profileId) existingMap.set(el.dataset.profileId, el);
    });
    const wantedIds = new Set(pageItems.map((p) => p.id || "default"));
    existingMap.forEach((el, pid) => {
      if (!wantedIds.has(pid)) el.remove();
    });

    const queueOn = !!(currentState.pool_state && currentState.pool_state.queue_enabled);
    profiles.forEach((p) => {
      const pid = p.id || "default";
      const badgeInfo = getAccountBadgeInfo(p.username || "", pid);
      const sStatus = (currentState.sale_statuses || {})[pid] || "";
      const gStatus = String(((currentState.sale_details || {})[pid] || {}).g2g_status || "").toLowerCase();
      const gReserved = !!(((currentState.sale_details || {})[pid] || {}).g2g_reserved);
      const isRun = !!(apStatesByProfile[pid] && apStatesByProfile[pid].running);
      const canSelect = pid !== "default" && !(badgeInfo && badgeInfo.banned) && sStatus !== "listed" && sStatus !== "sold" && sStatus !== "refund_reserve" && sStatus !== "refund_delivered" && gStatus !== "listed" && gStatus !== "sold" && !gReserved && !isRun && !!(p.username && p.username.trim());
      if (!canSelect && selectedPublishPids.has(pid)) selectedPublishPids.delete(pid);
    });
    pageItems.forEach((p, idx) => {
      const pid = p.id || "default";
      const isActive = pid === activeId;
      const pst = apStatesByProfile[pid] || {};
      const isRun = !!pst.running;
      const badgeInfo = getAccountBadgeInfo(p.username || "", pid);
      const isBanned = !!(badgeInfo && badgeInfo.banned);
      const disp = (p.username && p.username.trim()) || p.label || pid;
      const sStatus = (currentState.sale_statuses || {})[pid] || "";
      const qState = (currentState.pool_state?.states_by_profile || {})[pid] || "";
      const assignedTarget = Number((currentState.pool_state?.assigned_targets || {})[pid] || (isRun ? pst.target_elo : 0) || 0);
      const sDet = (currentState.sale_details || {})[pid] || {};
      const gStatus = String(sDet.g2g_status || "").toLowerCase();
      const gReserved = !!sDet.g2g_reserved;
      const canSelectPublish = pid !== "default" && !isBanned && sStatus !== "listed" && sStatus !== "sold" && sStatus !== "refund_reserve" && sStatus !== "refund_delivered" && gStatus !== "listed" && gStatus !== "sold" && !gReserved && !isRun && !!(p.username && p.username.trim());
      const isBulkSel = canSelectPublish && selectedPublishPids.has(pid);

      const sig = [
        disp,
        isActive ? 1 : 0,
        isRun ? 1 : 0,
        pst.phase || "",
        pst.wins || 0,
        pst.losses || 0,
        pst.current_rating || "",
        assignedTarget,
        isBanned ? 1 : 0,
        sStatus,
        gStatus,
        gReserved ? 1 : 0,
        qState,
        queueOn ? 1 : 0,
        badgeInfo ? (badgeInfo.blitz || badgeInfo.rapid || badgeInfo.bullet || "") : "",
        badgeInfo && badgeInfo.last_online ? badgeInfo.last_online : "",
        p.label || "",
        sDet.order_id || "",
        sDet.g2g_order_id || "",
        canSelectPublish ? 1 : 0,
        isBulkSel ? 1 : 0,
      ].join("|");

      let card = existingMap.get(pid);
      if (!card) {
        card = _buildProfileCard(pid);
      }
      card._profileRef = p;

      if (card.dataset.renderSig !== sig) {
        card.dataset.renderSig = sig;
        const isAnyListed = sStatus === "listed" || gStatus === "listed";
        const isAnySold = sStatus === "sold" || gStatus === "sold";
        card.className = `acc-row-card${isActive ? " active" : ""}${isRun ? " is-running" : ""}${isBanned ? " is-banned" : ""}${isAnyListed ? " is-listed" : (isAnySold ? " is-sold" : "")}${isBulkSel ? " is-bulk-selected" : ""}`;
        card.setAttribute("aria-selected", isActive ? "true" : "false");

        const r = card._refs;
        if (r.bulkCheck) {
          r.bulkCheck.classList.toggle("hidden", !canSelectPublish);
          r.bulkCheck.checked = isBulkSel;
        }
        if (r.nameEl.textContent !== disp) r.nameEl.textContent = disp;
        r.nameEl.title = disp;

        if (r.badgeNode) {
          r.badgeNode.remove();
          r.badgeNode = null;
        }
        const newBadge = createAccountBadgeNode(p.username || "", pid);
        if (newBadge) {
          r.top.appendChild(newBadge);
          r.badgeNode = newBadge;
        }

        const stStage = pst.calibration_stage === "bullet"
          ? " [Bullet 2|1]"
          : (pst.calibration_stage === "rapid"
            ? " [Rapide 10m]"
            : (pst.calibration_stage === "verifying" ? " [Vérif profil]" : ""));
        const metaStr = isRun
          ? (pst.phase === "relogin"
            ? "Reconnexion auto..."
            : `Autopilot${stStage} · ${pst.wins || 0}V/${pst.losses || 0}D (${pst.current_rating || "—"})${assignedTarget && !stStage ? ` → ${assignedTarget}` : ""}`)
          : (p.username ? (p.label || pid) : "Non connecté · clic droit ou Ouvrir");
        if (r.metaText.textContent !== metaStr) r.metaText.textContent = metaStr;
        r.metaText.title = metaStr;

        if (r.pillNode) {
          r.pillNode.remove();
          r.pillNode = null;
        }
        if (sStatus === "listed" || sStatus === "sold" || sStatus === "refund_reserve" || sStatus === "refund_delivered") {
          const sp = document.createElement("span");
          sp.className = `sale-pill ${sStatus}`;
          if (sStatus === "refund_reserve") {
            sp.textContent = sDet.elo_tier ? `Réserve ${sDet.elo_tier}` : "Réserve refund";
            sp.title = "Verrouillé en réserve refund (exclu des ventes normales)";
          } else if (sStatus === "refund_delivered") {
            sp.textContent = "Refund envoyé";
            sp.title = sDet.refund_delivered_at ? `Refund livré le ${String(sDet.refund_delivered_at).slice(0, 10)}` : "Utilisé pour un refund";
          } else {
            sp.textContent = sStatus === "sold" ? (sDet.order_id ? `Vendu #${sDet.order_id}` : "Vendu") : "En vente Eldorado";
            sp.title = sStatus === "sold"
              ? (badgeInfo && badgeInfo.last_online ? fmtRelativeOnline(badgeInfo.last_online) : "Compte vendu")
              : "Compte en vente sur Eldorado";
          }
          r.meta.appendChild(sp);
          r.pillNode = sp;
        } else if (gStatus === "listed" || gStatus === "sold") {
          const gp = document.createElement("span");
          gp.className = `sale-pill ${gStatus === "listed" ? "g2g_listed" : "sold"}`;
          gp.textContent = gStatus === "sold" ? (sDet.g2g_order_id ? `Vendu G2G #${sDet.g2g_order_id}` : "Vendu G2G") : "En vente G2G";
          gp.title = gStatus === "sold"
            ? "Compte vendu sur G2G (verrouillé contre pool & Eldorado)"
            : "Compte en vente sur G2G (verrouillé contre pool & Eldorado)";
          r.meta.appendChild(gp);
          r.pillNode = gp;
        } else if (gReserved) {
          const grp = document.createElement("span");
          grp.className = "sale-pill g2g_ready";
          grp.textContent = "Prêt pour la vente G2G";
          grp.title = `Réservé automatiquement pour G2G${sDet.g2g_tier ? ` (palier ${sDet.g2g_tier})` : ""} — exclu de la mise en vente auto Eldorado`;
          r.meta.appendChild(grp);
          r.pillNode = grp;
        } else if (!isBanned && (qState === "relogin" || qState === "goal_reached" || qState === "cooldown" || (queueOn && qState === "queued"))) {
          const qp = document.createElement("span");
          qp.className = `queue-pill ${qState}`;
          if (qState === "cooldown") {
            const remS = Number((currentState.pool_state?.cooldown_remaining || {})[pid] || 0);
            if (remS > 0 && remS < 60) {
              qp.textContent = `Pause ${Math.max(1, Math.ceil(remS))}s`;
            } else {
              const remM = remS > 0 ? Math.max(1, Math.ceil(remS / 60)) : 0;
              qp.textContent = remM ? `Pause ${remM}m` : "Pause";
            }
            qp.title = "Pause espacée anti-ban : s'accélère ou se termine automatiquement si un slot en a besoin";
          } else {
            qp.textContent = qState === "relogin" ? "Reconnexion" : (qState === "goal_reached" ? "Objectif OK" : "En file");
          }
          r.meta.appendChild(qp);
          r.pillNode = qp;
        }

        r.apBtn.className = `acc-mini-btn play${isRun ? " stop" : ""}`;
        r.apBtn.textContent = isRun ? "■" : "▶";
        r.apBtn.title = isRun ? "Arrêter Autopilot" : "Lancer Autopilot sur ce compte";
        r.openBtn.title = (sStatus === "sold" && p.username)
          ? "Voir le profil vendu sur Chess.com"
          : "Ouvrir Chrome sur ce compte";
        r.banBtn.className = `acc-mini-btn ban${isBanned ? " active" : ""}`;
        r.banBtn.title = isBanned ? "Retirer le statut Banni (BAN)" : "Marquer ce compte Banni (BAN)";
      }

      if (container.children[idx] !== card) {
        container.insertBefore(card, container.children[idx] || null);
      }
    });
  }
  _renderSidebarPager(filtered.length, totalPages);
  renderBulkSelectionBar();

  if (launchLbl) {
    launchLbl.textContent = "Chrome";
    $("btnLaunch").title = `Ouvrir Chrome · ${activeName}`;
  }
  if ($("activeAccName")) {
    $("activeAccName").textContent = activeName;
  }
  const topElo = $("activeAccElo");
  if (topElo) {
    const bTxt = formatAccountBadgeText(activeUsername, activeId);
    const bInf = getAccountBadgeInfo(activeUsername, activeId);
    const activeSale = (currentState.sale_statuses || {})[activeId] || "";
    const saleTag = activeSale === "listed" ? "En vente" : (activeSale === "sold" ? "Vendu" : "");
    const fullTxt = [bTxt, saleTag].filter(Boolean).join(" · ");
    topElo.classList.toggle("hidden", !fullTxt);
    topElo.classList.toggle("account-badge-ban", !!(bInf && bInf.banned));
    topElo.textContent = fullTxt;
  }
  if ($("btnActiveAccLogs")) {
    $("btnActiveAccLogs").classList.toggle("hidden", !activeId || activeId === "default");
  }

  const apSel = $("apProfileSelect");
  if (apSel) {
    const wanted = currentState.autopilot_profile_id || activeId || "default";
    const selSig = profiles.map((p) => {
      const u = (p.username && p.username.trim()) || "";
      const bTxt = u ? formatAccountBadgeText(u, p.id) : "";
      const pSale = (currentState.sale_statuses || {})[p.id] || "";
      return `${p.id}:${p.label || ""}:${u}:${bTxt}:${pSale}`;
    }).join("|");
    if (apSel.dataset.selSig !== selSig) {
      apSel.dataset.selSig = selSig;
      apSel.innerHTML = "";
      profiles.forEach((p) => {
        const opt = document.createElement("option");
        opt.value = p.id;
        const u = (p.username && p.username.trim()) || "";
        const bTxt = u ? formatAccountBadgeText(u, p.id) : "";
        const pSale = (currentState.sale_statuses || {})[p.id] || "";
        const pSaleTag = pSale === "listed" ? "En vente" : (pSale === "sold" ? "Vendu" : "");
        const metaTag = [bTxt, pSaleTag].filter(Boolean).join(" · ");
        opt.textContent = u
          ? `${p.label || p.id} · ${u}${metaTag ? ` [${metaTag}]` : ""}`
          : `${p.label || p.id} (non connecté)`;
        apSel.appendChild(opt);
      });
    }
    if ([...apSel.options].some((o) => o.value === wanted)) {
      if (apSel.value !== wanted) apSel.value = wanted;
      currentState.autopilot_profile_id = wanted;
    } else if (apSel.options.length > 0) {
      apSel.selectedIndex = 0;
      currentState.autopilot_profile_id = apSel.value;
    }
  }
}

function updateAutopilotControlsUI() {
  if ($("apProfileSelect") && currentState.autopilot_profile_id) {
    $("apProfileSelect").value = currentState.autopilot_profile_id;
  }
  document.querySelectorAll("#apTcGrid .ap-tc-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tc === (currentState.autopilot_time_control || "10"));
  });
  if ($("apTargetEloInput")) $("apTargetEloInput").value = String(currentState.autopilot_target_elo || 2000);
  if ($("apMaxGamesInput")) $("apMaxGamesInput").value = String(currentState.autopilot_max_games || 15);
  if ($("apMaxConcurrentInput")) $("apMaxConcurrentInput").value = String(currentState.autopilot_max_concurrent ?? 0);
  if ($("apMaxReloginInput")) $("apMaxReloginInput").value = String(currentState.autopilot_max_relogin_attempts ?? 3);
  document.querySelectorAll("#apWinrateSeg .seg-btn").forEach((b) => {
    b.classList.toggle("active", Number(b.dataset.winrate) === Number(currentState.autopilot_target_winrate || 100));
  });
  document.querySelectorAll("#apHeadlessSeg .seg-btn").forEach((b) => {
    b.classList.toggle("active", (b.dataset.headless === "true") === !!currentState.autopilot_headless);
  });
  document.querySelectorAll("#apPresetSeg .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.preset === (currentState.autopilot_stealth_preset || "balanced"));
  });
  if ($("chkApQueue")) $("chkApQueue").checked = !!currentState.autopilot_queue_enabled;
  if ($("chkApSmartQuotas")) $("chkApSmartQuotas").checked = currentState.autopilot_smart_quota_allocation !== false;
  const smartMax = Number(currentState.autopilot_smart_quota_max_elo || 2200);
  document.querySelectorAll("#apSmartMaxEloSeg .seg-btn").forEach((b) => {
    b.classList.toggle("active", Number(b.dataset.maxelo || 2200) === smartMax);
  });
  if ($("apSmartMaxEloRow")) {
    $("apSmartMaxEloRow").classList.toggle("hidden", currentState.autopilot_smart_quota_allocation === false);
  }
  if ($("chkApAutoPublish")) $("chkApAutoPublish").checked = currentState.autopilot_auto_publish_on_goal !== false;
  if ($("chkApG2gReserve")) $("chkApG2gReserve").checked = currentState.autopilot_g2g_reserve_enabled !== false;
  if ($("apG2gReservePct") && document.activeElement !== $("apG2gReservePct")) {
    $("apG2gReservePct").value = String(currentState.autopilot_g2g_reserve_pct ?? 20);
  }
  if ($("chkApSellOpeningLoss")) $("chkApSellOpeningLoss").checked = currentState.autopilot_sell_on_opening_loss !== false;
  if ($("chkRefundAutoFill")) $("chkRefundAutoFill").checked = !!currentState.auto_fill_refund_reserve;
  if ($("refundPerTierInput") && document.activeElement !== $("refundPerTierInput")) {
    $("refundPerTierInput").value = String(currentState.refund_reserve_per_tier ?? 2);
  }
  updateSessionSummary();
  if ($("chkApCalibrateModes")) $("chkApCalibrateModes").checked = currentState.autopilot_calibrate_bullet_rapid !== false;
  if ($("chkGamingMode")) $("chkGamingMode").checked = !!currentState.gaming_mode_enabled;
  if ($("selResSkillLevel") && currentState.default_fresh_skill_level) {
    $("selResSkillLevel").value = currentState.default_fresh_skill_level;
  }
  const proxyList = Array.isArray(currentState.autopilot_proxy_pool) ? currentState.autopilot_proxy_pool : [];
  if ($("apProxyPoolInput") && document.activeElement !== $("apProxyPoolInput")) {
    $("apProxyPoolInput").value = proxyList.join("\n");
  }
  if ($("chkApProxiesEnabled")) $("chkApProxiesEnabled").checked = currentState.autopilot_proxies_enabled !== false;
  if ($("apProxyCountBadge")) $("apProxyCountBadge").textContent = String(proxyList.length);
  updateTargetEloModeBadge();
  renderMarketQuotas();
  renderPoolSummary();
}

function updateTargetEloModeBadge() {
  const badge = $("apTargetEloModeBadge");
  if (!badge) return;
  const isAuto = currentState.autopilot_smart_quota_allocation !== false;
  const maxElo = Number(currentState.autopilot_smart_quota_max_elo || 2200);
  badge.textContent = isAuto ? `Auto ≤ ${maxElo}` : "Manuel";
  badge.classList.toggle("is-auto", isAuto);
  badge.classList.toggle("is-manual", !isAuto);
}

const DEFAULT_MARKET_BRACKETS = [
  { key: "2000", label: "2000–2099", price: 1.98, quota: 10, listed: 0, ready: 0, targeting: 0, deficit: 10, pct: 0 },
  { key: "2100", label: "2100–2199", price: 2.48, quota: 10, listed: 0, ready: 0, targeting: 0, deficit: 10, pct: 0 },
  { key: "2200", label: "2200–2299", price: 2.98, quota: 10, listed: 0, ready: 0, targeting: 0, deficit: 10, pct: 0 },
  { key: "2300", label: "2300–2399", price: 3.98, quota: 10, listed: 0, ready: 0, targeting: 0, deficit: 10, pct: 0 },
  { key: "2400", label: "2400+", price: 7.98, quota: 10, listed: 0, ready: 0, targeting: 0, deficit: 10, pct: 0 },
];
const DEFAULT_STOCK_BRACKETS = [
  { key: "fresh_800", label: "Fresh 800", price: 0.05, listed: 0, ready: 0, accounts: [] },
  { key: "fresh_1500", label: "Fresh 1500", price: 0.10, listed: 0, ready: 0, accounts: [] },
  { key: "1200", label: "1200+", price: 0.08, listed: 0, ready: 0, accounts: [] },
  { key: "1300", label: "1300+", price: 0.08, listed: 0, ready: 0, accounts: [] },
];

function renderMarketQuotas() {
  const grid = $("apQuotasGrid");
  const summaryPill = $("apQuotasSummaryPill");
  if (!grid) return;
  const mq = currentState.market_quotas || {};
  const brackets = Array.isArray(mq.brackets) && mq.brackets.length ? mq.brackets : DEFAULT_MARKET_BRACKETS;
  const stockBrackets = Array.isArray(mq.stock_brackets) && mq.stock_brackets.length ? mq.stock_brackets : DEFAULT_STOCK_BRACKETS;
  const totalListed = Number(mq.total_listed ?? brackets.reduce((s, b) => s + Number(b.listed || 0), 0));
  const stockListed = Number(mq.total_stock_listed ?? stockBrackets.reduce((s, b) => s + Number(b.listed || 0), 0));
  const under2000Accounts = Array.isArray(mq.under_2000_accounts) ? mq.under_2000_accounts : [];
  const under2000Listed = Number(mq.under_2000_listed ?? under2000Accounts.length);
  const under2000Ready = Number(mq.under_2000_ready ?? 0);
  const totalListedAll = Number(mq.total_listed_all ?? (totalListed + stockListed + under2000Listed));
  const totalQuota = Number(mq.total_quota ?? brackets.reduce((s, b) => s + Number(b.quota || 0), 0));
  const rrSummaryPill = $("apRefundSummaryPill");
  if (rrSummaryPill) {
    const rrTotal = Number(mq.total_refund_reserve ?? brackets.reduce((s, b) => s + Number(b.refund_count || 0), 0));
    const rrTarget = Number(mq.total_refund_target ?? (brackets.length * Number(mq.refund_reserve_per_tier ?? currentState.refund_reserve_per_tier ?? 2)));
    const rrDeliv = Number(mq.total_refund_delivered ?? 0);
    rrSummaryPill.textContent = rrDeliv > 0 ? `Refund : ${rrTotal}/${rrTarget} (${rrDeliv} livrés)` : `Refund : ${rrTotal}/${rrTarget}`;
  }
  if ($("chkRefundAutoFill")) {
    $("chkRefundAutoFill").checked = !!(mq.auto_fill_refund_reserve ?? currentState.auto_fill_refund_reserve);
  }
  if ($("refundPerTierInput") && document.activeElement !== $("refundPerTierInput")) {
    $("refundPerTierInput").value = String(mq.refund_reserve_per_tier ?? currentState.refund_reserve_per_tier ?? 2);
  }
  if ($("btnFillRefundReserve")) {
    const activeChk = !!($("chkRefundAutoFill") ? $("chkRefundAutoFill").checked : currentState.auto_fill_refund_reserve);
    $("btnFillRefundReserve").classList.toggle("is-muted", !activeChk);
  }
  if (summaryPill) {
    const extraListed = stockListed + under2000Listed;
    summaryPill.textContent = extraListed > 0
      ? `${totalListedAll} en vente (${totalListed}/${totalQuota} + ${extraListed} < 2000)`
      : `${totalListed} / ${totalQuota} en vente`;
  }
  const activeEl = document.activeElement;
  // A refresh must not replace the input while someone is typing.
  if (!activeEl?.matches("#apQuotasGrid .ap-quota-input")) {
    grid.innerHTML = "";
    renderQuotaTiles(grid, brackets, stockBrackets, under2000Accounts, under2000Listed, under2000Ready);
  }
  renderRefundReserveList(mq);
  renderReadyQueue(mq);
}

function renderRefundReserveList(mq) {
  const wrap = $("apRefundReserveWrap");
  if (!wrap) return;
  const activeEl = document.activeElement;
  if (activeEl && wrap.contains(activeEl) && activeEl.classList.contains("ap-refund-note-inp")) {
    return;
  }
  const items = Array.isArray(mq.refund_reserve_accounts) ? mq.refund_reserve_accounts : [];
  const deliveredCount = Number(mq.total_refund_delivered || 0);
  if (!items.length && !deliveredCount) {
    wrap.classList.add("hidden");
    wrap.innerHTML = "";
    return;
  }
  wrap.classList.remove("hidden");
  wrap.innerHTML = "";
  const head = document.createElement("div");
  head.className = "ap-ready-head";
  const title = document.createElement("span");
  title.className = "ap-ready-title";
  title.textContent = `Réserve Refund verrouillée (${items.length})${deliveredCount > 0 ? ` · ${deliveredCount} livré${deliveredCount > 1 ? "s" : ""}` : ""}`;
  head.appendChild(title);
  wrap.appendChild(head);

  if (!items.length) {
    const empty = document.createElement("span");
    empty.className = "section-sub";
    empty.textContent = "Aucun compte actuellement en réserve refund. Coche « Remplir la réserve refund » puis clique sur « Remplir réserve ».";
    wrap.appendChild(empty);
    return;
  }

  const list = document.createElement("div");
  list.className = "ap-refund-list";
  items.forEach((item) => {
    const pid = String(item.profile_id || "");
    const row = document.createElement("div");
    row.className = "ap-refund-row";

    const info = document.createElement("div");
    info.className = "ap-refund-row-info";
    const tierB = document.createElement("span");
    tierB.className = "ap-refund-tier-badge";
    tierB.textContent = item.elo_tier ? `${item.elo_tier}+` : "Refund";
    const nameEl = document.createElement("span");
    nameEl.className = "ap-refund-name";
    nameEl.textContent = item.username || pid;
    const eloEl = document.createElement("span");
    eloEl.className = "ap-refund-elos";
    const parts = [`B ${Number(item.blitz_elo || item.elo || 0)}`];
    if (Number(item.bullet_elo || 0) > 0) parts.push(`Bu ${Number(item.bullet_elo)}`);
    if (Number(item.rapid_elo || 0) > 0) parts.push(`R ${Number(item.rapid_elo)}`);
    eloEl.textContent = parts.join(" · ");
    info.append(tierB, nameEl, eloEl);

    const actions = document.createElement("div");
    actions.className = "ap-refund-row-actions";
    const noteInp = document.createElement("input");
    noteInp.type = "text";
    noteInp.className = "ap-refund-note-inp";
    noteInp.placeholder = "Note / n° commande…";
    noteInp.value = item.refund_note || "";
    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "btn btn-xs ap-refund-fill-btn";
    copyBtn.textContent = "Copier / Utiliser pour un refund";
    copyBtn.title = "Copie toutes les infos (ID, MDP, Mail, MDP mail, URL) et passe en refund_delivered";
    copyBtn.addEventListener("click", () => {
      if (item.delivery_block && navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(item.delivery_block).catch(() => {});
      }
      if (bridge && bridge.use_account_for_refund) {
        bridge.use_account_for_refund(pid, noteInp.value.trim());
      }
    });
    actions.append(noteInp, copyBtn);
    row.append(info, actions);
    list.appendChild(row);
  });
  wrap.appendChild(list);
}

function renderQuotaTiles(grid, brackets, stockBrackets, under2000Accounts, under2000Listed, under2000Ready) {
  const stockBlock = document.createElement("div");
  stockBlock.className = "ap-quota-block";
  const stockTitle = document.createElement("div");
  stockTitle.className = "ap-quota-block-title";
  stockTitle.textContent = "Stock restant · Fresh & 1200/1300";
  const stockGrid = document.createElement("div");
  stockGrid.className = "ap-quota-stock-grid";

  (Array.isArray(stockBrackets) ? stockBrackets : DEFAULT_STOCK_BRACKETS).forEach((b) => {
    const listed = Number(b.listed || 0);
    const readyCount = Number(b.ready || 0);
    const remaining = listed + readyCount;
    const price = Number(b.price ?? 0.08).toFixed(2);
    const tile = document.createElement("div");
    tile.className = `ap-quota-tile ap-quota-stock${remaining > 0 ? " has-items" : ""}`;

    const head = document.createElement("div");
    head.className = "ap-quota-head";
    const rangeEl = document.createElement("span");
    rangeEl.className = "ap-quota-range";
    rangeEl.textContent = b.label || b.key;
    const priceEl = document.createElement("span");
    priceEl.className = "ap-quota-price";
    priceEl.textContent = `$${price}`;
    head.append(rangeEl, priceEl);

    const countEl = document.createElement("div");
    countEl.className = "ap-quota-stock-count";
    countEl.textContent = String(remaining);
    const countLbl = document.createElement("div");
    countLbl.className = "ap-quota-stock-count-lbl";
    countLbl.textContent = remaining > 1 ? "restants" : "restant";

    const badges = document.createElement("div");
    badges.className = "ap-quota-badges";
    const countPill = document.createElement("span");
    countPill.className = "ap-qpill";
    countPill.textContent = `${listed} en vente`;
    badges.appendChild(countPill);
    if (readyCount > 0) {
      const rp = document.createElement("span");
      rp.className = "ap-qpill ready";
      rp.textContent = `+${readyCount} prêt${readyCount > 1 ? "s" : ""}`;
      badges.appendChild(rp);
    }

    tile.append(head, countEl, countLbl, badges);
    stockGrid.appendChild(tile);
  });
  stockBlock.append(stockTitle, stockGrid);
  grid.appendChild(stockBlock);

  const climbBlock = document.createElement("div");
  climbBlock.className = "ap-quota-block";
  const climbTitle = document.createElement("div");
  climbTitle.className = "ap-quota-block-title";
  climbTitle.textContent = "Quotas 2000+";
  const climbGrid = document.createElement("div");
  climbGrid.className = "ap-quota-climb-grid";

  brackets.forEach((b) => {
    const key = String(b.key || "");
    const q = Number(b.quota ?? 10);
    const listed = Number(b.listed ?? 0);
    const targeting = Number(b.targeting ?? 0);
    const readyCount = Number(b.ready ?? 0);
    const deficit = Math.max(0, Number(b.deficit ?? Math.max(0, q - listed - targeting)));
    const pct = Math.min(100, Math.max(0, Number(b.pct ?? (q > 0 ? Math.round((listed / q) * 100) : 0))));
    const price = Number(b.price ?? 1.98).toFixed(2);

    const tile = document.createElement("div");
    tile.className = `ap-quota-tile${deficit === 0 && q > 0 ? " is-full" : ""}${targeting > 0 ? " is-targeting" : ""}`;

    const head = document.createElement("div");
    head.className = "ap-quota-head";
    const rangeEl = document.createElement("span");
    rangeEl.className = "ap-quota-range";
    rangeEl.textContent = b.label || key;
    const priceEl = document.createElement("span");
    priceEl.className = "ap-quota-price";
    priceEl.textContent = `$${price}`;
    head.append(rangeEl, priceEl);

    const bar = document.createElement("div");
    bar.className = "ap-quota-bar";
    const fill = document.createElement("div");
    fill.className = "ap-quota-fill";
    fill.style.width = `${pct}%`;
    bar.appendChild(fill);

    const meta = document.createElement("div");
    meta.className = "ap-quota-meta";
    const rrCount = Number(b.refund_count ?? 0);
    const rrTarget = Number(b.refund_target ?? currentState.refund_reserve_per_tier ?? 2);
    const ratioEl = document.createElement("span");
    ratioEl.textContent = `${listed}/${q} · Refund ${rrCount}/${rrTarget}`;
    meta.appendChild(ratioEl);

    const inpRow = document.createElement("div");
    inpRow.className = "ap-quota-input-row";
    const inpLbl = document.createElement("span");
    inpLbl.className = "ap-quota-input-lbl";
    inpLbl.textContent = "Quota";
    const inp = document.createElement("input");
    inp.type = "number";
    inp.min = "0";
    inp.max = "200";
    inp.className = "ap-quota-input";
    inp.dataset.bracket = key;
    inp.setAttribute("aria-label", `Quota ${rangeEl.textContent}`);
    inp.value = String(q);
    inp.addEventListener("change", () => {
      const nextVal = Math.max(0, Math.min(200, Number(inp.value || 0)));
      inp.value = String(nextVal);
      const nextQuotas = {};
      grid.querySelectorAll(".ap-quota-input").forEach((el) => {
        nextQuotas[el.dataset.bracket] = Math.max(0, Math.min(200, Number(el.value || 0)));
      });
      if (bridge && bridge.save_market_quotas) {
        bridge.save_market_quotas(JSON.stringify(nextQuotas));
      }
    });
    inpRow.append(inpLbl, inp);

    const badges = document.createElement("div");
    badges.className = "ap-quota-badges";
    if (readyCount > 0) {
      const rp = document.createElement("span");
      rp.className = "ap-qpill ready";
      rp.textContent = `+${readyCount} prêt${readyCount > 1 ? "s" : ""}`;
      badges.appendChild(rp);
    }
    if (targeting > 0) {
      const tp = document.createElement("span");
      tp.className = "ap-qpill active";
      tp.textContent = `${targeting} en cours`;
      badges.appendChild(tp);
    }
    if (q > 0 && deficit > 0) {
      const dp = document.createElement("span");
      dp.className = "ap-qpill deficit";
      dp.textContent = `Manque ${deficit}`;
      badges.appendChild(dp);
    } else if (q > 0 && listed >= q) {
      const op = document.createElement("span");
      op.className = "ap-qpill ok";
      op.textContent = "Complet";
      badges.appendChild(op);
    }
    if (rrTarget > 0) {
      const rrPill = document.createElement("span");
      rrPill.className = `ap-qpill ${rrCount >= rrTarget ? "refund-ok" : "refund-warn"}`;
      rrPill.textContent = `Refund ${rrCount}/${rrTarget}`;
      rrPill.title = rrCount >= rrTarget
        ? `Réserve refund complète (${rrCount}/${rrTarget})`
        : `Manque ${rrTarget - rrCount} compte(s) en réserve refund`;
      badges.appendChild(rrPill);
    }

    tile.append(head, bar, meta, inpRow, badges);
    climbGrid.appendChild(tile);
  });
  climbBlock.append(climbTitle, climbGrid);
  grid.appendChild(climbBlock);

  if (under2000Listed <= 0 && under2000Ready <= 0 && under2000Accounts.length <= 0) {
    return;
  }
  const underTile = document.createElement("div");
  underTile.className = `ap-quota-tile ap-quota-under2000${under2000Listed > 0 ? " has-items" : ""}`;
  const uHead = document.createElement("div");
  uHead.className = "ap-quota-under-head";
  const uTitle = document.createElement("span");
  uTitle.className = "ap-quota-range";
  uTitle.textContent = "Autres < 2000 ELO (hors quotas)";
  const uStats = document.createElement("div");
  uStats.className = "ap-quota-under-stats";
  const uCountPill = document.createElement("span");
  uCountPill.className = "ap-qpill";
  uCountPill.textContent = `${under2000Listed} en vente`;
  uStats.appendChild(uCountPill);
  if (under2000Ready > 0) {
    const uReadyPill = document.createElement("span");
    uReadyPill.className = "ap-qpill ready";
    uReadyPill.textContent = `+${under2000Ready} prêt${under2000Ready > 1 ? "s" : ""}`;
    uStats.appendChild(uReadyPill);
  }
  uHead.append(uTitle, uStats);
  underTile.appendChild(uHead);

  if (under2000Accounts.length > 0) {
    const uList = document.createElement("div");
    uList.className = "ap-quota-under-list";
    under2000Accounts.forEach((ua) => {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "ap-under-chip";
      const prTxt = Number(ua.price || 0) > 0 ? ` · $${Number(ua.price).toFixed(2)}` : "";
      chip.textContent = `${ua.username || ua.profile_id} · ${Number(ua.elo || 0)}${prTxt}`;
      chip.title = "Cliquer pour sélectionner ce compte (< 2000 ELO)";
      chip.addEventListener("click", () => {
        if (bridge && bridge.select_browser_profile && ua.profile_id) {
          bridge.select_browser_profile(ua.profile_id);
        }
      });
      uList.appendChild(chip);
    });
    underTile.appendChild(uList);
  }
  grid.appendChild(underTile);
}

function renderReadyQueue(mq) {
  const readyWrap = $("apReadyQueueWrap");
  if (readyWrap) {
    const readyAccounts = Array.isArray(mq.ready_accounts) ? mq.ready_accounts : [];
    readyWrap.classList.toggle("hidden", readyAccounts.length === 0);
    readyWrap.innerHTML = "";
    if (readyAccounts.length > 0) {
      const head = document.createElement("div");
      head.className = "ap-ready-head";
      const title = document.createElement("span");
      title.className = "ap-ready-title";
      title.textContent = `Prêts hors vente (${readyAccounts.length})`;
      const tools = document.createElement("div");
      tools.className = "ap-ready-tools";

      const makeToolBtn = (label, fn) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "btn btn-xs";
        b.textContent = label;
        b.addEventListener("click", fn);
        return b;
      };
      tools.append(
        makeToolBtn("≥ 2200", () => {
          readyAccounts.forEach((ra) => {
            if (Number(ra.elo || 0) >= 2200) selectedPublishPids.add(ra.profile_id);
            else selectedPublishPids.delete(ra.profile_id);
          });
          renderBulkSelectionBar();
          renderBrowserProfiles();
          renderMarketQuotas();
        }),
        makeToolBtn("2150–2199", () => {
          readyAccounts.forEach((ra) => {
            const e = Number(ra.elo || 0);
            if (e >= 2150 && e < 2200) selectedPublishPids.add(ra.profile_id);
            else selectedPublishPids.delete(ra.profile_id);
          });
          renderBulkSelectionBar();
          renderBrowserProfiles();
          renderMarketQuotas();
        }),
        makeToolBtn("Tout", () => {
          readyAccounts.forEach((ra) => selectedPublishPids.add(ra.profile_id));
          renderBulkSelectionBar();
          renderBrowserProfiles();
          renderMarketQuotas();
        }),
        makeToolBtn("Aucun", () => {
          selectedPublishPids.clear();
          renderBulkSelectionBar();
          renderBrowserProfiles();
          renderMarketQuotas();
        })
      );
      head.append(title, tools);

      const chips = document.createElement("div");
      chips.className = "ap-ready-chips";
      readyAccounts.forEach((ra) => {
        const pid = String(ra.profile_id || "");
        const elo = Number(ra.elo || 0);
        const price = Number(ra.price || 1.98).toFixed(2);
        const isSel = selectedPublishPids.has(pid);
        const chip = document.createElement("button");
        chip.type = "button";
        chip.className = `ap-ready-chip${isSel ? " selected" : ""}${elo >= 2140 && elo < 2200 ? " near-2200" : ""}`;
        chip.title = `${ra.username || pid} · ${elo} ELO ($${price})${ra.bracket ? ` · Palier ${ra.bracket}` : " · < 2000 ELO"}`;

        const nameSp = document.createElement("span");
        nameSp.textContent = `${isSel ? "✓ " : ""}${ra.username || pid}`;
        const eloSp = document.createElement("span");
        eloSp.className = "elo-tag";
        eloSp.textContent = `${elo} · $${price}`;
        chip.append(nameSp, eloSp);
        chip.addEventListener("click", () => {
          if (selectedPublishPids.has(pid)) selectedPublishPids.delete(pid);
          else selectedPublishPids.add(pid);
          renderBulkSelectionBar();
          renderBrowserProfiles();
          renderMarketQuotas();
        });
        chips.appendChild(chip);
      });

      const footer = document.createElement("div");
      footer.className = "ap-ready-footer";
      const selectedReady = readyAccounts.filter((ra) => selectedPublishPids.has(String(ra.profile_id || "")));
      const allSelectedIds = Array.from(selectedPublishPids);
      const smartMax = Math.max(2000, Math.min(2400, Number(currentState.autopilot_smart_quota_max_elo || 2400)));
      const sub2200Selected = selectedReady.filter((ra) => Number(ra.elo || 0) < 2200);
      const climbTargets = sub2200Selected.length
        ? sub2200Selected
        : (selectedReady.length ? [] : readyAccounts.filter((ra) => Number(ra.elo || 0) >= 2100 && Number(ra.elo || 0) < 2200));
      const smartClimbTargets = selectedReady.length
        ? selectedReady
        : readyAccounts.filter((ra) => Number(ra.elo || 0) < smartMax);

      const hint = document.createElement("span");
      hint.className = "section-sub";
      hint.textContent = allSelectedIds.length
        ? `${allSelectedIds.length} compte(s) sélectionné(s) pour action`
        : "Clique sur des comptes (ou prête(s)) puis publie ou répartis vers les quotas ELO.";

      const actions = document.createElement("div");
      actions.className = "ap-ready-actions";

      const pubBtn = document.createElement("button");
      pubBtn.type = "button";
      pubBtn.className = "btn btn-xs btn-publish-bulk";
      pubBtn.textContent = `Publier sélection (${allSelectedIds.length})`;
      pubBtn.disabled = allSelectedIds.length === 0;
      pubBtn.addEventListener("click", () => {
        if (!allSelectedIds.length) {
          showToast("Sélectionne d'abord au moins un compte.", "warn");
          return;
        }
        pubBtn.disabled = true;
        setTimeout(() => { pubBtn.disabled = false; }, 3500);
        if (bridge && bridge.publish_accounts_batch) {
          bridge.publish_accounts_batch(JSON.stringify(allSelectedIds));
        }
      });

      const climbBtn = document.createElement("button");
      climbBtn.type = "button";
      climbBtn.className = "btn btn-xs";
      climbBtn.textContent = `Monter → 2200 (${climbTargets.length})`;
      climbBtn.disabled = climbTargets.length === 0;
      climbBtn.title = climbTargets.length
        ? `Lancer vers 2200 ELO : ${climbTargets.map((x) => `${x.username} (${x.elo})`).join(", ")}`
        : "Aucun compte prêt sous 2200 ELO dans la sélection.";
      climbBtn.addEventListener("click", () => {
        if (!climbTargets.length) return;
        const ids = climbTargets.map((x) => x.profile_id);
        if (bridge && bridge.launch_accounts_to_target) {
          bridge.launch_accounts_to_target(JSON.stringify(ids), 2200);
        }
      });

      const smartClimbBtn = document.createElement("button");
      smartClimbBtn.type = "button";
      smartClimbBtn.className = "btn btn-xs";
      smartClimbBtn.textContent = `Répartir quotas ≤ ${smartMax} (${smartClimbTargets.length})`;
      smartClimbBtn.disabled = smartClimbTargets.length === 0;
      smartClimbBtn.title = smartClimbTargets.length
        ? `Activer Répartition auto ≤ ${smartMax} et lancer : ${smartClimbTargets.map((x) => `${x.username} (${x.elo})`).join(", ")}`
        : `Aucun compte prêt sous ${smartMax} ELO.`;
      smartClimbBtn.addEventListener("click", () => {
        if (!smartClimbTargets.length) return;
        const ids = smartClimbTargets.map((x) => x.profile_id);
        if (bridge && bridge.launch_accounts_to_target) {
          bridge.launch_accounts_to_target(JSON.stringify(ids), 0);
        }
      });

      actions.append(smartClimbBtn, climbBtn, pubBtn);
      footer.append(hint, actions);
      readyWrap.append(head, chips, footer);
    }
  }
}

function renderPoolSummary() {
  const pool = currentState.pool_state || {};
  const active = Number(pool.active_count ?? Object.values(apStatesByProfile).filter((x) => x && x.running).length);
  const queued = Number(pool.queued_count ?? 0);
  const maxConc = Number(pool.max_concurrent ?? currentState.autopilot_max_concurrent ?? 0);
  const goalCnt = Number(pool.goal_reached_count ?? 0);
  if ($("apActiveBots")) {
    $("apActiveBots").textContent = maxConc > 0 ? `${active} / ${maxConc}` : `${active}`;
  }
  if ($("apActiveBotsSub")) {
    const isGaming = !!(pool.gaming_mode_enabled ?? currentState.gaming_mode_enabled);
    const capTxt = maxConc > 0 ? `Max ${maxConc}${isGaming ? " (Gaming)" : ""}` : "Illimité";
    const stopCnt = Number(pool.stopping_count ?? 0);
    const coolCnt = Number(pool.cooldown_count ?? 0);
    const coolTxt = coolCnt > 0 ? ` · ${coolCnt} en pause` : "";
    const stopTxt = stopCnt > 0 ? ` · ${stopCnt} arrêt après partie` : "";
    $("apActiveBotsSub").textContent = `${capTxt} · ${queued} en file${coolTxt} · ${goalCnt} prêt(s)${stopTxt}`;
  }
  const poolStopBtn = $("btnApPoolStop");
  if (poolStopBtn) {
    const stopCnt = Number(pool.stopping_count ?? 0);
    if (stopCnt > 0) {
      poolStopBtn.textContent = `Forcer arrêt (${stopCnt})`;
      poolStopBtn.title = "Un clic supplémentaire stoppe immédiatement les parties en cours.";
      poolStopBtn.classList.add("active-stop");
    } else {
      poolStopBtn.textContent = "Tout stopper";
      poolStopBtn.title = "Programme l'arrêt de chaque compte après sa partie en cours (2e clic = arrêt immédiat).";
      poolStopBtn.classList.remove("active-stop");
    }
  }
  renderPoolAccountPicker();
}

function renderPoolAccountPicker() {
  const wrap = $("apPoolPickChips");
  const cntEl = $("apPoolSelCount");
  if (!wrap) return;
  const profiles = Array.isArray(currentState.browser_profiles) ? currentState.browser_profiles : [];
  const excluded = new Set(Array.isArray(currentState.autopilot_pool_excluded) ? currentState.autopilot_pool_excluded : []);
  const poolStates = (currentState.pool_state && currentState.pool_state.states_by_profile) || {};
  const assignedTargets = (currentState.pool_state && currentState.pool_state.assigned_targets) || {};
  const candidates = profiles.filter((p) => {
    const pid = p.id || "default";
    if (!pid || pid === "default") return false;
    const badge = getAccountBadgeInfo(p.username || "", pid);
    if (badge && badge.banned) return false;
    const sStat = (currentState.sale_statuses || {})[pid] || "";
    if (sStat === "listed" || sStat === "sold" || sStat === "refund_reserve" || sStat === "refund_delivered") return false;
    const st = poolStates[pid];
    if (st === "banned") return false;
    return true;
  });
  const poolSig = candidates.map((p) => {
    const pid = p.id || "";
    const st = poolStates[pid] || "";
    const badge = getAccountBadgeInfo(p.username || "", pid);
    const elo = Number((badge && badge.blitz) || (apStatesByProfile[pid] && apStatesByProfile[pid].current_rating) || 0);
    const tgt = Number(assignedTargets[pid] || (apStatesByProfile[pid]?.running ? apStatesByProfile[pid].target_elo : 0) || 0);
    return `${pid}:${excluded.has(pid) ? 0 : 1}:${p.username || p.label || pid}:${st}:${elo}:${tgt}`;
  }).join("|");
  if (wrap.dataset.poolSig === poolSig) {
    if (cntEl) cntEl.textContent = `${candidates.filter((p) => !excluded.has(p.id || "")).length}/${candidates.length}`;
    return;
  }
  wrap.dataset.poolSig = poolSig;
  wrap.innerHTML = "";
  let incCount = 0;
  candidates.forEach((p) => {
    const pid = p.id || "";
    const isInc = !excluded.has(pid);
    if (isInc) incCount += 1;
    const st = poolStates[pid] || "";
    const badge = getAccountBadgeInfo(p.username || "", pid);
    const elo = Number((badge && badge.blitz) || (apStatesByProfile[pid] && apStatesByProfile[pid].current_rating) || 0);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `ap-pool-chip${isInc ? " included" : ""}`;
    const name = (p.username && p.username.trim()) || p.label || pid;
    const tgt = Number(assignedTargets[pid] || (apStatesByProfile[pid]?.running ? apStatesByProfile[pid].target_elo : 0) || 0);
    const suffix = tgt
      ? ` → ${tgt}`
      : (st === "goal_reached" ? (elo ? ` · ${elo} (OK)` : " · OK") : (elo ? ` · ${elo}` : ""));
    btn.textContent = `${isInc ? "✓ " : ""}${name}${suffix}`;
    btn.title = st === "goal_reached"
      ? `${isInc ? "Inclus" : "Exclu"} — Objectif actuel atteint${elo ? ` (${elo} ELO)` : ""} : active Répartition auto ≤ 2400 ou augmente l'ELO cible pour le remonter`
      : (isInc ? "Inclus dans le Pool (clic pour exclure)" : "Exclu du Pool (clic pour inclure)");
    btn.addEventListener("click", () => {
      const curEx = new Set(Array.isArray(currentState.autopilot_pool_excluded) ? currentState.autopilot_pool_excluded : []);
      if (curEx.has(pid)) curEx.delete(pid);
      else curEx.add(pid);
      currentState.autopilot_pool_excluded = Array.from(curEx);
      renderPoolAccountPicker();
      pushConfig();
    });
    wrap.appendChild(btn);
  });
  if (cntEl) cntEl.textContent = `${incCount}/${candidates.length}`;
}

let apStatesByProfile = {};
let captchaAlertsByProfile = {};

function renderCaptchaAlertBanner() {
  const banner = $("apCaptchaAlertBanner");
  if (!banner) return;
  const items = Object.entries(captchaAlertsByProfile);
  banner.classList.toggle("hidden", items.length === 0);
  banner.innerHTML = "";
  if (!items.length) return;
  const head = document.createElement("span");
  head.className = "section-sub";
  head.style.color = "#fcd34d";
  head.textContent = "Vérif manuelle requise :";
  banner.appendChild(head);
  items.forEach(([pid, info]) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-sm";
    btn.style.borderColor = "rgba(245,158,11,0.55)";
    btn.style.color = "#fef3c7";
    btn.textContent = `↗ ${info.label || pid} (Ouvrir Chrome)`;
    btn.addEventListener("click", () => {
      delete captchaAlertsByProfile[pid];
      renderCaptchaAlertBanner();
      currentState.active_browser_profile = pid;
      currentState.autopilot_profile_id = pid;
      renderBrowserProfiles();
      if (bridge && bridge.launch_browser_profile) bridge.launch_browser_profile(pid);
    });
    banner.appendChild(btn);
  });
}
let apLogsByProfile = {};
const MAX_AP_LOG_DOM = 200;

function _renderApLogList(pid) {
  const list = $("apLogList");
  if (!list) return;
  const logs = apLogsByProfile[pid] || [];
  if (logs.length === 0) {
    if (list.dataset.logPid !== pid || list.dataset.logCount !== "0") {
      list.dataset.logPid = pid;
      list.dataset.logCount = "0";
      list.innerHTML = '<div class="ap-log-row">Choisis un compte connecté, une cadence et ton objectif ELO puis clique sur « Lancer Autopilot ».</div>';
    }
    return;
  }
  const prevPid = list.dataset.logPid;
  const prevCount = Number(list.dataset.logCount || 0);
  const canAppend = prevPid === pid && prevCount > 0 && logs.length >= prevCount && list.children.length > 0 && list.children.length <= MAX_AP_LOG_DOM;
  if (canAppend) {
    if (logs.length === prevCount) return;
    const frag = document.createDocumentFragment();
    const startIdx = Math.max(prevCount, logs.length - MAX_AP_LOG_DOM);
    for (let i = startIdx; i < logs.length; i += 1) {
      const l = logs[i];
      const row = document.createElement("div");
      row.className = `ap-log-row ${l.kind || "info"}`;
      row.textContent = l.line || "";
      frag.appendChild(row);
    }
    list.appendChild(frag);
    while (list.children.length > MAX_AP_LOG_DOM) {
      list.removeChild(list.firstChild);
    }
    list.dataset.logCount = String(logs.length);
    list.scrollTop = list.scrollHeight;
    return;
  }
  list.dataset.logPid = pid;
  list.dataset.logCount = String(logs.length);
  const slice = logs.length > MAX_AP_LOG_DOM ? logs.slice(-MAX_AP_LOG_DOM) : logs;
  const frag = document.createDocumentFragment();
  slice.forEach((l) => {
    const row = document.createElement("div");
    row.className = `ap-log-row ${l.kind || "info"}`;
    row.textContent = l.line || "";
    frag.appendChild(row);
  });
  list.innerHTML = "";
  list.appendChild(frag);
  list.scrollTop = list.scrollHeight;
}

function renderApAccountStrip() {
  const strip = $("apRunningStrip");
  if (!strip) return;
  const profiles = Array.isArray(currentState.browser_profiles) ? currentState.browser_profiles : [];
  const selPid = currentState.autopilot_profile_id || "default";
  const runningProfiles = profiles.filter((p) => (apStatesByProfile[p.id || "default"] || {}).running);
  strip.classList.toggle("hidden", runningProfiles.length === 0);
  if (runningProfiles.length === 0) {
    strip.dataset.stripSig = "";
    strip.innerHTML = "";
    return;
  }
  const stripSig = `${selPid}|` + runningProfiles.map((p) => {
    const pid = p.id || "default";
    const pst = apStatesByProfile[pid] || {};
    return `${pid}:${p.username || p.label || pid}:${pst.wins || 0}:${pst.losses || 0}`;
  }).join(",");
  if (strip.dataset.stripSig === stripSig) return;
  strip.dataset.stripSig = stripSig;
  strip.innerHTML = "";

  const lblHead = document.createElement("span");
  lblHead.className = "section-sub";
  lblHead.textContent = "Actifs :";
  strip.appendChild(lblHead);

  runningProfiles.forEach((p) => {
    const pid = p.id || "default";
    const pst = apStatesByProfile[pid] || {};
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = `ap-run-pill ${pid === selPid ? "active" : ""}`;
    const name = p.username || p.label || pid;
    chip.textContent = `● ${name} (${pst.wins || 0}V/${pst.losses || 0}D)`;
    chip.addEventListener("click", () => {
      currentState.autopilot_profile_id = pid;
      if ($("apProfileSelect")) $("apProfileSelect").value = pid;
      renderApAccountStrip();
      _renderApLogList(pid);
      renderAutopilotState(apStatesByProfile[pid]);
    });
    strip.appendChild(chip);
  });
}

function renderAutopilotState(st) {
  if (!st) return;
  const pid = st.profile_id || currentState.autopilot_profile_id || "default";
  apStatesByProfile[pid] = st;
  const anyRunning = Object.values(apStatesByProfile).some((x) => x && x.running);
  const dot = $("apLiveDot");
  if (dot) dot.classList.toggle("hidden", !anyRunning);
  renderApAccountStrip();
  if (pid !== (currentState.autopilot_profile_id || "default")) return;

  const running = !!st.running;

  const badge = $("apStatusBadge");
  if (badge) {
    badge.classList.remove("off", "panic");
    if (st.phase === "error") {
      badge.textContent = "Alerte / Arrêt";
      badge.classList.add("panic");
    } else if (running && st.stop_after_game) {
      badge.textContent = "Arrêt après partie...";
      badge.classList.add("panic");
    } else if (st.phase === "relogin") {
      badge.textContent = "Reconnexion auto...";
    } else if (st.phase === "done") {
      badge.textContent = "Objectif atteint";
    } else if (st.phase === "max_games") {
      badge.textContent = "Limite parties";
      badge.classList.add("off");
    } else if (running) {
      badge.textContent = st.headless ? "Actif · Caché" : "Actif · Visible";
    } else {
      badge.textContent = "Inactif";
      badge.classList.add("off");
    }
  }

  const btn = $("btnApToggle");
  if (btn) {
    btn.textContent = running
      ? (st.stop_after_game ? "Forcer arrêt immédiat" : "Arrêter Autopilot")
      : "Lancer Autopilot";
    btn.classList.toggle("active-stop", running);
  }
  if ($("apPhaseLabel")) {
    const baseTxt = st.status || "En attente";
    $("apPhaseLabel").textContent = (running && st.stop_after_game)
      ? `Arrêt programmé après cette partie · ${baseTxt}`
      : baseTxt;
  }

  const curR = typeof st.current_rating === "number" ? st.current_rating : null;
  const startR = typeof st.start_rating === "number" ? st.start_rating : curR;
  const tgtR = Number(st.target_elo || currentState.autopilot_target_elo || 2000);
  if ($("apCurElo")) {
    if (curR !== null) {
      const diff = startR !== null ? curR - startR : 0;
      const sign = diff > 0 ? `+${diff}` : (diff < 0 ? `${diff}` : "=");
      $("apCurElo").textContent = startR !== null && diff !== 0 ? `${curR} (${sign})` : `${curR}`;
      $("apCurElo").className = `stat-value ${curR >= tgtR ? "good" : ""}`;
    } else {
      $("apCurElo").textContent = "—";
      $("apCurElo").className = "stat-value";
    }
  }
  if ($("apEloGoalSub")) $("apEloGoalSub").textContent = `Objectif : ${tgtR} ELO`;

  const w = Number(st.wins || 0), d = Number(st.draws || 0), l = Number(st.losses || 0);
  const gp = Number(st.games_played || 0), mg = Number(st.max_games || currentState.autopilot_max_games || 15);
  if ($("apSessionWdl")) $("apSessionWdl").textContent = `${w}V · ${d}N · ${l}D`;
  if ($("apGamesCountSub")) $("apGamesCountSub").textContent = `${gp} / ${mg} parties`;
  if ($("apObservedWinrate")) {
    const observed = st.winrate_observed_pct;
    const sample = Number(st.winrate_sample_size || 0);
    const target = Number(st.target_winrate || currentState.autopilot_target_winrate || 100);
    $("apObservedWinrate").textContent = `Cible ${target}% · ` + (sample && observed != null
      ? `observé ${Number(observed).toFixed(1)}% sur ${sample} parties`
      : "calibration en attente") + (st.winrate_limited ? " · limite de niveau atteinte" : "");
  }
  if ($("apLiveMove")) $("apLiveMove").textContent = st.current_eval_text || "—";
  if ($("apPlySub")) $("apPlySub").textContent = `Coup #${Number(st.current_ply || 0)}`;
  if ($("apAnalysisMove")) $("apAnalysisMove").textContent = st.current_move_text || st.current_eval_text || "—";
  if ($("apAnalysisMeta")) $("apAnalysisMeta").textContent = st.current_source_text || st.status || "En attente d'une partie";

  let pct = 0;
  if (curR !== null && tgtR > 0) {
    if (curR >= tgtR) pct = 100;
    else if (startR !== null && tgtR > startR) {
      pct = Math.max(0, Math.min(99, Math.round(((curR - startR) / (tgtR - startR)) * 100)));
    }
  }
  if ($("apProgressPct")) $("apProgressPct").textContent = `${pct}%`;
  if ($("apProgressFill")) $("apProgressFill").style.width = `${pct}%`;
}

function appendAutopilotLog(line, kind = "info", profileId = "") {
  const pid = profileId || currentState.autopilot_profile_id || "default";
  const arr = (apLogsByProfile[pid] = apLogsByProfile[pid] || []);
  arr.push({ line, kind });
  if (arr.length > 80) arr.splice(0, arr.length - 80);
  if (pid !== (currentState.autopilot_profile_id || "default")) return;
  const list = $("apLogList");
  if (!list || !line) return;
  if (list.children.length === 1 && list.children[0].textContent.includes("Choisis un compte")) {
    list.innerHTML = "";
  }
  const row = document.createElement("div");
  row.className = `ap-log-row ${kind}`;
  row.textContent = line;
  list.appendChild(row);
  while (list.children.length > 80) list.removeChild(list.firstChild);
  list.scrollTop = list.scrollHeight;
}

function renderStatus(text, kind) {
  $("statusText").textContent = text;
  const pill = $("statusPill");
  pill.classList.remove("connected", "scanning", "error");
  if (kind) pill.classList.add(kind);
}

function renderSystemMetrics(metrics) {
  const pill = $("sysMetricsPill");
  const txtEl = $("sysMetricsText");
  if (!pill || !txtEl || !metrics || typeof metrics !== "object") return;
  const cpu = typeof metrics.cpu_pct === "number" ? metrics.cpu_pct : null;
  const ramPct = typeof metrics.ram_pct === "number" ? metrics.ram_pct : null;
  const ramUsed = typeof metrics.ram_used_gb === "number" ? metrics.ram_used_gb : null;
  const ramTot = typeof metrics.ram_total_gb === "number" ? metrics.ram_total_gb : null;
  const cpuTxt = cpu !== null ? `CPU ${Math.round(cpu)}%` : "CPU —%";
  const ramTxt = ramPct !== null ? `RAM ${Math.round(ramPct)}%` : "RAM —%";
  const ramGbSuffix = (ramUsed !== null && ramTot !== null) ? ` (${ramUsed.toFixed(1)}/${ramTot.toFixed(1)} Go)` : "";
  txtEl.textContent = `${cpuTxt} · ${ramTxt}${ramGbSuffix}`;
  pill.classList.remove("warn", "crit");
  if ((ramPct !== null && ramPct >= 94) || (cpu !== null && cpu >= 92)) {
    pill.classList.add("crit");
  } else if ((ramPct !== null && ramPct >= 85) || (cpu !== null && cpu >= 80)) {
    pill.classList.add("warn");
  }
  pill.title = `Processeur : ${cpu !== null ? `${cpu.toFixed(1)}%` : "n/d"} · Mémoire RAM : ${ramUsed !== null && ramTot !== null ? `${ramUsed.toFixed(2)} Go / ${ramTot.toFixed(2)} Go (${ramPct !== null ? ramPct.toFixed(1) : "?"}%)` : "n/d"}`;
}

let lastAnalysisSig = "";

function renderAnalysis(payload) {
  if (!payload) return;
  const cands = payload.candidates || [];
  if (cands.length === 0 && !payload.source_label) return;

  const sig = JSON.stringify([
    payload.selected_move,
    payload.source_label,
    cands.map((c) => [c.uci, c.eval_str]),
  ]);
  const changed = sig !== lastAnalysisSig;
  lastAnalysisSig = sig;

  const top = cands[0] || null;
  const delayChip = $("delayChip");
  const gameDelayChip = $("gameDelayChip");
  if (cands.length === 0) {
    $("bestSan").textContent = payload.source_label && payload.source_label.includes("mat") ? "MAT" : "FIN";
    $("bestUci").textContent = payload.source_label || "Partie terminée";
    $("metaSource").textContent = payload.source_label || "Fin de partie";
    if (delayChip) delayChip.classList.add("hidden");
    if (gameDelayChip) gameDelayChip.classList.add("hidden");
  } else {
    $("bestSan").textContent = payload.selected_san || (top && top.san) || payload.selected_move;
    $("bestUci").textContent = `(${payload.selected_move})`;
    $("metaSource").textContent = `${payload.source_label} · prof. ${payload.depth} · ${payload.elapsed_ms} ms`;

    if (payload.delay_sec && payload.delay_sec > 0) {
      const delayTxt = `Attends ~${payload.delay_sec.toFixed(1)}s (${payload.delay_reason})`;
      if (delayChip) {
        delayChip.textContent = delayTxt;
        delayChip.classList.remove("hidden");
      }
      if (gameDelayChip) {
        gameDelayChip.textContent = delayTxt;
        gameDelayChip.classList.remove("hidden");
      }
    } else {
      if (delayChip) delayChip.classList.add("hidden");
      if (gameDelayChip) gameDelayChip.classList.add("hidden");
    }
  }

  // White-perspective eval bar (0..100%)
  const ratio = Math.max(5, Math.min(95, (payload.white_ratio ?? 0.5) * 100));
  $("evalFill").style.width = `${ratio.toFixed(1)}%`;
  $("evalBadge").textContent = payload.my_eval_str || (top && top.eval_str) || "0.00";

  const verdict = $("evalVerdict");
  if (payload.my_eval_verdict) {
    verdict.textContent = payload.my_eval_verdict;
    verdict.classList.remove("good", "bad");
    if (payload.my_eval_class) verdict.classList.add(payload.my_eval_class);
  }

  // Opening ECO & Clocks
  const opPill = $("openingPill");
  if (payload.opening_label && payload.opening_label !== "Ouverture non identifiée") {
    opPill.textContent = payload.opening_label;
    opPill.classList.remove("hidden");
  } else {
    opPill.classList.add("hidden");
  }

  const phPill = $("phasePill");
  if (payload.game_phase) {
    phPill.textContent = payload.game_phase;
    phPill.classList.remove("hidden");
  } else {
    phPill.classList.add("hidden");
  }

  const matPill = $("matDeltaPill");
  if (payload.material_delta) {
    matPill.textContent = payload.material_delta;
    matPill.classList.remove("hidden");
  } else {
    matPill.classList.add("hidden");
  }

  const motifChip = $("moveMotifChip");
  if (payload.move_motif) {
    motifChip.textContent = payload.move_motif;
    motifChip.classList.remove("hidden");
  } else {
    motifChip.classList.add("hidden");
  }

  const adaptPill = $("adaptEloPill");
  if (adaptPill) {
    adaptPill.classList.remove("relaxed", "boosted");
    const eff = payload.effective_elo;
    const cfgElo = payload.configured_elo;
    if (eff !== null && eff !== undefined && cfgElo !== null && cfgElo !== undefined) {
      const diff = eff - cfgElo;
      if (diff <= -80) {
        adaptPill.textContent = `Relâché : ${eff} ELO`;
        adaptPill.classList.add("relaxed");
      } else if (diff >= 50) {
        adaptPill.textContent = `Focus : ${eff} ELO`;
        adaptPill.classList.add("boosted");
      } else {
        adaptPill.textContent = `Cible : ${eff} ELO`;
      }
      adaptPill.classList.remove("hidden");
    } else {
      adaptPill.classList.add("hidden");
    }
  }

  const clkGroup = $("clockGroup");
  if (payload.my_clock_str || payload.opp_clock_str) {
    $("myClockPill").textContent = `Toi ${payload.my_clock_str || "—"}`;
    $("oppClockPill").textContent = `Adv ${payload.opp_clock_str || "—"}`;
    $("myClockPill").classList.toggle("low", payload.my_clock_sec !== null && payload.my_clock_sec !== undefined && payload.my_clock_sec < 25);
    clkGroup.classList.remove("hidden");
  } else {
    clkGroup.classList.add("hidden");
  }

  const thrBanner = $("threatBanner");
  if (payload.opp_threat_mate) {
    thrBanner.classList.remove("warn");
    $("threatText").textContent = `Menace adverse : mat forcé en ${payload.opp_threat_mate} (${payload.opp_threat_uci || ""}) !`;
    thrBanner.classList.remove("hidden");
  } else if (payload.opp_threat_piece) {
    thrBanner.classList.add("warn");
    $("threatText").textContent = `Pièce en prise : ${payload.opp_threat_piece} (${payload.opp_threat_uci || ""}) !`;
    thrBanner.classList.remove("hidden");
  } else {
    thrBanner.classList.remove("warn");
    thrBanner.classList.add("hidden");
  }

  // Only rebuild PV DOM when analysis actually changes (prevents 4Hz flicker!)
  if (!changed) return;

  const list = $("pvList");
  list.innerHTML = "";
  if (cands.length === 0) {
    list.innerHTML = `<div class="pv-empty">${payload.source_label || "Partie terminée."}</div>`;
    return;
  }
  cands.slice(0, 3).forEach((c, idx) => {
    const row = document.createElement("div");
    row.className = "pv-item animate-in";
    row.tabIndex = 0;
    const scoreStr = c.my_eval_str || c.eval_str || "0.00";
    const scoreCls = scoreStr.startsWith("+") && scoreStr !== "+0.00" ? "pos" : (scoreStr.startsWith("-") ? "neg" : "");

    const dot = document.createElement("span");
    dot.className = `pv-dot rank-${idx + 1}`;
    const mvEl = document.createElement("span");
    mvEl.className = "pv-move";
    mvEl.textContent = c.san || "";
    const scEl = document.createElement("span");
    scEl.className = `pv-score ${scoreCls}`;
    scEl.textContent = scoreStr;
    const lineEl = document.createElement("span");
    lineEl.className = "pv-line";
    lineEl.textContent = (c.pv_uci || []).join(" ");
    row.append(dot, mvEl, scEl, lineEl);

    const preview = () => bridge && bridge.preview_move(c.uci || "");
    const clearPreview = () => bridge && bridge.preview_move("");
    row.addEventListener("mouseenter", preview);
    row.addEventListener("mouseleave", clearPreview);
    row.addEventListener("focus", preview);
    row.addEventListener("blur", clearPreview);
    list.appendChild(row);
  });
}

let lastHistorySig = "";

function renderRecentGamesSummary(game) {
  if (!game) return;
  const sessEl = $("sessionStatsLabel");
  if (sessEl) {
    if (game.session_games_count && game.session_avg_acc !== null && game.session_avg_acc !== undefined) {
      const wdl = game.session_wdl;
      const wdlTxt = wdl && (wdl.w + wdl.d + wdl.l > 0) ? ` · ${wdl.w}V/${wdl.d}N/${wdl.l}D` : "";
      sessEl.textContent = `Session : ${game.session_games_count} partie(s) · ${game.session_avg_acc.toFixed(1)}%${wdlTxt}`;
      sessEl.classList.remove("hidden");
    } else {
      sessEl.classList.add("hidden");
    }
  }

  const recentList = $("recentGamesList");
  if (recentList) {
    const games = game.recent_games || [];
    const wdl = game.session_wdl || { w: 0, d: 0, l: 0 };
    if ($("recentWdlBadge")) {
      $("recentWdlBadge").textContent = `${wdl.w}V · ${wdl.d}N · ${wdl.l}D`;
    }
    recentList.innerHTML = "";
    if (games.length > 0) {
      games.forEach((g) => {
        const row = document.createElement("div");
        const hasPgnFile = Boolean(g.game_file);
        row.className = hasPgnFile ? "recent-game-row has-pgn" : "recent-game-row";
        const wdlCode = g.wdl || "?";
        const pill = document.createElement("span");
        pill.className = `wdl-pill wdl-${wdlCode}`;
        pill.textContent = wdlCode;
        const typePill = document.createElement("span");
        const isBot = Boolean(g.is_bot_game || g.opponent_type === "bot");
        typePill.className = `opp-type-pill ${isBot ? "bot" : "human"}`;
        typePill.textContent = isBot ? "BOT" : "HUM";
        const op = document.createElement("span");
        const oppName = g.opp_username ? `vs ${g.opp_username}` : "";
        const oppElo = g.opp_rating ? ` (${g.opp_rating})` : "";
        const account = g.my_username || (g.profile_id ? `Profil ${g.profile_id}` : "Compte non enregistré");
        const myElo = g.my_rating ? ` (${g.my_rating})` : "";
        const mode = {
          manual_assisted: "Manuel assisté",
          auto_move_enabled: "Auto-coup activé",
          autopilot: "Autopilot",
          mixed: "Mode mixte",
        }[g.play_mode] || "Mode non enregistré";
        const eloTag = g.configured_elo ? ` · [${g.configured_elo} ELO]` : (g.configured_mode === "stockfish_max" ? " · [Max]" : "");
        const acplTag = g.avg_acpl !== null && g.avg_acpl !== undefined ? ` · ${g.avg_acpl.toFixed(0)} ACPL` : "";
        const vsPrefix = oppName ? `${oppName}${oppElo} · ` : (oppElo ? `vs Adv${oppElo} · ` : "");
        op.textContent = `${account}${myElo} · ${mode} · ${vsPrefix}${g.opening || "Ouverture non identifiée"}${eloTag}${acplTag}`;
        const acc = document.createElement("span");
        acc.style.fontWeight = "600";
        acc.textContent = g.accuracy_pct !== null && g.accuracy_pct !== undefined ? `${g.accuracy_pct.toFixed(1)}%` : "—";
        if (Number.isInteger(g.accuracy_evaluated_moves)) {
          const source = g.accuracy_source === "stockfish_postgame" ? "Stockfish après partie" : "Analyse locale";
          acc.title = `${source} · ${g.accuracy_evaluated_moves} coup(s) évalué(s) sur ${g.my_moves_played}`;
        }
        const dt = document.createElement("span");
        dt.style.color = "var(--text-muted)";
        dt.textContent = g.date || "";
        row.append(pill, typePill, op, acc, dt);
        if (hasPgnFile) {
          const pgnBtn = document.createElement("button");
          pgnBtn.type = "button";
          pgnBtn.className = "btn-pgn-mini";
          pgnBtn.textContent = "PGN";
          pgnBtn.title = "Copier le PGN complet de cette partie";
          pgnBtn.addEventListener("click", () => bridge && bridge.copy_archived_pgn(g.game_file));
          row.appendChild(pgnBtn);
        }
        recentList.appendChild(row);
      });
    } else {
      const empty = document.createElement("div");
      empty.className = "pv-empty";
      empty.textContent = "Termine une partie pour retrouver ici ton bilan, ton ACPL et ton résultat.";
      recentList.appendChild(empty);
    }
  }
}

function renderGameState(game) {
  if (!game) return;
  lastGamePayload = game;
  const moves = game.history || [];
  const badge = $("gameMoveBadge");
  if (moves.length > 0) {
    badge.textContent = String(moves.length);
    badge.classList.remove("hidden");
  } else {
    badge.classList.add("hidden");
  }

  const gameOp = $("gameOpeningLabel");
  if (game.opening_label && game.opening_label !== "Ouverture non identifiée") {
    gameOp.textContent = game.opening_label;
    gameOp.classList.remove("hidden");
  } else {
    gameOp.classList.add("hidden");
  }

  renderRecentGamesSummary(game);

  // Update last-move banner on the main Analyse tab
  const banner = $("lastMoveBanner");
  const lastMove = moves.length > 0 ? moves[moves.length - 1] : null;
  if (lastMove) {
    const who = lastMove.is_mine ? "Ton coup" : "Coup adverse";
    $("lastMoveText").textContent = `${who} : ${lastMove.san} (${lastMove.delta_str || ""} · ${lastMove.meaning})`;
    const qPill = $("lastMoveQuality");
    qPill.textContent = lastMove.quality_label;
    qPill.className = `quality-pill ${lastMove.quality_cls}`;
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }

  $("gameSideLabel").textContent = game.side_label || "En attente d'une partie";
  const matEl = $("statMaterial");
  matEl.textContent = game.current_meaning || "Équilibre";
  matEl.className = `stat-value ${game.current_class || ""}`;
  $("statMyMoves").textContent = `${game.my_moves_count || 0} coup(s) joué(s)`;

  const accEl = $("statAccuracy");
  accEl.textContent = game.accuracy_pct !== null && game.accuracy_pct !== undefined ? `${game.accuracy_pct.toFixed(1)}%` : "—";

  const liveAcc = $("liveAccPill");
  if (liveAcc) {
    liveAcc.classList.remove("good", "warn", "high");
    if (game.accuracy_pct !== null && game.accuracy_pct !== undefined) {
      const acplTxt = (game.avg_acpl !== null && game.avg_acpl !== undefined) ? ` · ${game.avg_acpl.toFixed(0)} ACPL` : "";
      liveAcc.textContent = `Précision : ${game.accuracy_pct.toFixed(1)}%${acplTxt}`;
      const targetCap = currentState.mode === "elo_custom" ? currentState.custom_elo : (currentState.mode === "elo_1500" ? 1500 : 2000);
      if (currentState.mode !== "stockfish_max" && currentState.mode !== "stockfish_api" && targetCap < 1750 && game.accuracy_pct >= 90.0 && (game.my_moves_count || 0) >= 6) {
        liveAcc.classList.add("high");
      } else if (game.accuracy_pct >= 80.0) {
        liveAcc.classList.add("good");
      } else {
        liveAcc.classList.add("warn");
      }
    } else {
      liveAcc.textContent = "Précision : —";
    }
  }
  const noteParts = [
    game.avg_note_10 !== null && game.avg_note_10 !== undefined ? `Note : ${game.avg_note_10.toFixed(1)}/10` : "Note : —",
  ];
  if (game.avg_acpl !== null && game.avg_acpl !== undefined) {
    noteParts.push(`ACPL ${game.avg_acpl.toFixed(0)}`);
  }
  if (game.estimated_elo !== null && game.estimated_elo !== undefined) {
    noteParts.push(`~${game.estimated_elo} ELO`);
  }
  $("statNoteAvg").textContent = noteParts.join(" · ");

  $("statOppAccuracy").textContent = game.opp_accuracy_pct !== null && game.opp_accuracy_pct !== undefined ? `${game.opp_accuracy_pct.toFixed(1)}%` : "—";
  const winStr = game.win_chance_pct !== null && game.win_chance_pct !== undefined ? ` · ${game.win_chance_pct.toFixed(0)}% gain` : "";
  $("statVerdictGlobal").textContent = (game.verdict_global || "En attente") + winStr;
  $("chartCurrentScore").textContent = game.current_eval_str || "0.00";

  const bd = game.breakdown || {};
  $("qualityBreakdown").innerHTML = `
    <span class="quality-pill q-best">Meilleurs : ${bd.best || 0}</span>
    <span class="quality-pill q-good">Bons : ${bd.good || 0}</span>
    <span class="quality-pill q-inacc">Imprécisions : ${bd.inacc || 0}</span>
    <span class="quality-pill q-blunder">Erreurs / Gaffes : ${bd.err || 0}</span>
  `;

  const sig = JSON.stringify([historyFilter, moves.map((m) => [m.ply, m.my_cp, m.quality_label])]);
  if (sig === lastHistorySig) return;
  lastHistorySig = sig;

  // Draw dual-tone SVG eval curve (emerald above 0, crimson below 0) + key error/blunder markers
  const leftPad = 26, rightPad = 6, w = 640, h = 132, mid = 66;
  const plotW = w - leftPad - rightPad;
  const markersEl = $("evalMarkers");
  if (moves.length > 0) {
    const series = [0, ...moves.map((m) => m.my_cp || 0)];
    const maxIdx = Math.max(1, series.length - 1);
    chartHoverSeries = series.map((val, i) => {
      const x = leftPad + (i / maxIdx) * plotW;
      const clamped = Math.max(-800, Math.min(800, val));
      const y = mid - (clamped / 800) * (mid - 8);
      const m = i === 0 ? null : moves[i - 1];
      return {
        x,
        y,
        move: m,
        label: m ? `#${m.ply} · ${m.is_mine ? "Toi" : "Adv"} ${m.san} (${m.eval_str} · ${m.q_text})` : "Position initiale (0.00)",
      };
    });
    const pts = chartHoverSeries.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`);
    const lastX = chartHoverSeries[chartHoverSeries.length - 1].x.toFixed(1);
    const areaPath = `M${leftPad},${mid} L${pts.join(" L")} L${lastX},${mid} Z`;
    $("evalLinePos").setAttribute("points", pts.join(" "));
    $("evalLineNeg").setAttribute("points", pts.join(" "));
    $("evalAreaPos").setAttribute("d", areaPath);
    $("evalAreaNeg").setAttribute("d", areaPath);

    if (markersEl) {
      markersEl.innerHTML = "";
      chartHoverSeries.forEach((p) => {
        if (!p.move) return;
        const qt = p.move.q_text || "";
        if (qt === "Gaffe" || qt === "Erreur") {
          const c = document.createElementNS("http://www.w3.org/2000/svg", "circle");
          c.setAttribute("cx", p.x.toFixed(1));
          c.setAttribute("cy", p.y.toFixed(1));
          c.setAttribute("r", qt === "Gaffe" ? "3.8" : "3.0");
          c.setAttribute("fill", "#f85149");
          c.setAttribute("stroke", "#0d1117");
          c.setAttribute("stroke-width", "1.2");
          markersEl.appendChild(c);
        } else if (qt === "Imprécision" && p.move.is_mine) {
          const c = document.createElementNS("http://www.w3.org/2000/svg", "circle");
          c.setAttribute("cx", p.x.toFixed(1));
          c.setAttribute("cy", p.y.toFixed(1));
          c.setAttribute("r", "2.6");
          c.setAttribute("fill", "#d29922");
          c.setAttribute("stroke", "#0d1117");
          c.setAttribute("stroke-width", "1");
          markersEl.appendChild(c);
        }
      });
    }
  } else {
    chartHoverSeries = [];
    $("evalLinePos").setAttribute("points", "");
    $("evalLineNeg").setAttribute("points", "");
    $("evalAreaPos").setAttribute("d", "");
    $("evalAreaNeg").setAttribute("d", "");
    if (markersEl) markersEl.innerHTML = "";
    if ($("evalCrosshair")) $("evalCrosshair").style.display = "none";
    $("evalHoverDot").style.display = "none";
  }

  // Render move history (newest first, filtered by historyFilter)
  const list = $("historyList");
  const filtered = moves.filter((m) => {
    if (historyFilter === "mine") return !!m.is_mine;
    if (historyFilter === "err") return ["Imprécision", "Erreur", "Gaffe"].includes(m.q_text);
    return true;
  });
  if (filtered.length === 0) {
    const emptyMsg = moves.length === 0
      ? "Joue ou observe une partie pour voir l'analyse coup par coup ici."
      : "Aucun coup ne correspond à ce filtre.";
    list.innerHTML = `<div class="pv-empty">${emptyMsg}</div>`;
    return;
  }
  list.innerHTML = "";
  [...filtered].reverse().forEach((m) => {
    const row = document.createElement("div");
    row.className = `hist-row ${m.is_mine ? "mine" : "opp"}`;
    const showCoach = m.best_san && ["Imprécision", "Erreur", "Gaffe"].includes(m.q_text);
    const coachHtml = showCoach ? ` <span class="hist-coach">· Meilleur : ${m.best_san}</span>` : "";
    row.innerHTML = `
      <span class="hist-num">#${m.ply}</span>
      <span class="hist-side">${m.is_mine ? "Toi" : "Adv."}</span>
      <span class="hist-san">${m.san}</span>
      <span class="hist-meaning">${m.delta_str || ""} · ${m.eval_str} (${m.meaning})${coachHtml}</span>
      <span class="quality-pill ${m.quality_cls}">${m.quality_label}</span>
    `;
    list.appendChild(row);
  });
}

function renderGPU(gpuPayload) {
  if (!gpuPayload) return;
  $("gpuHeadline").textContent = gpuPayload.headline || "Diagnostic GPU & estimation ELO local";
  const body = $("gpuBody");
  body.innerHTML = "";
  (gpuPayload.profiles || []).forEach((p) => {
    const card = document.createElement("div");
    card.className = "gpu-card";
    card.innerHTML = `
      <div class="gpu-card-top">
        <span>${p.backend} · ${p.model}</span>
        <span class="gpu-card-elo">${p.elo} (${p.vram})</span>
      </div>
      <div class="gpu-card-notes">${p.notes}</div>
    `;
    body.appendChild(card);
  });
}

function switchTab(target) {
  const activeTab = (target === "game" || target === "autopilot" || target === "history") ? target : "analysis";
  const scroll = document.querySelector(".workspace-scroll");
  const previous = scroll.querySelector(".tab-pane:not(.hidden)");
  if (previous) previous.dataset.scroll = scroll.scrollTop;
  currentState.last_tab = activeTab;
  document.querySelectorAll(".nav-tab").forEach((b) => {
    const isActive = b.dataset.tab === activeTab;
    b.classList.toggle("active", isActive);
    b.setAttribute("aria-selected", isActive ? "true" : "false");
  });
  $("tabAnalysis").classList.toggle("hidden", activeTab !== "analysis");
  $("tabGame").classList.toggle("hidden", activeTab !== "game");
  if ($("tabAutopilot")) $("tabAutopilot").classList.toggle("hidden", activeTab !== "autopilot");
  if ($("tabHistory")) $("tabHistory").classList.toggle("hidden", activeTab !== "history");
  const next = scroll.querySelector(".tab-pane:not(.hidden)");
  if (previous !== next) scroll.scrollTop = Number(next.dataset.scroll || 0);
}

function handleBackendEvent(rawJson) {
  let msg;
  try {
    msg = JSON.parse(rawJson);
  } catch {
    return;
  }
  if (msg.type === "init") {
    Object.assign(currentState, msg.config || {});
    if (msg.version && $("appVerBadge")) {
      $("appVerBadge").textContent = `v${msg.version}`;
    }
    if (msg.reserve) {
      renderReserveUI(msg.reserve);
    }
    updateModeUI();
    $("depthVal").textContent = currentState.stockfish_depth;
    $("ollamaModel").value = currentState.ollama_model;
    $("lc0Weights").value = currentState.lc0_weights;
    const wLower = (currentState.lc0_weights || "").toLowerCase();
    for (const mKey of ["maia-1100", "maia-1500", "maia-1900"]) {
      if (wLower.includes(mKey)) {
        $("maiaModelSelect").value = mKey;
        break;
      }
    }
    $("chkOverlay").checked = !!currentState.overlay_enabled;
    const opPct = Math.round((currentState.overlay_opacity ?? 0.90) * 100);
    $("opacitySlider").value = String(opPct);
    $("opacityVal").textContent = `${opPct}%`;
    $("chkThreats").checked = currentState.show_threats !== false;
    $("chkMaiaHybrid").checked = currentState.maia_hybrid !== false;
    $("chkExcludeCapture").checked = currentState.exclude_from_capture !== false;
    $("chkDiscreetTitle").checked = !!currentState.discreet_title;
    $("chkOnlyMyTurn").checked = !!currentState.only_my_turn;
    $("chkHumanize").checked = !!currentState.humanize_moves;
    $("chkTiming").checked = !!currentState.adaptive_timing;
    $("chkAutoMove").checked = !!currentState.auto_move;
    $("repWhite").value = currentState.opening_repertoire_white || "e4";
    $("repBlack").value = currentState.opening_repertoire_black || "auto";
    $("chkMinimizeTray").checked = !!currentState.minimize_to_tray;
    if ($("chesscomUserInput")) $("chesscomUserInput").value = currentState.chesscom_username || "";
    updateSecBadge();
    updateTargetBandLabel();

    document.querySelectorAll("#colorSeg .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.color === (currentState.play_as_color || "auto"));
    });
    document.querySelectorAll("#presetSeg .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.preset === (currentState.stealth_preset || "balanced"));
    });
    document.querySelectorAll("#winrateSeg .seg-btn").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.winrate) === Number(currentState.target_winrate || 100));
    });
    switchTab(currentState.last_tab);

    const lc0Hint = $("lc0StatusHint");
    if (lc0Hint) {
      const hasW = !!(currentState.lc0_weights && currentState.lc0_weights.trim());
      lc0Hint.textContent = msg.lc0_ready
        ? (hasW ? `Lc0 GPU prêt · poids actifs` : `Lc0 GPU installé · sélectionne ou installe un poids Maia`)
        : "Lc0 GPU absent — clique sur Installer / Activer (téléchargement auto ~26 Mo)";
    }

    renderGPU(msg.gpu);
    if (msg.sale_statuses && typeof msg.sale_statuses === "object") {
      currentState.sale_statuses = Object.assign({}, msg.sale_statuses);
    }
    if (msg.sale_details && typeof msg.sale_details === "object") {
      currentState.sale_details = Object.assign({}, msg.sale_details);
    }
    if (msg.account_badges && typeof msg.account_badges === "object") {
      currentState.account_badges = Object.assign({}, msg.account_badges);
    }
    if (msg.autopilot_states && typeof msg.autopilot_states === "object") {
      apStatesByProfile = Object.assign({}, msg.autopilot_states);
    }
    if (msg.pool_state && typeof msg.pool_state === "object") {
      currentState.pool_state = msg.pool_state;
    }
    if (msg.market_quotas && typeof msg.market_quotas === "object") {
      currentState.market_quotas = msg.market_quotas;
    }
    const apCurPid = currentState.autopilot_profile_id || "default";
    if (!(apStatesByProfile[apCurPid] && apStatesByProfile[apCurPid].running) && currentState.active_browser_profile) {
      currentState.autopilot_profile_id = currentState.active_browser_profile;
    }
    renderBrowserProfiles();
    renderSoldAccountsMonitor();
    updateAutopilotControlsUI();
    renderPoolSummary();
    if (msg.autopilot_logs_by_profile && typeof msg.autopilot_logs_by_profile === "object") {
      apLogsByProfile = Object.assign({}, msg.autopilot_logs_by_profile);
    }
    if (msg.autopilot) renderAutopilotState(msg.autopilot);
    if (msg.system_metrics) renderSystemMetrics(msg.system_metrics);
    if (Array.isArray(msg.autopilot_logs) && msg.autopilot_logs.length > 0 && !(apLogsByProfile[currentState.autopilot_profile_id || "default"] || []).length) {
      msg.autopilot_logs.forEach((l) => appendAutopilotLog(l.line, l.kind));
    }
    _renderApLogList(currentState.autopilot_profile_id || "default");
    renderStatus(msg.status || "Prêt", "connected");
  } else if (msg.type === "system_metrics") {
    renderSystemMetrics(msg.metrics || msg);
  } else if (msg.type === "pool_state") {
    currentState.pool_state = msg.pool || null;
    if (msg.pool && typeof msg.pool.gaming_mode_enabled === "boolean") {
      currentState.gaming_mode_enabled = msg.pool.gaming_mode_enabled;
      if ($("chkGamingMode")) $("chkGamingMode").checked = !!currentState.gaming_mode_enabled;
    }
    if (msg.market_quotas && typeof msg.market_quotas === "object") {
      currentState.market_quotas = msg.market_quotas;
    }
    renderPoolSummary();
    renderMarketQuotas();
    renderBrowserProfiles();
  } else if (msg.type === "gaming_mode_state") {
    currentState.gaming_mode_enabled = !!msg.enabled;
    if ($("chkGamingMode")) $("chkGamingMode").checked = !!currentState.gaming_mode_enabled;
    renderPoolSummary();
  } else if (msg.type === "market_quotas") {
    if (msg.market_quotas && typeof msg.market_quotas === "object") {
      currentState.market_quotas = msg.market_quotas;
      renderMarketQuotas();
    }
  } else if (msg.type === "autopilot_state") {
    const incomingPid = msg.profile_id || (msg.state && msg.state.profile_id) || "default";
    const prevSt = apStatesByProfile[incomingPid] || {};
    if (msg.states && typeof msg.states === "object") {
      apStatesByProfile = Object.assign(apStatesByProfile, msg.states);
    }
    const nextSt = msg.state || apStatesByProfile[incomingPid] || {};
    if (nextSt.running && captchaAlertsByProfile[incomingPid]) {
      delete captchaAlertsByProfile[incomingPid];
      renderCaptchaAlertBanner();
    }
    const sidebarChanged =
      !!prevSt.running !== !!nextSt.running ||
      (prevSt.phase || "") !== (nextSt.phase || "") ||
      !!prevSt.stop_after_game !== !!nextSt.stop_after_game ||
      (prevSt.username || "") !== (nextSt.username || "") ||
      (prevSt.wins || 0) !== (nextSt.wins || 0) ||
      (prevSt.losses || 0) !== (nextSt.losses || 0) ||
      (prevSt.current_rating || 0) !== (nextSt.current_rating || 0);
    if (sidebarChanged) {
      renderPoolSummary();
      renderBrowserProfiles();
    }
    renderAutopilotState(msg.state);
  } else if (msg.type === "sale_statuses") {
    const rawSt = (msg.statuses && typeof msg.statuses === "object") ? msg.statuses : {};
    currentState.sale_statuses = Object.assign({}, (rawSt.statuses && typeof rawSt.statuses === "object") ? rawSt.statuses : rawSt);
    if (msg.details && typeof msg.details === "object") {
      currentState.sale_details = Object.assign({}, msg.details);
    }
    if (msg.market_quotas && typeof msg.market_quotas === "object") {
      currentState.market_quotas = msg.market_quotas;
      renderMarketQuotas();
    }
    renderBrowserProfiles();
    renderSoldAccountsMonitor();
  } else if (msg.type === "reserve_state") {
    renderReserveUI(msg.reserve);
  } else if (msg.type === "reserve_entry") {
    const entry = msg.entry && typeof msg.entry === "object" ? msg.entry : null;
    const eid = Number((entry && entry.id) || 0);
    if (entry && eid > 0 && lastReserveSnapshot && Array.isArray(lastReserveSnapshot.entries)) {
      lastReserveSnapshot.entries = lastReserveSnapshot.entries.map((row) => (Number(row.id || 0) === eid ? Object.assign({}, row, entry) : row));
      pendingReserveSecretId = 0;
      renderReserveUI(lastReserveSnapshot);
    }
  } else if (msg.type === "refund_copied") {
    if (msg.text && navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(msg.text).catch(() => {});
    }
  } else if (msg.type === "captcha_alert") {
    playAlertChime();
    const pid = msg.profile_id || "";
    const lbl = msg.label || pid || "Compte";
    if (pid) {
      captchaAlertsByProfile[pid] = { label: lbl, status: msg.status || "" };
      renderCaptchaAlertBanner();
    }
    showToast(
      `⚠️ ${lbl} : vérif /login_check requise — clique ici pour ouvrir Chrome`,
      "warn",
      () => {
        if (pid) {
          delete captchaAlertsByProfile[pid];
          renderCaptchaAlertBanner();
          currentState.active_browser_profile = pid;
          currentState.autopilot_profile_id = pid;
          renderBrowserProfiles();
          if (bridge && bridge.launch_browser_profile) bridge.launch_browser_profile(pid);
        }
      },
      9000
    );
  } else if (msg.type === "autopilot_log") {
    appendAutopilotLog(msg.line, msg.kind, msg.profile_id || "");
  } else if (msg.type === "autopilot_logs_clear") {
    const clearPid = msg.profile_id || "default";
    apLogsByProfile[clearPid] = [];
    if (clearPid === (currentState.autopilot_profile_id || "default")) {
      _renderApLogList(clearPid);
    }
  } else if (msg.type === "remote_stream_info") {
    const info = msg.info || {};
    const btn = $("btnRemoteStream");
    const box = $("apStreamBox");
    const inp = $("apStreamUrl");
    if (btn) {
      btn.textContent = info.running ? "Arrêter stream" : "Stream téléphone";
      btn.classList.toggle("active-stop", !!info.running);
    }
    const streamUrl = info.public_url || info.local_url || "";
    if (box) box.classList.toggle("hidden", !(info.running && streamUrl));
    if (inp) inp.value = streamUrl;
  } else if (msg.type === "recent_games_update") {
    renderRecentGamesSummary(msg.payload);
  } else if (msg.type === "account_badges") {
    currentState.account_badges = Object.assign({}, msg.badges || {});
    renderBrowserProfiles();
    renderSoldAccountsMonitor();
    renderApAccountStrip();
  } else if (msg.type === "browser_profiles") {
    currentState.active_browser_profile = msg.active || "default";
    if (msg.autopilot_profile_id) {
      currentState.autopilot_profile_id = msg.autopilot_profile_id;
    }
    currentState.browser_profiles = Array.isArray(msg.profiles) ? msg.profiles : [];
    if (msg.sale_statuses && typeof msg.sale_statuses === "object") {
      currentState.sale_statuses = Object.assign({}, msg.sale_statuses);
    }
    if (msg.sale_details && typeof msg.sale_details === "object") {
      currentState.sale_details = Object.assign({}, msg.sale_details);
    }
    if (msg.chesscom_username !== undefined) {
      currentState.chesscom_username = msg.chesscom_username || "";
      if ($("chesscomUserInput")) $("chesscomUserInput").value = currentState.chesscom_username;
    }
    renderBrowserProfiles();
    updateAutopilotControlsUI();
    renderSoldAccountsMonitor();
  } else if (msg.type === "status") {
    renderStatus(msg.text, msg.kind || "");
  } else if (msg.type === "running") {
    currentState.running = !!msg.running;
    const btn = $("btnToggle");
    btn.textContent = currentState.running ? "Mettre en pause" : "Démarrer l'analyse";
    btn.classList.toggle("active-stop", currentState.running);
  } else if (msg.type === "panic") {
    currentState.panic_hidden = !!msg.active;
    updateSecBadge();
  } else if (msg.type === "analysis") {
    renderAnalysis(msg.payload);
  } else if (msg.type === "game_state") {
    renderGameState(msg.payload);
  } else if (msg.type === "chesscom_profile") {
    renderChesscomProfile(msg.payload);
  } else if (msg.type === "weights_picked") {
    $("lc0Weights").value = msg.path || "";
    pushConfig();
  } else if (msg.type === "maia_installed") {
    $("lc0Weights").value = msg.path || "";
    const btn = $("btnInstallMaia");
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Installer / Activer";
    }
    const lc0Hint = $("lc0StatusHint");
    if (lc0Hint) lc0Hint.textContent = `Lc0 GPU + ${msg.model || "Maia"} actifs`;
    showToast(`${msg.model || "Maia"} + Lc0 GPU activés !`, "ok");
    pushConfig();
  } else if (msg.type === "delivery_preview") {
    renderDeliveryModal(msg.payload);
  } else if (msg.type === "toast") {
    showToast(msg.text || "", msg.kind || "info");
  }
}

function updateSessionSummary() {
  const summary = $("apOptionsSummary");
  const auto = $("chkApAutoPublish").checked;
  const rate = document.querySelector("#apWinrateSeg .active")?.textContent;
  summary.textContent = [rate, auto ? "Vente auto activée" : "Vente auto désactivée"].filter(Boolean).join(" · ");
  summary.classList.toggle("auto-on", auto);
}

function bindWorkspace() {
  const narrow = matchMedia("(max-width: 1040px)");
  const shell = document.querySelector(".app-shell");
  const workspace = document.querySelector(".workspace-main");
  const search = $("accSearchInput");
  let collapsed = false;
  function showAccounts(open) {
    if (!narrow.matches) collapsed = !open;
    shell.classList.toggle("accounts-hidden", !open);
    $("toggleAccounts").setAttribute("aria-expanded", String(open));
    $("sidebarShade").hidden = !open || !narrow.matches;
    workspace.inert = open && narrow.matches;
  }
  function closeDrawer() {
    showAccounts(false);
    $("toggleAccounts").focus();
  }
  const adapt = () => showAccounts(!narrow.matches && !collapsed);
  narrow.addEventListener("change", adapt);
  adapt();
  $("toggleAccounts").addEventListener("click", () => {
    const open = shell.classList.contains("accounts-hidden");
    showAccounts(open);
    if (open) search.focus();
  });
  $("closeAccounts").addEventListener("click", closeDrawer);
  $("sidebarShade").addEventListener("click", closeDrawer);
  $("accountChips").addEventListener("keydown", (e) => {
    if (workspace.inert && e.key === "Enter" && e.target.matches(".acc-row-card")) closeDrawer();
  });
  document.addEventListener("keydown", (e) => {
    if ($("deliveryModal") && !$("deliveryModal").classList.contains("hidden")) {
      if (e.key === "Escape") $("deliveryModal").classList.add("hidden");
      return;
    }
    if (!$("reserveModal").classList.contains("hidden")) {
      if (e.key === "Escape") $("btnCloseReserveModal").click();
      return;
    }
    if (!$("changelogModal").classList.contains("hidden")) return;
    if (e.ctrlKey && e.key.toLowerCase() === "k") {
      e.preventDefault();
      showAccounts(true);
      search.focus();
      search.select();
    } else if (e.key === "Escape" && workspace.inert && !(e.target === search && search.value)) {
      closeDrawer();
    }
  });
  const views = document.querySelectorAll(".monitor-views button");
  views.forEach((button) => button.addEventListener("click", () => {
    views.forEach((item) => {
      item.setAttribute("aria-pressed", String(item === button));
      $(item.getAttribute("aria-controls")).hidden = item !== button;
    });
    if (!$("apProgressPanel").hidden) $("apLogList").scrollTop = $("apLogList").scrollHeight;
  }));
  $("chkApAutoPublish").addEventListener("change", updateSessionSummary);
  $("apWinrateSeg").addEventListener("click", updateSessionSummary);
  updateSessionSummary();
}

document.addEventListener("DOMContentLoaded", () => {
  bindWorkspace();
  renderMarketQuotas();
  // Primary navigation tabs
  document.querySelectorAll(".nav-tab").forEach((tabBtn) => {
    tabBtn.addEventListener("click", () => {
      switchTab(tabBtn.dataset.tab);
      pushConfig();
    });
  });

  // Mode tiles
  document.querySelectorAll(".mode-tile").forEach((btn) => {
    btn.addEventListener("click", () => {
      currentState.mode = btn.dataset.mode;
      updateModeUI();
      pushConfig();
    });
  });

  // ELO slider & chips
  $("eloSlider").addEventListener("input", (e) => {
    currentState.custom_elo = Number(e.target.value);
    updateModeUI();
    pushConfig();
  });
  document.querySelectorAll("#eloChips .chip").forEach((c) => {
    c.addEventListener("click", () => {
      currentState.custom_elo = Number(c.dataset.elo);
      updateModeUI();
      pushConfig();
    });
  });

  // Color segmented control
  document.querySelectorAll("#colorSeg .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      document.querySelectorAll("#colorSeg .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      currentState.play_as_color = b.dataset.color;
      pushConfig();
    });
  });

  // Depth stepper
  $("depthMinus").addEventListener("click", () => {
    currentState.stockfish_depth = Math.max(6, currentState.stockfish_depth - 1);
    $("depthVal").textContent = currentState.stockfish_depth;
    pushConfig();
  });
  $("depthPlus").addEventListener("click", () => {
    currentState.stockfish_depth = Math.min(26, currentState.stockfish_depth + 1);
    $("depthVal").textContent = currentState.stockfish_depth;
    pushConfig();
  });

  // Stealth presets
  document.querySelectorAll("#presetSeg .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      document.querySelectorAll("#presetSeg .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      currentState.stealth_preset = b.dataset.preset;
      pushConfig();
    });
  });

  // Target winrate presets
  document.querySelectorAll("#winrateSeg .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      document.querySelectorAll("#winrateSeg .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      currentState.target_winrate = Number(b.dataset.winrate || 100);
      pushConfig();
    });
  });

  // Overlay opacity slider
  $("opacitySlider").addEventListener("input", (e) => {
    const pct = Number(e.target.value);
    $("opacityVal").textContent = `${pct}%`;
    currentState.overlay_opacity = pct / 100.0;
    pushConfig();
  });

  // History filter buttons
  document.querySelectorAll("#histFilterSeg .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      document.querySelectorAll("#histFilterSeg .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      historyFilter = b.dataset.filter || "all";
      lastHistorySig = "";
      if (lastGamePayload) renderGameState(lastGamePayload);
    });
  });

  // Inputs & switches
  ["ollamaModel", "lc0Weights", "repWhite", "repBlack"].forEach((id) => {
    $(id).addEventListener("change", pushConfig);
  });
  ["chkOverlay", "chkThreats", "chkMaiaHybrid", "chkExcludeCapture", "chkDiscreetTitle", "chkOnlyMyTurn", "chkHumanize", "chkTiming", "chkAutoMove", "chkMinimizeTray"].forEach((id) => {
    $(id).addEventListener("change", () => {
      if (id === "chkExcludeCapture") {
        currentState.exclude_from_capture = $("chkExcludeCapture").checked;
        updateSecBadge();
      }
      pushConfig();
    });
  });

  // Interactive eval curve hover tooltip
  const chartEl = $("evalChart");
  if (chartEl) {
    chartEl.addEventListener("mousemove", (e) => {
      if (chartHoverSeries.length === 0) return;
      const rect = chartEl.getBoundingClientRect();
      if (rect.width <= 0) return;
      const relX = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width)) * 640;
      let nearest = chartHoverSeries[0];
      let bestDist = Infinity;
      for (const p of chartHoverSeries) {
        const d = Math.abs(p.x - relX);
        if (d < bestDist) {
          bestDist = d;
          nearest = p;
        }
      }
      const ch = $("evalCrosshair");
      if (ch) {
        ch.setAttribute("x1", nearest.x.toFixed(1));
        ch.setAttribute("x2", nearest.x.toFixed(1));
        ch.style.display = "block";
      }
      const dot = $("evalHoverDot");
      dot.setAttribute("cx", nearest.x.toFixed(1));
      dot.setAttribute("cy", nearest.y.toFixed(1));
      dot.style.display = "block";
      $("chartHoverInfo").textContent = nearest.label;
    });
    chartEl.addEventListener("mouseleave", () => {
      if ($("evalCrosshair")) $("evalCrosshair").style.display = "none";
      $("evalHoverDot").style.display = "none";
      $("chartHoverInfo").textContent = "Courbe de ton avantage (survole un coup)";
    });
  }

  // Action buttons
  $("btnLaunch").addEventListener("click", () => bridge && bridge.launch_browser());
  if ($("btnNewAccount")) {
    $("btnNewAccount").addEventListener("click", () => bridge && bridge.create_browser_profile && bridge.create_browser_profile());
  }
  if ($("accSearchInput")) {
    $("accSearchInput").addEventListener("input", (e) => {
      accountSearchQuery = (e.target.value || "").trim().toLowerCase();
      $("accountChips").scrollTop = 0;
      accountPage = 1;
      renderBrowserProfiles();
    });
  }
  document.querySelectorAll("#accFilterBar .filter-pill").forEach((b) => {
    b.addEventListener("click", () => {
      document.querySelectorAll("#accFilterBar .filter-pill").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      accountFilterKind = b.dataset.filter || "all";
      accountPage = 1;
      const list = $("accountChips");
      if (list) list.scrollTop = 0;
      renderBrowserProfiles();
    });
  });
  if ($("btnBulkClear")) {
    $("btnBulkClear").addEventListener("click", () => {
      selectedPublishPids.clear();
      renderBulkSelectionBar();
      renderBrowserProfiles();
      renderMarketQuotas();
    });
  }
  if ($("btnBulkPublish")) {
    $("btnBulkPublish").addEventListener("click", () => {
      const pids = Array.from(selectedPublishPids);
      if (!pids.length) {
        showToast("Sélectionne d'abord au moins un compte à publier.", "warn");
        return;
      }
      btnBulkPublish.disabled = true;
      setTimeout(() => { btnBulkPublish.disabled = false; }, 3500);
      if (bridge && bridge.publish_accounts_batch) {
        bridge.publish_accounts_batch(JSON.stringify(pids));
      }
    });
  }

  // Reserve & Auto-Account Modal
  $("toggleReservePasswords").addEventListener("click", () => {
    showReservePasswords($("resCredChessPw").type === "password");
  });
  const openReserve = () => {
    showReservePasswords(false);
    if ($("reserveModal")) $("reserveModal").classList.remove("hidden");
    if (bridge && bridge.request_reserve_state) bridge.request_reserve_state();
  };
  if ($("btnOpenReserveModal")) $("btnOpenReserveModal").addEventListener("click", openReserve);
  if ($("btnApQuickCreate")) $("btnApQuickCreate").addEventListener("click", openReserve);
  if ($("btnApQuickCreateBottom")) $("btnApQuickCreateBottom").addEventListener("click", openReserve);
  if ($("btnApQuickSaleBottom")) {
    $("btnApQuickSaleBottom").addEventListener("click", () => bridge && bridge.open_sale_page && bridge.open_sale_page());
  }
  if ($("btnCloseReserveModal")) {
    $("btnCloseReserveModal").addEventListener("click", () => $("reserveModal").classList.add("hidden"));
  }
  if ($("reserveModal")) {
    $("reserveModal").addEventListener("click", (e) => {
      if (e.target === $("reserveModal")) $("reserveModal").classList.add("hidden");
    });
  }
  const bindReserveTextFileInput = (btnId, pickerId, targetTextareaId, label) => {
    const btn = $(btnId);
    const picker = $(pickerId);
    const ta = $(targetTextareaId);
    const loadFileObj = async (file) => {
      if (!file || !ta) return;
      try {
        const txt = await file.text();
        const prev = (ta.value || "").trim();
        ta.value = prev ? `${prev}\n${txt.trim()}` : txt.trim();
        const lineCount = txt.split(/\r?\n/).filter((x) => x.trim()).length;
        showToast(`${label} chargé (${lineCount} ligne(s)) — clique sur Importer & trier auto.`, "ok");
      } catch (err) {
        showToast(`Impossible de lire ${label} : ${err}`, "error");
      }
    };
    if (btn && picker) {
      btn.addEventListener("click", () => picker.click());
      picker.addEventListener("change", async (e) => {
        const f = e.target?.files?.[0];
        if (f) await loadFileObj(f);
        picker.value = "";
      });
    }
    if (ta) {
      ta.addEventListener("dragover", (e) => { e.preventDefault(); ta.classList.add("drop-hover"); });
      ta.addEventListener("dragleave", () => ta.classList.remove("drop-hover"));
      ta.addEventListener("drop", async (e) => {
        e.preventDefault();
        ta.classList.remove("drop-hover");
        const f = e.dataTransfer?.files?.[0];
        if (f) await loadFileObj(f);
      });
    }
  };
  bindReserveTextFileInput("btnResPickFile", "resFilePicker", "resBulkInput", "Fichier e-mails");
  bindReserveTextFileInput("btnResPickBlocklist", "resBlocklistPicker", "resBlocklistInput", "Fichier blocklist");

  if ($("btnResImport")) {
    $("btnResImport").addEventListener("click", () => {
      const raw = ($("resBulkInput")?.value || "").trim();
      const blk = ($("resBlocklistInput")?.value || "").trim();
      if (!raw && !blk) {
        showToast("Colle ou charge d'abord un fichier .txt d'e-mails ou une blocklist.", "warn");
        return;
      }
      if (bridge && bridge.import_reserve_emails) {
        bridge.import_reserve_emails(JSON.stringify({ raw_text: raw, blocklist_text: blk, auto_verify: true }));
        if ($("resBulkInput")) $("resBulkInput").value = "";
        if ($("resBlocklistInput")) $("resBlocklistInput").value = "";
      }
    });
  }
  const _syncCreatorMixUi = () => {
    const c15 = Math.max(0, Math.min(100, Number($("resCount1500")?.value || 0) || 0));
    const c8 = Math.max(0, Math.min(100, Number($("resCount800")?.value || 0) || 0));
    const tot = c15 + c8;
    const dest = String($("selResDestination")?.value || "eldorado").toLowerCase();
    const isG2g = dest === "g2g";
    if ($("selResSkillLevel")) {
      $("selResSkillLevel").value = (c8 > 0 && c15 === 0) ? "intermediate" : "tournament";
    }
    if ($("resBatchTotalBadge")) {
      $("resBatchTotalBadge").textContent = tot <= 0
        ? "Total : 0"
        : `Total : ${tot} (${c15}× 1500 + ${c8}× 800)${isG2g ? " · G2G" : ""}`;
    }
    if ($("btnResCreateAuto")) {
      $("btnResCreateAuto").textContent = tot > 1
        ? `Créer ${tot} comptes${isG2g ? " G2G" : ""} (${c8}× 800 + ${c15}× 1500)`
        : (isG2g ? "Créer le prochain compte (G2G)" : "Créer le prochain compte automatiquement");
    }
  };
  const _syncFreshBundleRow = () => {
    const fresh = !!($("chkResFreshOnly") && $("chkResFreshOnly").checked);
    const dest = String($("selResDestination")?.value || "eldorado").toLowerCase();
    const isG2g = dest === "g2g";
    if ($("chkResAutoAp")) {
      if (fresh) $("chkResAutoAp").checked = false;
      $("chkResAutoAp").disabled = fresh;
    }
    if ($("rowResFreshBundle")) {
      $("rowResFreshBundle").classList.toggle("hidden", isG2g);
      $("rowResFreshBundle").style.opacity = fresh ? "1" : "0.55";
    }
    if ($("chkResFreshBundle")) {
      $("chkResFreshBundle").disabled = !fresh || isG2g;
    }
    if ($("selResG2gChunk")) {
      $("selResG2gChunk").classList.toggle("hidden", !isG2g);
    }
    if ($("rowResG2gHint")) {
      $("rowResG2gHint").classList.toggle("hidden", !isG2g);
    }
    if ($("lblResFreshOnly")) {
      $("lblResFreshOnly").textContent = isG2g
        ? "Garder en compte Fresh direct (800 / 1500) sans monter — export CSV G2G par palier"
        : "Vendre en compte Fresh direct (800 = $0.05 · 1500 = $0.10) sans monter";
    }
  };
  const _applyCreatorMixPreset = (c8, c15, freshAuto = true) => {
    if ($("resCount800")) $("resCount800").value = String(Math.max(0, Math.min(100, c8)));
    if ($("resCount1500")) $("resCount1500").value = String(Math.max(0, Math.min(100, c15)));
    if (freshAuto && $("chkResFreshOnly")) $("chkResFreshOnly").checked = true;
    if (freshAuto && $("chkResFreshBundle")) $("chkResFreshBundle").checked = true;
    _syncFreshBundleRow();
    _syncCreatorMixUi();
  };
  if ($("resCount1500")) $("resCount1500").addEventListener("input", _syncCreatorMixUi);
  if ($("resCount800")) $("resCount800").addEventListener("input", _syncCreatorMixUi);
  if ($("selResDestination")) $("selResDestination").addEventListener("change", () => { _syncFreshBundleRow(); _syncCreatorMixUi(); });
  if ($("btnMix50x50")) $("btnMix50x50").addEventListener("click", () => _applyCreatorMixPreset(50, 50, true));
  if ($("btnMix10x10")) $("btnMix10x10").addEventListener("click", () => _applyCreatorMixPreset(10, 10, true));
  if ($("btnMix5x5")) $("btnMix5x5").addEventListener("click", () => _applyCreatorMixPreset(5, 5, true));
  if ($("btnMixHalfAvail")) {
    $("btnMixHalfAvail").addEventListener("click", () => {
      const avail = Math.min(100, Math.max(0, Number(lastReserveSnapshot?.stats?.available || 0)));
      if (avail <= 0) {
        showToast("Aucun e-mail disponible dans la réserve.", "warn");
        return;
      }
      const c15 = Math.ceil(avail / 2);
      const c8 = Math.floor(avail / 2);
      _applyCreatorMixPreset(c8, c15, true);
    });
  }
  _syncFreshBundleRow();
  _syncCreatorMixUi();

  if ($("btnResCreateAuto")) {
    $("btnResCreateAuto").addEventListener("click", () => {
      if (!bridge || !bridge.create_account_from_reserve) return;
      const c15 = Math.max(0, Math.min(100, Number($("resCount1500")?.value || 0) || 0));
      const c8 = Math.max(0, Math.min(100, Number($("resCount800")?.value || 0) || 0));
      if (c15 + c8 <= 0) {
        showToast("Indique au moins 1 compte (800 ou 1500 ELO) à créer.", "warn");
        return;
      }
      const freshOnly = !!($("chkResFreshOnly") && $("chkResFreshOnly").checked);
      const dest = String($("selResDestination")?.value || "eldorado").toLowerCase();
      const freshBundle = dest === "g2g" ? false : !($("chkResFreshBundle") && !$("chkResFreshBundle").checked);
      const g2gChunk = Math.max(0, Number($("selResG2gChunk")?.value || 0) || 0);
      const opts = {
        auto_start_autopilot: freshOnly ? false : !!($("chkResAutoAp") && $("chkResAutoAp").checked),
        prefix: ($("resPrefixInp")?.value || "").trim(),
        count_800: c8,
        count_1500: c15,
        skill_level: (c8 > 0 && c15 === 0) ? "intermediate" : "tournament",
        fresh_sell_only: freshOnly,
        fresh_bundle: freshBundle,
        destination: dest,
        g2g_chunk_size: g2gChunk,
      };
      bridge.create_account_from_reserve(JSON.stringify(opts));
    });
  }
  if ($("btnResCreateAll")) {
    $("btnResCreateAll").addEventListener("click", () => {
      if (!bridge || !bridge.create_account_from_reserve) return;
      const avail = Number(lastReserveSnapshot?.stats?.available || 0);
      if (avail <= 0) {
        showToast("Aucun e-mail disponible dans la réserve.", "warn");
        return;
      }
      const total = Math.max(1, Math.min(100, avail));
      const cur15 = Math.max(0, Number($("resCount1500")?.value || 0) || 0);
      const cur8 = Math.max(0, Number($("resCount800")?.value || 0) || 0);
      let c8 = 0;
      let c15 = total;
      if (cur8 > 0 && cur15 > 0) {
        c8 = Math.round((total * cur8) / (cur8 + cur15));
        c15 = total - c8;
      } else if (cur8 > 0 && cur15 === 0) {
        c8 = total;
        c15 = 0;
      }
      const freshOnly = !!($("chkResFreshOnly") && $("chkResFreshOnly").checked);
      const dest = String($("selResDestination")?.value || "eldorado").toLowerCase();
      const freshBundle = dest === "g2g" ? false : !($("chkResFreshBundle") && !$("chkResFreshBundle").checked);
      const g2gChunk = Math.max(0, Number($("selResG2gChunk")?.value || 0) || 0);
      const opts = {
        auto_start_autopilot: freshOnly ? false : !!($("chkResAutoAp") && $("chkResAutoAp").checked),
        prefix: ($("resPrefixInp")?.value || "").trim(),
        count_800: c8,
        count_1500: c15,
        skill_level: (c8 > 0 && c15 === 0) ? "intermediate" : "tournament",
        fresh_sell_only: freshOnly,
        fresh_bundle: freshBundle,
        destination: dest,
        g2g_chunk_size: g2gChunk,
      };
      bridge.create_account_from_reserve(JSON.stringify(opts));
    });
  }
  if ($("chkResFreshOnly")) {
    $("chkResFreshOnly").addEventListener("change", _syncFreshBundleRow);
  }
  if ($("selResSkillLevel")) {
    $("selResSkillLevel").addEventListener("change", () => {
      currentState.default_fresh_skill_level = $("selResSkillLevel").value || "tournament";
      pushConfig();
    });
  }
  if ($("btnCopyResEmail")) $("btnCopyResEmail").addEventListener("click", () => copyReserveText($("resCredEmail")?.value, "E-mail"));
  if ($("btnCopyResChessPw")) $("btnCopyResChessPw").addEventListener("click", () => copyReserveText($("resCredChessPw")?.value, "Mot de passe Chess.com"));
  if ($("btnCopyResMailPw")) $("btnCopyResMailPw").addEventListener("click", () => copyReserveText($("resCredMailPw")?.value, "Mot de passe e-mail"));
  if ($("btnCopyResUser")) $("btnCopyResUser").addEventListener("click", () => copyReserveText($("resCredUsername")?.value, "Pseudo Chess.com"));
  if ($("btnCopyResCode")) $("btnCopyResCode").addEventListener("click", () => copyReserveText($("resCredCodeVal")?.textContent, "Code e-mail"));
  if ($("btnResCopyAll")) {
    $("btnResCopyAll").addEventListener("click", () => {
      const em = $("resCredEmail")?.value || "";
      const cpw = $("resCredChessPw")?.value || "";
      const mpw = $("resCredMailPw")?.value || "";
      const usr = $("resCredUsername")?.value || "";
      const creds = getDisplayedReserveCreds();
      const url = (creds && creds.mail_provider_url) || "";
      const block = [
        `Username: ${usr}`,
        `Email: ${em}`,
        `Chess.com Password: ${cpw}`,
        `Email Password: ${mpw}`,
        url ? `Email Provider: ${url}` : "",
      ].filter(Boolean).join("\n");
      copyReserveText(block, "Identifiants complets");
    });
  }
  if ($("btnResOpenMail")) {
    $("btnResOpenMail").addEventListener("click", () => {
      const creds = getDisplayedReserveCreds();
      const eid = Number((creds && creds.id) || lastReserveSnapshot?.creator?.entry_id || 0);
      if (eid && bridge && bridge.open_reserve_webmail) {
        bridge.open_reserve_webmail(eid);
      } else if (creds && creds.mail_provider_url && bridge && bridge.open_external_url) {
        bridge.open_external_url(creds.mail_provider_url);
      }
    });
  }
  if ($("btnResFetchCode")) {
    $("btnResFetchCode").addEventListener("click", () => {
      const creds = getDisplayedReserveCreds();
      const eid = Number((creds && creds.id) || lastReserveSnapshot?.creator?.entry_id || 0);
      if (eid && bridge && bridge.fetch_reserve_verification_code) {
        bridge.fetch_reserve_verification_code(eid);
      }
    });
  }
  if ($("btnResConfirmManual")) {
    $("btnResConfirmManual").addEventListener("click", () => {
      const creds = getDisplayedReserveCreds();
      const creator = lastReserveSnapshot?.creator || {};
      const eid = Number((creds && creds.id) || creator.entry_id || 0);
      if (!eid) return;
      const inlineUser = ($("resCredUsername")?.value || "").trim();
      const uname = inlineUser || prompt("Pseudo Chess.com créé :", creator.username || "");
      if (uname && bridge && bridge.confirm_reserve_created) {
        bridge.confirm_reserve_created(eid, uname.trim());
      } else if (!uname) {
        showToast("Renseigne d'abord le pseudo Chess.com.", "warn");
      }
    });
  }
  if ($("btnResFailManual")) {
    $("btnResFailManual").addEventListener("click", () => {
      const creds = getDisplayedReserveCreds();
      const creator = lastReserveSnapshot?.creator || {};
      const eid = Number((creds && creds.id) || creator.entry_id || 0);
      if (!eid) return;
      const reason = prompt("Raison de l'échec :", "captcha_required");
      if (reason && bridge && bridge.mark_reserve_failed) {
        bridge.mark_reserve_failed(eid, reason.trim());
      }
    });
  }
  if ($("btnResVerifyTokens")) {
    $("btnResVerifyTokens").addEventListener("click", () => {
      if (bridge && bridge.verify_reserve_tokens) bridge.verify_reserve_tokens();
    });
  }
  if ($("btnResRecheckFailed")) {
    $("btnResRecheckFailed").addEventListener("click", () => {
      if (bridge && bridge.recheck_blocked_tokens) bridge.recheck_blocked_tokens();
    });
  }
  if ($("resListFilterBar")) {
    $("resListFilterBar").querySelectorAll("[data-res-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        reserveModalFilter = btn.getAttribute("data-res-filter") || "all";
        renderReserveUI(lastReserveSnapshot);
      });
    });
  }
  if ($("resSearchInput")) {
    $("resSearchInput").addEventListener("input", (e) => {
      reserveModalSearch = (e.target.value || "").trim();
      renderReserveUI(lastReserveSnapshot);
    });
  }
  if ($("btnResSearchClear")) {
    $("btnResSearchClear").addEventListener("click", () => {
      reserveModalSearch = "";
      if ($("resSearchInput")) {
        $("resSearchInput").value = "";
        $("resSearchInput").focus();
      }
      renderReserveUI(lastReserveSnapshot);
    });
  }
  if ($("resStatFailed")) {
    $("resStatFailed").style.cursor = "pointer";
    $("resStatFailed").title = "Cliquer pour afficher les e-mails mis de côté";
    $("resStatFailed").addEventListener("click", () => {
      reserveModalFilter = "failed";
      renderReserveUI(lastReserveSnapshot);
    });
  }
  if ($("btnResStopTop")) {
    $("btnResStopTop").addEventListener("click", () => {
      if (bridge && bridge.cancel_reserve_creation) bridge.cancel_reserve_creation();
    });
  }
  if ($("btnResCancel")) {
    $("btnResCancel").addEventListener("click", () => {
      if (bridge && bridge.cancel_reserve_creation) bridge.cancel_reserve_creation();
    });
  }
  $("btnAttach").addEventListener("click", () => bridge && bridge.attach_cdp());
  if ($("btnActiveAccLogs")) {
    $("btnActiveAccLogs").addEventListener("click", () => openDeliveryModalFor(currentState.active_browser_profile));
  }
  if ($("btnCloseDeliveryModal")) {
    $("btnCloseDeliveryModal").addEventListener("click", () => $("deliveryModal").classList.add("hidden"));
  }
  if ($("deliveryModal")) {
    $("deliveryModal").addEventListener("click", (e) => {
      if (e.target === $("deliveryModal")) $("deliveryModal").classList.add("hidden");
    });
  }
  if ($("btnCopyDeliveryOnly")) {
    $("btnCopyDeliveryOnly").addEventListener("click", () => {
      const txt = ($("delivBlockText") && $("delivBlockText").value) || "";
      if (!txt) return;
      navigator.clipboard?.writeText(txt).catch(() => {});
      showToast("Logs copiés dans le presse-papiers (statut conservé).", "ok");
    });
  }
  if ($("btnMarkSoldAndCopy")) {
    $("btnMarkSoldAndCopy").addEventListener("click", () => {
      if (!activeDeliveryPid) return;
      const txt = ($("delivBlockText") && $("delivBlockText").value) || "";
      if (txt) navigator.clipboard?.writeText(txt).catch(() => {});
      const note = ($("delivNoteInput") && $("delivNoteInput").value.trim()) || "";
      if (bridge && bridge.mark_account_sold_and_copy) {
        bridge.mark_account_sold_and_copy(activeDeliveryPid, note);
      }
    });
  }
  if ($("btnOpenSale")) {
    $("btnOpenSale").addEventListener("click", () => bridge && bridge.open_sale_page && bridge.open_sale_page());
  }
  $("btnToggle").addEventListener("click", () => bridge && bridge.toggle_scan());
  $("btnBrowseWeights").addEventListener("click", () => bridge && bridge.browse_weights());
  $("btnInstallMaia").addEventListener("click", () => {
    if (!bridge) return;
    const model = $("maiaModelSelect").value || "maia-1500";
    const btn = $("btnInstallMaia");
    btn.disabled = true;
    btn.textContent = "Installation...";
    showToast(`Téléchargement de ${model} en cours...`, "info");
    bridge.install_maia(model);
  });
  $("btnCopyFen").addEventListener("click", () => bridge && bridge.copy_fen());
  $("btnExportPgn").addEventListener("click", () => bridge && bridge.export_pgn());
  $("btnResetGame").addEventListener("click", () => {
    lastHistorySig = "";
    if (bridge) bridge.reset_game_stats();
  });

  if ($("chesscomUserInput")) {
    $("chesscomUserInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && $("btnFetchChesscom")) {
        e.preventDefault();
        $("btnFetchChesscom").click();
      }
    });
  }
  if ($("btnFetchChesscom")) {
    $("btnFetchChesscom").addEventListener("click", () => {
      const uname = ($("chesscomUserInput").value || "").trim();
      currentState.chesscom_username = uname;
      pushConfig();
      if (!uname) {
        showToast("Entre d'abord ton pseudo Chess.com", "warn");
        return;
      }
      if (bridge) bridge.fetch_chesscom_stats(uname);
    });
  }
  if ($("btnCalibrateChesscom")) {
    $("btnCalibrateChesscom").addEventListener("click", () => {
      if (!lastChesscomElo) return;
      const clamped = Math.max(800, Math.min(3150, Math.round(lastChesscomElo / 25) * 25));
      currentState.mode = "elo_custom";
      currentState.custom_elo = clamped;
      updateModeUI();
      pushConfig();
      showToast(`Calibré sur ${clamped} ELO (ton niveau Chess.com)`, "ok");
    });
  }

  // Two-step safe restart button (prevents accidental clicks)
  const APP_CHANGELOG = [
    {
      version: "2.5.33",
      date: "02/01/2027",
      title: "Création : domaine flytellablitz exclu de la réserve",
      items: [
        "**Réserve :** les e-mails `@flytellablitz.com` encore disponibles sont mis de côté et ne servent plus à créer un compte.",
        "**Import :** un nouvel ajout sur ce domaine est ignoré. Les autres domaines Firstmail restent utilisables.",
      ],
    },
    {
      version: "2.5.32",
      date: "02/01/2027",
      title: "Création : moins de lag à la fin du compte",
      items: [
        "**Création :** le logiciel ne déchiffre plus tout l’historique de la réserve à chaque étape. Seul le compte en cours (ou celui que tu ouvres) est déchiffré.",
      ],
    },
    {
      version: "2.5.31",
      date: "02/01/2027",
      title: "Proxies enregistrés, utilisables à la demande",
      items: [
        "**Proxies :** l’interrupteur « Utiliser les proxies » garde la liste enregistrée. Décoché, la création passe tout de suite par ton IP, sans tester les proxies.",
      ],
    },
    {
      version: "2.5.30",
      date: "02/01/2027",
      title: "Création : Chrome accepte à nouveau les proxies",
      items: [
        "**Proxies :** le slash final `http://ip:port/` est retiré avant d'ouvrir Chrome, sinon la page affiche ERR_NO_SUPPORTED_PROXIES.",
      ],
    },
    {
      version: "2.5.29",
      date: "02/01/2027",
      title: "Création : proxies plus patients, interface plus fluide",
      items: [
        "**Proxies :** Chrome attend le chargement Chess.com au lieu de fermer la page blanche trop tôt.",
        "**Interface :** pendant la création, le logiciel reste utilisable (moins de rechargements de la réserve).",
      ],
    },
    {
      version: "2.5.28",
      date: "02/01/2027",
      title: "Création : la case Cloudflare est bien détectée",
      items: [
        "**Case Cloudflare :** le bot voit le carré au milieu de l'étape pseudo, même s'il est masqué dans la page, puis clique dedans.",
      ],
    },
    {
      version: "2.5.27",
      date: "02/01/2027",
      title: "Création : clic auto sur la case Cloudflare",
      items: [
        "**Case Cloudflare :** dès que le petit carré apparaît à l'inscription, le bot clique dedans pour continuer.",
      ],
    },
    {
      version: "2.5.26",
      date: "02/01/2027",
      title: "Création : repli proxy puis IP, reprise après erreur 508",
      items: [
        "**Repli création :** 1er proxy, puis 2e proxy, puis ton IP si les deux proxies échouent.",
        "**Erreur 508 / boucle :** le bot reclique le bouton vert Sign Up / S'inscrire et relance l'inscription au lieu de rester bloqué.",
      ],
    },
    {
      version: "2.5.25",
      date: "02/01/2027",
      title: "Proxies uniquement à la création du compte",
      items: [
        "**Création seulement :** le pool de proxies sert à ouvrir et vérifier le compte Chess.com.",
        "**Parties en connexion directe :** l'autopilot relance Chrome sans proxy, donc les parties restent sur ton IP.",
      ],
    },
    {
      version: "2.5.24",
      date: "01/01/2027",
      title: "Quotas : stock et paliers 2000+ séparés et alignés",
      items: [
        "**Deux rangées distinctes :** le stock Fresh 800 / 1500 / 1200+ / 1300+ est au-dessus, les quotas 2000–2400 restent alignés en dessous.",
        "**Compteurs lisibles :** chaque tuile stock affiche le nombre restant, sans liste de comptes qui étirait toute la carte.",
      ],
    },
    {
      version: "2.5.23",
      date: "01/01/2027",
      title: "Quotas : stock Fresh 800/1500 & 1200+/1300+ visibles",
      items: [
        "**Paliers ajoutés dans Quotas de vente :** Fresh 800, Fresh 1500, 1200+ et 1300+ affichent le nombre en vente et le stock restant, sans ouvrir Eldorado pour trier.",
        "**Quotas 2000–2400 inchangés :** la répartition auto et la réserve refund restent limitées aux paliers de montée.",
      ],
    },
    {
      version: "2.5.22",
      date: "01/01/2027",
      title: "Sniper Eldorado : session stable, cookie local & trouvailles scorées",
      items: [
        "**Erreur `Unauthorized` corrigée :** jeton et port locaux persistés, cookie de session, injection du jeton dans les pages, et message français au lieu du JSON brut si l’accès manque.",
        "**Navigation Ventes → Sniper :** le lien `/arbitrage` reste autorisé après ouverture depuis Chess Assistant, même si le jeton disparaît de l’URL.",
        "**Trouvailles plus rentables :** recherches `50000` + `50k`, revente recalée sur le palier de ressources, exclusion de ta boutique, score d’opportunité (marge, liquidité, instant, décote source) et flips Chess uniquement s’ils restent positifs après frais Eldorado.",
      ],
    },
    {
      version: "2.5.21",
      date: "30/12/2026",
      title: "Blitz 3 | 2 vérifié & renforcé (même vitesse que 3 min, +2 s anti-flag)",
      items: [
        "**Cadence `3 | 2` par défaut & renforcée :** ajout de toutes les variantes EN/FR (`3 | 2 s`, `3 | 2 sec`, `3+2`, `3 min + 2 s`) dans `TIME_CONTROL_META[\"3|2\"]` et test réel Chromium sur `build_inspect_lobby_js`.",
        "**Zéro latence ajoutée :** confirmé dans `stealth.py` — `3 min` et `3 | 2` partagent exactement la même catégorie **`blitz`** (aucun ralentissement lié à l’incrément `+2 s`).",
      ],
    },
    {
      version: "2.5.20",
      date: "30/12/2026",
      title: "Fluidité Autopilot : clic instantané entre comptes actifs & dédoublonnage des snapshots",
      items: [
        "**Pastilles `Actifs :` instantanées :** le clic pour afficher un autre compte en cours ne déclenche plus `pushConfig()` (0 écriture config, 0 recalcul pool/quotas inutile).",
        "**`update_config()` & `_emit_pool_state()` allégés :** suppression des 5 emits intermédiaires redondants et réutilisation d’un **seul `vault.snapshot()`** par cycle au lieu de jusqu’à **18 deepcopies** de `seller_vault.json`.",
        "**Logs Autopilot plafonnés à `200` lignes DOM :** évite le ralentissement progressif sur les sessions longues tout en gardant l’append incrémental.",
      ],
    },
    {
      version: "2.5.19",
      date: "30/12/2026",
      title: "G2G Export CSV en masse par palier + sélecteur Destination dans le créateur",
      items: [
        "**Destination à la création (`Eldorado` / `G2G` / `Auto 80/20`) :** choisis **`G2G (réserver + export CSV par palier)`** directement dans le créateur, avec preset **`50× 800 + 50× 1500`** (limite portée de `50` à **`100` comptes**).",
        "**Découpe CSV intelligente anti-doublon :** génère automatiquement des fichiers propres par palier (`g2g_fresh_800_…csv`, `g2g_fresh_1500_…csv`, `g2g_2000_…csv`, etc.) en UTF-8 dans **`exports/g2g_bulk/`** (option **tout / 5 / 10 / 25 / 50 par fichier**), en dédupliquant `Account ID` / `Account Email` et en excluant les comptes bannis ou Eldorado.",
        "**Panneau Export CSV G2G sur `Ventes Chess` :** compteurs live par palier, bouton **`Générer les CSV G2G`**, **`Télécharger ZIP`**, **`Ouvrir le dossier`**, lien direct **`/stock/upload ↗`**, bouton **`Marquer ce lot en vente G2G`** (verrouillé hors Eldorado) et en-tête CSV personnalisable si G2G change le modèle.",
      ],
    },
    {
      version: "2.5.18",
      date: "30/12/2026",
      title: "Sniper Eldorado : correction « mo/tw », FunPay 0×429, G2G étendu & P25 réaliste",
      items: [
        "**Correction majeure `must_exclude` (frontières de mots) :** les codes courts (`mo`, `tw`, `hk`, `na`, `eu`) ne rejettent plus `Monthly Pass`, `+more`, `between`, `two` ou `arena` (**401+ vraies offres FunPay HSR récupérées**).",
        "**Couverture live 3× plus large & 0× `HTTP 429` :** **Eldorado jusqu’à 900 offres** (3 pages en parallèle), **G2G 162 offres** (slugs vérifiés **`HSR`**, **`ZZZ`**, **`OPBR`** auto-ajoutés) et **FunPay cadencé (0,55 s/lot)** → **5 790 offres, 0 erreur**.",
        "**P25 réaliste anti-marges fantômes :** plafonne la référence à la même tranche ressource (`≤ 1,55× min`, ex. exclut les `90k` du `50k+`) et à **`min(P25, 2e concurrent sûr)`** pour ne jamais ignorer un méga-vendeur comme `CNLTeam` (`$13.52`).",
        "**Alertes, Repricer, Chess & UX :** **`Ignorer`** mémorisé (`dismissed_keys`), **`Purger disparues`**, **`↓ Baisse -$X`**, badge **confiance**, profit barré si disparue, repricer filtrant les combos (**`↑ Capture marge`**), **`Marché Chess`** par mode (`Blitz`/`Rapid` + **`+ Stock`**), recherche Watchlist + Top 3 concurrents, calculateur temps réel, aperçu live dans la fiche stock et alerte taux `EUR→USD` > 24 h.",
      ],
    },
    {
      version: "2.5.17",
      date: "30/12/2026",
      title: "Sniper Eldorado : activité en direct, fraîcheur des alertes, filtre pureté & Marché Chess",
      items: [
        "**Scan en direct & compte à rebours :** barre de progression par étape, point pulsant, logs détaillés en temps réel et décompte seconde par seconde jusqu'au prochain cycle **`Démarrer auto`** (polling adaptatif `1.2 s` en scan / `4 s` au repos).",
        "**Fraîcheur & statut d'existence :** chaque alerte affiche **`● En ligne`** / **`○ Disparue / prix changé`**, heure de détection initiale, dernière vérification (`il y a X`) et nombre de scans confirmés.",
        "**Benchmark pur (anti-pollution combo) :** exclut les bundles personnage + cône limité (ex. `Sparxie + Dazzled by a Flowery World`) de la médiane/P25 des comptes ressources pures (`Jade`/`Astrite`/`Polychrome`).",
        "**Onglet `Marché Chess` :** analyse intelligente de jusqu'à **600 offres live Eldorado (`gameId=547`)** : suppression des années (`OG 2021`/`2026`) avant extraction ELO, exclusion des services **`Custom Elo`**, séparation **`Fresh 800`/`1500`**, **`Diamond`**, **`OG`**, tranches `1300–2400+`, gestion des plages (`1500 - 2000` → borne basse), score **`/100`** des pépites et comparaison directe avec **`KeenHero-EuFk`**.",
      ],
    },
    {
      version: "2.5.16",
      date: "30/12/2026",
      title: "Nouvelle page Sniper Eldorado (arbitrage multi-marchés) + logos & navigation 2 pages",
      items: [
        "**Logos & navigation 2 pages :** ajout des icônes/favicons SVG sur **`Ventes Chess`** (`/`) et **`Sniper Eldorado`** (`/arbitrage`) avec bascule en 1 clic dans le header (même serveur local, aucune donnée mélangée avec Chess ou G2G).",
        "**Scanner & matching strict :** surveille **Eldorado** (`flexibleOffers`), **FunPay** et **G2G** sur 10 produits standardisés sûrs (`HSR`, `WuWa`, `ZZZ`, `Hearthstone`, `Master Duel`, `OPBR`) en utilisant la **borne basse** des intervalles (`32K-35K` = `32000`), séparation serveur/OS stricte (`EU`/`NA`, `Android`/`iOS`) et filtres vendeurs sûrs.",
        "**Calculateur réel, SEO, Instant Delivery & Auto-Repricer :** intègre frais acheteur source + frais vendeur Eldorado (`15%`) + retrait (`4%`), calcule le **prix plancher** exact et **bloque toute publication/repricing à perte** (Dry-Run par défaut).",
      ],
    },
    {
      version: "2.5.15",
      date: "30/12/2026",
      title: "G2G : détection Fresh 1500 réaliste, All Platform FR/EN, prix « . » & /stock/upload auto",
      items: [
        "**Fresh 1500 vs 800 réaliste :** un compte non joué créé à **`1500 ELO`** (même sans le flag `fresh_account`) conserve son vrai **`1500 ELO`** et passe dans le palier **`fresh_1500`** (`1.49 €`) au lieu de retomber sur `800 ELO` (`0.99 €`). Doublon `fresh_800` retiré (`G1798589156732TG` réservé à **`fresh_1500`**).",
        "**`All Platform` + prix au point `.` :** sélection FR/EN robuste du menu **`Platform` / `Plateforme`** (fallback clic DOM), prix forcé avec point décimal **`.`** + fallback saisie clavier réelle CDP si Vue/Quasar rejette `setNative`.",
        "**1 clic sur `/stock/upload` :** **`Préremplir dans Chrome G2G (:9235)`** saute directement vers l’URL de stock du palier, clique **`Téléchargement manuel`** → **`Télécharger plus`** → **`+ Ajouter Accounts`**, puis remplit automatiquement les **5 champs**.",
      ],
    },
    {
      version: "2.5.14",
      date: "29/12/2026",
      title: "Eldorado : passage automatique « En ligne » au lancement",
      items: [
        "**Auto-online officiel :** au démarrage de Chess Assistant Pro (puis toutes les **10 min**), appelle **`PUT /api/offerUser/me/switchOnline`** en arrière-plan pour maintenir le compte En ligne.",
        "**Sans erreur parasite :** gère proprement la réponse HTTP `400` *« The user is already Online »* quand tu es déjà en ligne.",
      ],
    },
    {
      version: "2.5.13",
      date: "29/12/2026",
      title: "Rythme équilibré 95/92/90% + mise en pause auto après 2× lobby bloqué",
      items: [
        "**Compromis anti-défaites :** `2000–2200` passe de `90%` → **`95%`**, `2300` de `85%` → **`92%`**, `2400+` de `82%` → **`90%`**, avec plafond moteur assoupli (`+290 / +340`) pour éviter les séries de 3–5 défaites tout en restant sous `100%`.",
        "**Anti-boucle pool :** tout compte qui échoue **`2×`** sur `Matchmaking impossible / Lobby bloqué` est mis en pause auto (fini les 49 boucles d'un compte bloqué comme `CoolSquare9583`).",
      ],
    },
    {
      version: "2.5.12",
      date: "29/12/2026",
      title: "Correctif anti-doublon sur les annonces groupées Fresh 800 / 1500 Eldorado",
      items: [
        "**Cause trouvée :** en cas de création en parallèle ou d'erreur réseau temporaire (`POST /secret-details` / listing offres), `create_or_add_fresh_bundle_offer` créait une **2e annonce Fresh 800** (`Quantité : 1` à côté de `Quantité : 4`).",
        "**Triple protection :** verrou `_fresh_bundle_lock`, réutilisation de l'ID d'offre sauvegardé en cas de panne API temporaire, et **retry + blocage anti-doublon** (ne crée jamais de nouvelle annonce si une offre Fresh existe déjà).",
      ],
    },
    {
      version: "2.5.11",
      date: "29/12/2026",
      title: "G2G 20% : départ à zéro sans rattrapage de l'historique Eldorado",
      items: [
        "**Aucun rattrapage :** les anciennes ventes Eldorado avant `2026-12-29T06:56:00` sont ignorées dans le calcul 80/20.",
        "**Rythme strict dès cette nuit** sur chaque palier `2000+` (hors bans) : **`#1..#4` → Eldorado, `#5` → G2G**, `#6..#9` → Eldorado, `#10` → G2G.",
      ],
    },
    {
      version: "2.5.10",
      date: "29/12/2026",
      title: "G2G 20% : exclusion des 1300+ (défaite partie 1) & Fresh + vérif mail maintenue",
      items: [
        "**Exception `1300+` / Fresh :** les comptes `< 2000`, `allow_sub_2000_sell` (défaite partie 1 à `$1.28`) et `fresh_account` partent **100 % automatiquement sur Eldorado**, même avec la répartition G2G active.",
        "**Vérification mail & rang identique pour G2G :** les comptes réservés G2G passent bien par **`verify_account_mail_ready` + `ensure_chesscom_email_verified` + `verify_account_ranks_ready`** avant d'obtenir le badge **`Prêt pour la vente G2G`** (sans publication Eldorado).",
      ],
    },
    {
      version: "2.5.9",
      date: "29/12/2026",
      title: "Répartition auto 80% Eldorado / 20% G2G + badges distincts",
      items: [
        "**Split automatique par palier (hors bans) :** quand un compte atteint son objectif ELO, **`20%`** de chaque tranche (réglable `0–100%` dans Options de session) sont gardés de côté avec le badge **`Prêt pour la vente G2G`** au lieu de partir sur Eldorado.",
        "**Badges ultra clairs :** **`En vente Eldorado`** (or), **`Prêt pour la vente G2G`** (bleu), **`En vente G2G`** (vert), **`Vendu G2G`** / **`Vendu`** (violet).",
        "**Protection anti-doublon :** les comptes réservés G2G sont exclus de la publication auto Eldorado, de la sélection groupée Eldorado et du pool Autopilot.",
      ],
    },
    {
      version: "2.5.8",
      date: "29/12/2026",
      title: "G2G : enchaînement automatique « Télécharger plus » → « + Ajouter Accounts »",
      items: [
        "**Fix empilage de stock G2G :** juste après un upload réussi (`Processus de téléchargement terminé`), l'app clique maintenant toute seule sur **`Télécharger plus`**, attend puis clique sur **`+ Ajouter Accounts`** avant de remplir les 5 champs.",
      ],
    },
    {
      version: "2.5.7",
      date: "29/12/2026",
      title: "Calibration ~1500 : vraie redescente au-dessus de 1560 ELO",
      items: [
        "**Cause trouvée :** même en `Skill Level 0` (`800 ELO`), Stockfish 17 à profondeur 6 battait un humain `1698` (`+7.86`, `1829`).",
        "**Fix isolé (`calibration_band_mode` uniquement) :** dès `ply >= 10` et `ELO >= 1560`, choisit des coups faibles naturels (blunders sur cases attaquées / pire candidat) pour redescendre réellement entre **`1400` et `1600`** sans abandon suspect. Aucun impact sur l'Autopilot normal ni Eldorado.",
      ],
    },
    {
      version: "2.5.6",
      date: "29/12/2026",
      title: "G2G : Chesscom sans point partout + cartes paliers Active / À créer",
      items: [
        "**Anti-filtre G2G permanent :** remplacement de `Chess.com` par **`Chesscom`** dans les 8 titres/descriptions G2G, le média par défaut, et normalisation automatique dans `sanitize_g2g_description` (Eldorado reste intact).",
        "**Grille des 8 paliers plus claire :** badges **`Active`** (vert, `Stock ↗` / `Éditer ↗` / `Recréer`) vs **`À créer`** (`1. Créer fiche`) + mise à jour en direct dès que G2G renvoie l'ID `G…`.",
      ],
    },
    {
      version: "2.5.5",
      date: "29/12/2026",
      title: "Correctif calibration ~1500 : vrai frein Skill Level 0 au-dessus de 1525 ELO",
      items: [
        "**Cause trouvée :** `opp - 350` dépassait `1320` dès que l'adversaire montait à `1670–1840`, ce qui réactivait `UCI_Elo` (trop fort face aux humains Chess.com en Blitz) et faisait grimper le compte jusqu'à `1841`.",
        "**Fix :** au-dessus de `1560`, la force passe à **`800` (`Skill Level 0`)** fixe ; entre `1525` et `1560`, **`920` (`Skill Level 0`)** ; au centre, **`1100` (`Skill Level 2`)** — sans jamais remonter avec le niveau de l'adversaire.",
        "**Log corrigé :** affiche `(bande 1400-1600)` dès la connexion au lieu de `(70% WR auto anti-ban)`.",
      ],
    },
    {
      version: "2.5.4",
      date: "29/12/2026",
      title: "Bouton « Calibrer ~1500 (6 parties) » (bande 1400–1600 sans vente auto)",
      items: [
        "**Nouveau bouton en 1 clic dans Autopilot :** `Calibrer ~1500 (6 parties)` lance exactement **6 parties** sur le compte sélectionné et la cadence choisie (`3 min`, `10 min`, etc.).",
        "**Pilotage dynamique 1400–1600 :** baisse la force si le compte monte au-dessus de `1530`, la monte s'il descend sous `1470`, équilibre entre les deux.",
        "**100 % isolé :** désactive pour cette session la vente auto, l'arrêt dès `1500`, la vente directe `$1.28` sur défaite partie 1 et la calibration Bullet/Rapide — sans modifier tes réglages globaux.",
      ],
    },
    {
      version: "2.5.3",
      date: "29/12/2026",
      title: "Correctif critique : disparition visuelle des statuts En vente / Vendu après vérif mail",
      items: [
        "**Cause trouvée :** à la fin d'une vérification e-mail en arrière-plan (ex. `@CoolSquare9583`), `app.py` émettait un dictionnaire imbriqué `{statuses, details}` au lieu de la map plate `{pid: status}`, ce qui vidait temporairement les badges `En vente`/`Vendu` dans l'UI.",
        "**Double garde-fou :** correction de l'émission dans `app.py` + dépliage défensif dans `_on_sale_statuses` et `ui/app.js`.",
      ],
    },
    {
      version: "2.5.2",
      date: "29/12/2026",
      title: "G2G : nouveaux prix entre-deux (0,99 € → 19,99 €) & titres SEO ELO",
      items: [
        "**Nouveaux prix par défaut G2G (indépendants d'Eldorado) :** `0,99 €` (800 Fresh), `1,49 €` (1500 Fresh), `2,99 €` (1300+), `4,99 €` (2000+), `5,99 €` (2100+), `7,99 €` (2200+), `11,99 €` (2300+), `19,99 €` (2400+).",
        "**Titres & descriptions SEO G2G :** ajout du mot-clé **`ELO`** (conforme aux *Trending searches* G2G `chesscom / elo / 2000`) et textes génériques sans ELO exact ni URL pour les 8 paliers groupés.",
      ],
    },
    {
      version: "2.5.1",
      date: "29/12/2026",
      title: "Badge « En vente G2G » / « Vendu G2G » dans la barre latérale",
      items: [
        "**Suivi G2G en direct dans l'app principale :** les comptes `g2g_status = listed/sold` affichent maintenant un badge **`En vente G2G`** / **`Vendu G2G`**, apparaissent dans les filtres **En vente** / **Vendus**, et sont exclus de la sélection groupée Eldorado.",
      ],
    },
    {
      version: "2.5.0",
      date: "29/12/2026",
      title: "G2G : 8 annonces groupées Blitz & Fresh (100 % isolé d'Eldorado)",
      items: [
        "**8 paliers fixes G2G (`800 Fresh`, `1500 Fresh`, `1300+`, `2000+`, `2100+`, `2200+`, `2300+`, `2400+`) :** titres et descriptions génériques sans ELO exact ni URL, permettant d'empiler plusieurs comptes dans la même offre G2G pour cumuler les ventes et avis.",
        "**Ajout direct au stock (`/stock/upload`) :** dès que l'ID offre (`G…`) d'un palier est enregistré (ex. `G1798516898893QR` pour `2200+`), `Préremplir` saute directement sur la page de stock, ouvre `+ Ajouter Accounts` et remplit les 5 champs sans lien.",
        "**Zéro impact sur Eldorado :** tout est strictement limité à `vault.g2g`, `/api/g2g/*` et l'onglet G2G.",
      ],
    },
    {
      version: "2.4.9",
      date: "29/12/2026",
      title: "G2G Additional Note minimal (zéro mot de passe ni domaine)",
      items: [
        "**Sécurité & validation G2G :** `Additional Note` contient désormais uniquement `Username`, `Webmail` (nom sans lien) et `Original Email: Yes` — les identifiants restent exclusivement dans les 4 champs dédiés masqués.",
      ],
    },
    {
      version: "2.4.8",
      date: "29/12/2026",
      title: "G2G étape 2 : suppression des URLs bloquées dans Additional Note",
      items: [
        "**Anti-rejet G2G (`contient un lien`) :** la ligne `Webmail: https://...` dans `Additional Note` est automatiquement convertie en nom de fournisseur sans lien (`Webmail: FirstMail`, `Outlook`, etc.) pour éviter le rejet à la soumission.",
      ],
    },
    {
      version: "2.4.7",
      date: "29/12/2026",
      title: "G2G étape 2 (/stock/upload) : ouverture auto + remplissage des 5 champs",
      items: [
        "**Modale `Ajouter Accounts` G2G automatisée :** au clic sur `Préremplir` sur l'étape 2 (`/stock/upload`), le logiciel ouvre automatiquement la modale si fermée et remplit `Account ID`, `Password`, `Account Email`, `Email Password` et `Additional Note` par détection exacte des libellés.",
      ],
    },
    {
      version: "2.4.6",
      date: "29/12/2026",
      title: "Correctif pré-remplissage G2G complet (All Platform, prix, média, livraison auto)",
      items: [
        "**Correction du bug JS `[] || pv.options` :** `All Platform` est maintenant sélectionné systématiquement dès le chargement de G2G (plus fallback DOM automatique si nécessaire).",
        "**Attente de montage complète + 2e passe réactive :** les champs `Prix`, `Galerie de médias` (titre + URL HTTPS), `Livraison automatique` et `Livraison instantanée` sont désormais garantis remplis et vérifiés.",
      ],
    },
    {
      version: "2.4.5",
      date: "29/12/2026",
      title: "G2G pré-remplissage rapide, Platform « All Platform » fiable & Galerie de médias",
      items: [
        "**Pré-remplissage G2G quasi instantané :** suppression du double rafraîchissement réseau Chess.com et du `refreshState` redondant avant `/api/g2g/publish`, connexion CDP directe sans double inspection.",
        "**Platform « All Platform » garanti :** attente active du chargement des options Quasar/Vue, détection par libellé `Platform` et fallback DOM si nécessaire.",
        "**Galerie de médias G2G :** image Roi bleu/or sauvegardée dans `assets/g2g_chess_king.jpg`, aperçu dans l'onglet G2G + champs persistants `Titre du média` et `URL HTTPS` (Imgur, Postimages, Dropbox, Flickr, 500px) injectés automatiquement.",
      ],
    },
    {
      version: "2.4.4",
      date: "29/12/2026",
      title: "Stop boucle retrait Eldorado sur compte banni déjà réservé ou vendu",
      items: [
        "**Anti-boucle retrait Eldorado (`already reserved or sold`) :** si un compte banni dans une annonce groupée Fresh a déjà été réservé ou acheté sur Eldorado, le logiciel ne boucle plus toutes les 45s en rouge, nettoie l'état local et lance une synchro des commandes.",
        "**Nettoyage complet après `deleted_detail` :** réinitialisation propre de `offer_id` et `account_detail_id` pour stopper immédiatement les re-tentatives du chien de garde.",
      ],
    },
    {
      version: "2.4.3",
      date: "28/12/2026",
      title: "Correctif Mode Gaming, vérif mail /activate_account, cooldown 15/15 & options vente",
      items: [
        "**Correctif `base_threads` en Mode Gaming :** suppression du crash `UnifiedEngineService.apply_live_gaming_mode()` au lancement d'un compte quand le Mode Gaming est activé.",
        "**Activation e-mail Chess.com plus fiable :** anti double-clic sur le bouton vert `Activez votre compte` et vérification automatique sur `/settings` avant de conclure `verification_link_unconfirmed`.",
        "**Rotation après `15/15 parties` (`max_games`) :** un compte ayant atteint la limite de session entre en pause `15 min` au lieu de relancer 3s plus tard et risquer un ban.",
        "**Page Vente & Options de session :** nouveau bouton **« Enlever de la vente »** (`ready`) et case persistante **« Vendre direct ($1.28) si défaite Partie 1 »** pour laisser monter à 2000–2400 quand souhaité.",
      ],
    },
    {
      version: "2.4.2",
      date: "28/12/2026",
      title: "Pauses adaptatives zéro ralentissement, suivi CPU/RAM en direct & nettoyage Chrome",
      items: [
        "**Pauses Pool zéro ralentissement :** si les comptes dispos passent sous le nombre de slots simultanés, les pauses en attente s'accélèrent automatiquement ; dès qu'un slot libre en a besoin, la pause la plus ancienne se termine instantanément (`0s`).",
        "**Indicateur CPU & RAM en direct dans la barre supérieure :** affichage permanent du pourcentage processeur (`CPU %`) et mémoire (`RAM %` + Go utilisés/total) actualisé toutes les 3 secondes, avec alerte ambre/rouge en cas de charge élevée.",
        "**Fermeture propre des Chromes headless sur CAPTCHA :** évite les fenêtres Chrome invisibles bloquées en mémoire (~600 Mo économisés par blocage).",
      ],
    },
    {
      version: "2.4.1",
      date: "28/12/2026",
      title: "Mix 800/1500 en 2 annonces stock, G2G complet, FirstMail étendu & reprise 421",
      items: [
        "**Créateur mix 800/1500 & 2 annonces à stock partagé :** compteurs séparés `800`/`1500`, boutons `10× 800 + 10× 1500`, `5× 800 + 5× 1500`, `50/50 Réserve`, publication Fresh auto en 2 fiches Eldorado groupées (`800 = $0.05` · `1500 = $0.10`), synchro 1-à-1 et suppression unitaire sécurisée.",
        "**G2G pré-remplissage & verrouillage croisé :** ouverture directe Chess Accounts, champ Auto-Delivery lisible en clair, sélection Vue/Quasar fiable sans liens/emojis et verrouillage mutuel Eldorado ↔ G2G.",
        "**Comptes Prêts / Objectif OK débloqués :** les comptes déjà à 2000 ELO restent visibles/sélectionnables dans `Comptes du pool` + bouton `Répartir quotas ≤ 2400`.",
        "**FirstMail & stabilité Pool :** ajout de `skytacoblitz.com` / `flytellablitz.com`, import CSV G2G tolérant et récupération automatique sur erreur Cloudflare `421 Misdirected Request` ou lobby vide.",
      ],
    },
    {
      version: "2.4.0",
      date: "27/12/2026",
      title: "Fresh 800/1500, Vente directe défaite G1, Mode Gaming CPU & Titres ELO classés",
      items: [
        "**Mode Gaming en direct (Valorant / Ryzen 7 5800X3D) :** réduit le pool à `≤ 2` comptes en douceur (les 2 premiers finissant leur partie ne sont pas relancés, puis retour instantané à `4` au décochage), abaisse la priorité/affinité CPU sans jamais couper le clock Blitz.",
        "**Pool humanisé sans ralentissement & 2300/2400 renforcés :** pause espacée `10–15 min` uniquement lorsqu'une vraie file d'attente attend (`>= 8` comptes) — sinon enchaînement continu ; `2400` plafonné à `82%` WR & stints `1–2` parties ; rotation équitable FIFO.",
        "**Comptes Fresh (`800` = `$0.05` · `1500` = `$0.10`) & défaite partie 1 :** choix du niveau initial dès la création + vente immédiate à l'ELO actuel (`$1.28`) si la 1re partie est perdue ; bouton vert « Activez votre compte » confirmé en arrière-plan dès la création.",
        "**Titres ELO triés, Proxies optionnels, Image perso & G2G rapide :** le plus haut rang affiché en premier (`Rapid 2000+` conservé si Blitz ≥ 2000), proxies optionnels par pool/profil, image locale par collaborateur et copie auto du bloc Auto-Delivery G2G.",
      ],
    },
    {
      version: "2.3.14",
      date: "26/12/2026",
      title: "Réserve de sécurité dédiée aux refunds par palier d'ELO",
      items: [
        "**Statuts verrouillés `refund_reserve` & `refund_delivered` :** stockés en base SQLite (`elo_tier`, `refund_note`, `refund_delivered_at`) et dans `SellerVault`, exclus de l'Autopilot, des ventes Eldorado et des exports.",
        "**Activation stricte (« Remplir la réserve refund ») + bouton « Remplir réserve » :** tant que la case est décochée, la réserve ne se remplit jamais ; une fois cochée, les paliers complets alimentent la réserve jusqu'à `Cible / palier` (`2` par défaut) et le bouton comble uniquement les paliers en manque.",
        "**Suivi en direct & livraison refund en 1 clic :** chaque palier affiche `Quota · Refund X/Y` en direct, et le bouton **« Copier / Utiliser pour un refund »** copie toutes les infos (ID, MDP, mail, MDP mail, URL) puis passe le compte en `refund_delivered`.",
      ],
    },
    {
      version: "2.3.13",
      date: "26/12/2026",
      title: "Pool auto-réparant : 4 slots maintenus en continu (vérifs, bans, erreurs)",
      items: [
        "**Aucun slot perdu même en cas de vérification / captcha / ban / erreur :** un compte bloqué sur une vérification manuelle est immédiatement mis à l'écart du pool auto (sans tourner en boucle) et **un compte sain prend sa place instantanément**.",
        "**Remplacement garanti sur toute sortie (`idle`, `error`, `rotated`, `done`, ban) + réveil auto toutes les 15s :** si un lancement échoue ou qu'un slot se libère avant les autres, le Pool complète tous les slots ouverts jusqu'à `Simultanés` (ex: `4/4`).",
      ],
    },
    {
      version: "2.3.12",
      date: "26/12/2026",
      title: "Anti-ban 2000–2200 + anti-flag Blitz 3 min (plus de défaites au temps)",
      items: [
        "**Protection anti-ban étendue dès 2000–2200 ELO** : force progressive adaptée à l'adversaire dès la G1 (fini le `2450 ELO` face aux `1500` à `94–98%`), rythme naturel **`90%` WR** (`85%` sur `2300/2400`) et **rotation auto toutes les `3` parties** (`4–6 min` de pause par compte dans le Pool).",
        "**Anti-timeout Blitz 3 min (`< 55s` / `< 28s`) :** délais humains et temps Stockfish accélérés en fin de pendule, sans pénalité ELO excessive qui faisait gaffer à `65+` coups.",
      ],
    },
    {
      version: "2.3.11",
      date: "26/12/2026",
      title: "Mise en vente garantie même si la vérif e-mail Chess.com échoue",
      items: [
        "Avant la publication Eldorado, l'accès acheteur au mail (`IMAP Firstmail` / `Outlook`) reste contrôlé, et la vérification du lien sur Chess.com est toujours tentée en bonus (`~25s`), **mais un échec ou bug de la vérif Chess.com ne bloque plus jamais la mise en vente**.",
      ],
    },
    {
      version: "2.3.10",
      date: "26/12/2026",
      title: "Mise en attente 10 min (au lieu de Mis de côté) sur « Something went wrong »",
      items: [
        "Lorsqu'une erreur **`Something went wrong. Please try again.`** survient sur Chess.com (`register_error` / `network_timeout`), l'e-mail **reste en `Dispo` avec un délai d'attente de `10` min** (`En attente (HH:MM)`) au lieu de basculer en `Mis de côté` — il est donc réessayé automatiquement plus tard.",
        "**`Re-tester échecs`** récupère aussi les anciens `register_error` restés en `Mis de côté` (sans compte Chess.com associé).",
      ],
    },
    {
      version: "2.3.9",
      date: "26/12/2026",
      title: "Changement auto d'e-mail sur erreur Chess.com (« Something went wrong »)",
      items: [
        "Détection directe de **`Something went wrong. Please try again.`** / **`Une erreur est survenue`** (ou 3 refus consécutifs à l'étape e-mail/mot de passe) : au lieu de bloquer le lot sur `Boucle /register`, l'e-mail en erreur est mis de côté, la fenêtre fermée proprement et le lot passe **automatiquement à l'e-mail suivant** (avec arrêt de sécurité après `3` erreurs consécutives).",
      ],
    },
    {
      version: "2.3.8",
      date: "26/12/2026",
      title: "Fix clic auto « Continuer avec e-mail / Continue with Email » (FR & EN)",
      items: [
        "Prise en charge complète de la page `/fr/register` et `/register` : clic auto sur **`Continuer avec une adresse e-mail`**, **`Continuer avec email`**, **`Continue with Email`** (`data-cy=\"signUp\"`) ainsi que sur la bannière **`J'accepte`**.",
        "Suppression du faux blocage `Boucle /register` et faux blocages CAPTCHA sur l'écran d'accueil `/register` avant la saisie du mail.",
      ],
    },
    {
      version: "2.3.7",
      date: "26/12/2026",
      title: "Palier ELO adaptatif en direct quand un saut rapproche de la tranche supérieure",
      items: [
        "En mode **Répartition auto (quotas)**, si un compte vise par exemple `2000`, gagne une partie et saute à **`2050+`** (`<= 50 ELO` du palier suivant), son objectif passe **automatiquement en direct à `2100`** (idem `2150+ → 2200`, etc.) tant que le palier du dessus a encore du quota disponible et reste sous le plafond configuré (`max_cap`), sans jamais annuler la sécurité défaite 1re partie (`2000`).",
      ],
    },
    {
      version: "2.3.6",
      date: "26/12/2026",
      title: "Firstmail + CSV G2G, vérif webmail/IMAP & création en chaîne arrière-plan",
      items: [
        "Support natif **Firstmail** (`firstmail.ltd/webmail/`, `imap.firstmail.ltd` sur `@fmze.net`, `@firstmailprime.com`, `@otpzmail.com`, `@durovmail.com`, etc.) et import direct des exports **`.csv` G2G**.",
        "Vérification **1 par 1** de la vraie connexion acheteur (`email + mot de passe` Outlook web / IMAP) à la création ET juste avant la mise en vente Eldorado, avec écartement automatique des boîtes inutilisables.",
        "Création en chaîne **ultra-rapide** : après le contrôle humain Cloudflare et la sélection `1500 ELO`, l'activation Chess.com (`Activez votre compte` sur `/home/activate_account`) se termine en **arrière-plan sans fenêtre** pendant que le compte suivant s'ouvre aussitôt, et les faux blocages `Continue with Email` sont levés.",
      ],
    },
    {
      version: "2.3.5",
      date: "25/12/2026",
      title: "Plafond ELO répartition auto (2000–2200) & repli 2000 si défaite partie #1",
      items: [
        "Nouveau sélecteur **Plafond répartition auto** (`2000` / `2100` / **`2200`** / `2300` / `2400`) en direct dans *Options de session* (affiché aussi sur le badge `Auto ≤ 2200`) : permet de répartir uniquement entre **2000, 2100 et 2200 ELO** sans lancer de 2300/2400 risqués.",
        "Sécurité compte neuf : si un compte fait une **défaite dès sa toute 1re partie** (`0V/1D` / `< 1490` ELO au départ), son objectif est automatiquement ramené à **2000 ELO** puis mis en vente.",
      ],
    },
    {
      version: "2.3.4",
      date: "25/12/2026",
      title: "Créateur de comptes : passage auto si e-mail déjà utilisé",
      items: [
        "Détecte le message Chess.com *« An account already exists with this email address »*, passe automatiquement l'e-mail en échec (`email_already_used`), ferme Chrome proprement et enchaîne sur les comptes suivants du lot.",
      ],
    },
    {
      version: "2.3.3",
      date: "25/12/2026",
      title: "Boutons Pool Prêts/Filtre, quotas intelligents, G2G & garde Parties max.",
      items: [
        "Boutons **Prêts** et **Filtre** en 1 clic dans **Comptes du pool** pour inclure tous les comptes prêts ou filtrés sans tout cocher à la main.",
        "Répartition **quotas intelligents** corrigée : priorise les paliers **2000–2200** tant qu'ils ont du déficit avant de pousser vers 2300/2400, et termine les comptes proches (`<= 60 ELO`) dans le palier suivant.",
        "Garde **Parties max.** : un arrêt par limite de parties sous l'objectif ne passe plus `done` ni en mise en vente auto, et toute commande Eldorado annulée remet automatiquement le compte en **Prêt**.",
      ],
    },
    {
      version: "2.3.2",
      date: "23/12/2026",
      title: "Pagination (20/page) & filtre Tous épuré dans Mes comptes",
      items: [
        "Pagination par tranches de **20 comptes par page** dans *Mes comptes Chess.com* (page Vente) et dans la barre de gauche du tableau de bord principal.",
        "Le filtre **Tous** masque désormais automatiquement les comptes **Bannis** et **Vendus** pour garder la liste propre, tout en conservant les filtres dédiés **Prêts à vendre**, **En vente**, **Vendus** et **Bannis**.",
      ],
    },
    {
      version: "2.3.1",
      date: "23/12/2026",
      title: "Sync ELO live post-partie & repli auto Bullet 2|1 -> 1|1 -> 1 min",
      items: [
        "Lecture prioritaire de `/callback/member/stats` et retry post-partie dès qu'une Victoire/Défaite vient de se terminer pour détecter immédiatement l'objectif atteint sans lancer de partie Blitz inutile.",
        "Annulation propre des recherches stagnantes et repli automatique `2 | 1 -> 1 | 1 -> 1 min` si `2 | 1` ne trouve aucun adversaire en calibration Bullet.",
      ],
    },
    {
      version: "2.3.0",
      date: "23/12/2026",
      title: "Calibration post-Blitz (Bullet 2|1 + Rapide 10m vitesse Blitz) & vérif réelle du profil avant vente",
      items: [
        "Une fois l'ELO Blitz objectif atteint, l'Autopilot enchaîne automatiquement 1 partie en **Bullet `2 | 1`** (cadence bullet la plus longue) puis 1 partie en **Rapide `10 min`** jouée **à la vitesse Blitz**.",
        "Suppression des faux rangs copiés ou arrondis (`Bullet = Blitz`, `Rapid = 2000`) et de la note d'initialisation : l'annonce affiche les **vrais rangs réels** Chess.com dans chaque mode (`Blitz`, `Bullet`, `Rapide`).",
        "Vérification précise du profil (`/member/<pseudo>` + `/callback/member/stats` + `/games/archives`) avant la fin de session et avant toute publication Eldorado (`_publish_profile_to_eldorado`, `/api/eldorado/publish_api`, Pré-remplir Chrome).",
      ],
    },
    {
      version: "2.2.11",
      date: "23/12/2026",
      title: "Anti-doublon Eldorado (Active + En pause), sync ELO/Titre/Prix & palier 2400 à $7.98",
      items: [
        "Tarifs stricts par tranche sans entre-deux : 2000–2099 à `$1.98`, 2100–2199 à `$2.48`, 2200–2299 à `$2.98`, 2300–2399 à `$3.98`, et 2400+ remonté à `$7.98`.",
        "Priorité automatique dans la file du Pool pour les comptes proches du palier supérieur avec déficit (ex. `2160` monté en priorité vers `2200`).",
        "Verrouillage anti-doublon sur toutes les routes de publication (`_publish_profile_to_eldorado`, `/api/eldorado/publish_api`, batch UI) avec contrôle distant des offres `Active` ET `En pause` avant toute création + bouton sécurisé « Nettoyer doublons » dans Vente.",
        "Synchronisation stricte ELO / Titre / Prix : rafraîchissement Chess.com + dernière partie archivée, régénération des anciens titres auto figés (fin des `Blitz 2000` sur comptes `2105+`) et alignement du prix sur le vrai ELO publié.",
      ],
    },
    {
      version: "2.2.10",
      date: "23/12/2026",
      title: "Antigel CDP, fermeture Chrome sur erreur & garde-fou anti-blocage",
      items: [
        "Correction d'une boucle récursive infinie dans `send_cdp` / `_apply_headless_stealth` qui figeait les workers indéfiniment sur « Reconnexion Chrome CDP... » dès qu'un onglet Chrome devenait lent ou saturé.",
        "`_ensure_cdp_or_relaunch` teste désormais réellement l'exécution JS (`evaluate_js(\"1\")`) après reconnexion : si le moteur de rendu Chrome est figé, il ferme et relance proprement Chrome au lieu de boucler.",
        "Fermeture systématique de Chrome sans fenêtre même en sortie d'erreur/bannissement (hors CAPTCHA) pour éviter l'accumulation de processus Chrome en RAM, garde-fou anti auto-match expiré après 12 s si un bot se reconnecte (+ plafond 90 s au lobby), et scan allégé des processus Chrome.",
      ],
    },
    {
      version: "2.2.9",
      date: "23/12/2026",
      title: "Anti-collision pseudo & détection « That username is taken » à la création",
      items: [
        "Pré-vérification automatique de disponibilité sur l'API Chess.com avant même d'ouvrir Chrome (`generate_available_chess_username`) + passage à 4 chiffres aléatoires (10x plus de combinaisons libres).",
        "Détection du message exact `That username is taken` (et variantes FR) lors de l'étape pseudo, suppression de la fausse redirection `/login` sur pseudo déjà pris, et changement automatique vers un autre pseudo disponible avec délai de grâce de saisie.",
      ],
    },
    {
      version: "2.2.8",
      date: "23/12/2026",
      title: "Sélection fiable de « Je joue en tournoi » (1500 ELO) & isolation CDP création",
      items: [
        "Correction de la sélection de niveau sur `/onboarding` : détecte la classe `cc-button-selected-border` de Chess.com sur « Je joue en tournoi », attend la réactivation de « Continuer » au cycle suivant, empêche le handler générique `/onboarding` de court-circuiter le choix de niveau et réactive les clics auto à l'arrivée sur `/onboarding` même après une pause temporaire sur `/register`.",
        "Création isolée sur les ports CDP `9240+` (au lieu de `:9229`) + garde anti-doublon de pseudo inter-profils pour empêcher qu'une ouverture manuelle sur `:9229` n'écrase ou ne lie le mauvais profil.",
      ],
    },
    {
      version: "2.2.7",
      date: "23/12/2026",
      title: "Mise en vente auto & badge ELO protégés contre le cache tardif de Chess.com",
      items: [
        "Correction de l'auto-publication post-objectif : lorsque l'API publique Chess.com (`/stats`) tarde à rafraîchir son cache après la dernière partie (ex. compte à 2211/2204 en direct mais encore < 2200 sur l'API), `_publish_profile_to_eldorado` utilise désormais l'ELO final validé par Autopilot et met à jour le badge de gauche immédiatement (avec 3 relances automatiques à 45 s en secours).",
        "`refresh_account_badges_async` n'écrase plus à la baisse un ELO fraîchement validé en direct par un retour `/stats` périmé, et sauvegarde l'ELO final atteint dans le coffre dès la fin de session.",
      ],
    },
    {
      version: "2.2.6",
      date: "22/12/2026",
      title: "Correction publication API Eldorado (devise USD forcée, ELO titre & détail d'erreur exact)",
      items: [
        "Devise USD forcée dans `create_account_offer` : corrige le rejet HTTP 400 Eldorado (`Invalid offer unit price currency. It must be in USD.`) lorsque le coffre avait « EUR » sélectionné.",
        "`call_api` expose désormais le vrai message d'erreur HTTP/API dans `error` au lieu d'afficher « Erreur API » générique.",
        "`_best_rating_summary` lit désormais aussi `badge.ratings` (sans exiger `badge.modes`), évitant les titres générés avec « Unrated » lors de la publication.",
      ],
    },
    {
      version: "2.2.5",
      date: "22/12/2026",
      title: "Apprentissage automatique de l'image d'offre Eldorado lors de la publication groupée",
      items: [
        "La publication directe / groupée depuis l'application récupère automatiquement l'image d'offre existante via l'API Eldorado (`fetch_my_offers_and_learn_image`) si elle n'est pas encore en cache local, sans obliger à ouvrir Vente + Pré-remplir Chrome.",
      ],
    },
    {
      version: "2.2.4",
      date: "22/12/2026",
      title: "Création de comptes Chess.com accélérée & ouverture sur l'écran secondaire gauche",
      items: [
        "Création de comptes 3× à 4× plus rapide : connexion WebSocket CDP persistante, sondage 0,28 s, enchaînement immédiat entre étapes (Splash → E-mail → Niveau → Pseudo → Onboarding), attente inter-comptes réduite à 1 s et vérif e-mail plus réactive.",
        "Placement automatique sur l'écran de gauche : détection multi-écrans Windows, lancement Chrome direct sur le moniteur gauche (--window-position / --window-size + Browser.setWindowBounds) et mode sans vol de focus (SW_SHOWNOACTIVATE) pour ne pas déranger l'écran principal.",
      ],
    },
    {
      version: "2.2.3",
      date: "22/12/2026",
      title: "Sélection multi-comptes, Publication groupée & Intégration Quotas des comptes prêts",
      items: [
        "Nouveau filtre « Prêts » + cases à cocher dans la liste des comptes avec barre « Publier (N) » pour mettre en vente plusieurs comptes directement depuis l'application principale (avec vérif mail + prix auto par palier).",
        "Nouvelle section « Prêts hors vente » dans Quotas Marché (boutons rapides « ≥ 2200 », « 2150–2199 », « Tout », « Publier sélection » et « Monter → 2200 ») + badge « +X prêt(s) » sur chaque palier.",
        "Correction de l'extraction d'offer_id API Eldorado lors de la publication auto et priorité donnée au palier suivant (ex. 2199 → 2200) en répartition intelligente quand un compte est à ≤ 60 ELO du seuil.",
      ],
    },
    {
      version: "2.2.2",
      date: "22/12/2026",
      title: "Contrôles du Pool & réglages Autopilot appliqués en temps réel",
      items: [
        "Désélection d'un compte du Pool en direct : retire immédiatement les comptes en attente et programme l'arrêt après la partie en cours (ou immédiat hors partie) sur les comptes déjà lancés, sans attendre la prochaine session.",
        "Ajout d'un compte ou hausse des « Simultanés » en direct : démarre aussitôt les nouveaux créneaux libres ; réduction (ex. 4 → 3) laisse finir la partie en cours sans renouveler.",
        "Objectif ELO, bascule « Répartition intelligente par quotas ↔ Manuel », « Max parties » et « Mise en vente auto » appliqués instantanément aux bots actifs (et annulation des timers auto-vente si décoché).",
      ],
    },
    {
      version: "2.2.1",
      date: "22/12/2026",
      title: "Vérification E-mail Chess.com auto, Import .txt + Blocklist & Tri Auto",
      items: [
        "Vérification automatique de l'adresse e-mail directement sur Chess.com (« Vérifiez votre mail » / liens links.chess.com / code) dès la création du compte ET avant toute mise en vente API après contrôle de la boîte mail.",
        "Chargeurs de fichiers .txt (et glisser-déposer) pour les e-mails et pour une blocklist persistante (adresses ou @domaines exclus définitivement).",
        "Déduplication stricte (lot, base SQLite, coffre, blocklist) et tri/vérification automatique dès l'importation + bouton « Re-tester échecs » pour récupérer les faux blocages IMAP via Outlook REST v2.",
      ],
    },
    {
      version: "2.2.0",
      date: "22/12/2026",
      title: "Quotas Marché ELO, Répartition Pool & Auto-Publication Eldorado",
      items: [
        "Quotas Marché sur 5 tranches ELO (2000–2099 à 1,98 $, 2100–2199 à 2,48 $, 2200–2299 à 2,98 $, 2300–2399 à 3,98 $, 2400+ à 5,98 $) avec quotas éditables (défaut 10) dans l'onglet Autopilot et la page Vente.",
        "Répartition intelligente du Pool qui oriente automatiquement chaque compte disponible vers les tranches en déficit.",
        "Vérification mail automatique (~60s après objectif atteint) avant publication automatique via l'API Eldorado au prix conseillé de la tranche, avec bouton « Tester le mail » sur la page Vente.",
        "Support natif Outlook REST API v2 pour éviter les faux blocages IMAP (« User is authenticated but not connected ») lors de la vérification mail et de la lecture de codes.",
        "Exclusion / retrait automatique des comptes bannis des annonces en vente et mise à jour immédiate des quotas.",
      ],
    },
    {
      version: "2.1.1",
      date: "22/12/2026",
      title: "Fix synchro ventes Eldorado (doublons ELO & offer_id)",
      items: [
        "Rapprochement des offres Active Eldorado via /secret-details avec récupération automatique des offer_id manquants.",
        "Correction de la synchro des ventes quand plusieurs comptes partagent le même ELO Blitz (même titre) : attribution 1-à-1 des commandes non réclamées sans jamais basculer une offre encore Active.",
        "Pagination par curseur sur l'endpoint des commandes vendeur Eldorado (jusqu'à 500 commandes) et exclusion des comptes bannis sans commande.",
      ],
    },
    {
      version: "2.1.0",
      date: "21/12/2026",
      title: "V2.1 — Audit visuel Spartan Obsidian & Optimisation console",
      items: [
        "Correction du champ de recherche de la réserve (#resSearchInput) qui apparaissait en fond blanc.",
        "Vue Autopilot repensée pour garder les boutons principaux (Lancer Autopilot, Lancer Pool, Tout stopper) visibles dès l'ouverture en 1280×780.",
        "Journal Autopilot incrémental (append-only via DocumentFragment) et déduplication du bandeau des bots actifs.",
        "Refonte complète du CSS de la page Vente Eldorado aux couleurs Spartan Obsidian & Cramoisi.",
        "Breakpoints améliorés (passage en 1 colonne propre sous 1040px), icônes SVG homogènes, color-scheme sombre natif et tabular-nums sur tous les compteurs.",
      ],
    },
    {
      version: "2.0.0",
      date: "21/12/2026",
      title: "Version V2 — Spartan Edition & Optimisations Performance",
      items: [
        "Nouveau logo Spartan Knight haute définition (icône fenêtre, barre des tâches et sidebar) avec thème OLED Obsidienne & Cramoisi.",
        "Démarrage allégé : les moteurs d'analyse manuelle (Maia / Stockfish ref) ne sont chargés qu'au clic sur l'analyse manuelle (~600 Mo RAM économisés au repos).",
        "Rendu chirurgical de la liste des comptes et du sélecteur Pool (zéro reconstruction DOM inutile lors des mises à jour).",
        "Sauvegarde de configuration asynchrone et regroupée (debounce 300 ms) avec flush propre à la fermeture.",
        "Breakpoints responsives (1120px, 900px, 720px) pour un affichage net en demi-écran ou petit écran.",
      ],
    },
    {
      version: "1.0.27",
      date: "20/12/2026",
      title: "Ouverture manuelle « Ouvrir [Compte] » isolée du Pool",
      items: [
        "Correction : le bouton « Ouvrir [NomDuCompte] » en haut à droite ouvre toujours Chrome en fenêtre visible sans jamais auto-fermer la fenêtre ni déclencher le Pool / Autopilot.",
        "La reprise automatique dans le Pool après vérif manuelle ne se déclenche plus que si une session Pool est déjà active.",
      ],
    },
    {
      version: "1.0.26",
      date: "20/12/2026",
      title: "Fix publication Eldorado API, arrêt objectif ELO & ELO Vente",
      items: [
        "Correction publication Eldorado API (erreur 400 « Multi factor authentication field Login is required ») : mfaDetails vide n'est plus envoyé pour la livraison instantanée sans 2FA.",
        "Correction détection objectif ELO : le cache lent (10-15 min) de l'API publique Chess.com n'écrase plus l'ELO réel lu en direct sur la partie, empêchant les boucles au-delà de 2000 ELO.",
        "Actualisation forcée des badges/ELO Chess.com à l'ouverture de la page Vente.",
      ],
    },
    {
      version: "1.0.25",
      date: "20/12/2026",
      title: "Pré-remplissage fiable du mot de passe sur /login",
      items: [
        "Correction du pré-remplissage sur la page /login de Chess.com (qui contient deux formulaires #login-password et #password) : tous les champs visibles/cachés sont désormais remplis et re-vérifiés après hydratation Vue.",
      ],
    },
    {
      version: "1.0.24",
      date: "20/12/2026",
      title: "Compteur Bots actifs exact même après dépassement ELO en partie",
      items: [
        "Correction du compteur « Bots actifs / File » (ex. 1/4 au lieu de 2/4) : tout compte en cours d'exécution reste compté comme actif même s'il dépasse l'objectif ELO en milieu de partie ou n'est pas dans la file.",
      ],
    },
    {
      version: "1.0.23",
      date: "20/12/2026",
      title: "Fermeture auto Chrome + reprise pool après vérif manuelle",
      items: [
        "Dès que la connexion manuelle dans Chrome est validée sur un compte en erreur / déconnecté, le logiciel sauvegarde les cookies, ferme automatiquement la fenêtre Chrome, réinitialise l'erreur et remet/relance le compte dans la file.",
      ],
    },
    {
      version: "1.0.22",
      date: "20/12/2026",
      title: "Pré-remplissage auto e-mail + mot de passe à l'ouverture Chrome",
      items: [
        "Lors de l'ouverture d'un profil déconnecté (bouton Connexion Chrome, ↗ ou alerte /login_check), l'e-mail et le mot de passe du coffre/réserve sont automatiquement pré-remplis sur /login et /login_and_go (sans toucher à Cloudflare : il suffit de cliquer la case et Se connecter).",
      ],
    },
    {
      version: "1.0.21",
      date: "20/12/2026",
      title: "Bannière cliquable persistante pour vérif /login_check",
      items: [
        "Ajout d'une bannière persistante dans l'onglet Autopilot listant les comptes en attente de vérif manuelle (/login_check) avec bouton 1 clic pour ouvrir Chrome (sans être écrasée par la rotation de la file).",
        "Clic sur la notification tray Windows ouvre directement le profil concerné.",
      ],
    },
    {
      version: "1.0.20",
      date: "20/12/2026",
      title: "Arrêt instantané sur /login_check + alerte sonore cliquable",
      items: [
        "Détection immédiate de /login_check et des messages Cloudflare (« Vérification de sécurité en cours », « Vérifiez que vous êtes humain ») dès la 1re tentative de reconnexion (plus de boucle 1/3 → 3/3).",
        "Alerte sonore + notification cliquable pour ouvrir en 1 clic le profil concerné en fenêtre visible et valider manuellement.",
      ],
    },
    {
      version: "1.0.19",
      date: "20/12/2026",
      title: "Barre de recherche dans l'historique de la réserve",
      items: [
        "Ajout d'une barre de recherche instantanée dans la fenêtre Créateur Auto & Réserve pour retrouver un compte par pseudo (@...), adresse e-mail ou #numéro.",
      ],
    },
    {
      version: "1.0.18",
      date: "20/12/2026",
      title: "Optimisation CPU & RAM multi-comptes (sans perte de niveau)",
      items: [
        "Moteur unique en Autopilot : suppression du 2e processus Stockfish (ref_sf) redondant en mode result_based_strength sans menace, divisant par 2 les processus et la RAM Stockfish sans changer le choix des coups.",
        "MultiPV ciblé (<=3) pour l'analyse auxiliaire en Autopilot (~7x moins de CPU Stockfish pendant eng.analyse, eng.play conservé intact à 100%).",
        "Répartition équilibrée des threads/Hash dès le 1er compte quand la file pool est active.",
        "Déduplication des écritures SQLite réserve, throttling des états UI et suppression des reconstructions répétées des 85+ cartes/chips DOM à chaque coup.",
        "Polling adaptatif sur le tour adverse (0.45s Blitz / 0.65s Rapid au-dessus de 18s de pendule) et pause des animations CSS lorsque la fenêtre est masquée.",
      ],
    },
    {
      version: "1.0.17",
      date: "19/12/2026",
      title: "Hygiène stricte des processus Stockfish & headless allégé",
      items: [
        "Hygiène Stockfish par worker : chaque instance StockfishManager mémorise son propre PID et garantit la fermeture de son seul processus à la fin du compte (même si quit() échoue), sans jamais toucher aux moteurs des autres comptes actifs.",
        "Chrome headless allégé prudemment : ajout de flags Chromium standards sans impact sur le rendu ni le comportement de page (--disable-extensions, --disable-default-apps, --disable-sync, --no-pings, --disable-component-update).",
      ],
    },
    {
      version: "1.0.16",
      date: "19/12/2026",
      title: "Limite de parties fiable, arrêt pool doux et rotation auto",
      items: [
        "Correction : la limite de parties par session (max_games), l'objectif ELO et l'arrêt après partie sont maintenant vérifiés aussi dans la branche de fin directe (snap.game_result).",
        "Arrêt pool doux : « Tout stopper » laisse chaque compte en partie finir sa partie avant de couper (un 2e clic « Forcer arrêt » coupe immédiatement).",
        "Rotation pool sur arrêt manuel : couper un seul compte pendant une pool active libère et remplace automatiquement le slot par le compte éligible suivant.",
      ],
    },
    {
      version: "1.0.15",
      date: "2026-12-18",
      items: [
        "Verrou d'instance unique Windows : empêche d'ouvrir 2 copies du logiciel qui jouaient les mêmes comptes en double (cause des défaites, rotations cassées, bans et crashs RAM).",
        "Meilleur partage CPU/RAM en multi-compte (Hash plafonné à 64 Mo et threads limités par moteur) pour éviter le lag.",
      ],
    },
    {
      version: "1.0.14",
      date: "2026-12-18",
      items: [
        "Tarification automatique progressive selon l'ELO sur l'onglet Vente : 2$ entre 2000–2050 ELO, montée logique jusqu'à 8$ à 2400 ELO (et au-delà).",
        "Le bouton « Auto-générer depuis ELO » met aussi à jour le prix automatiquement.",
      ],
    },
    {
      version: "1.0.13",
      date: "2026-12-18",
      items: [
        "Fermeture automatique de la fenêtre Chrome (avec sauvegarde des cookies) dès la fin de création d'un compte, même sans lancer l'Autopilot.",
      ],
    },
    {
      version: "1.0.12",
      date: "2026-12-18",
      items: [
        "Badge de version cliquable : affiche l'historique des mises à jour dans une fenêtre dédiée.",
      ],
    },
    {
      version: "1.0.11",
      date: "2026-12-18",
      items: [
        "Affichage immédiat des badges Elo dès le démarrage depuis le cache local (email_reserve.db).",
        "Mises à jour des badges Elo au fil de l'eau (toutes les ~0.8s) sans effacer le dernier Elo en cas de timeout.",
      ],
    },
    {
      version: "1.0.10",
      date: "2026-12-18",
      items: [
        "Suppression / mise en pause automatique des annonces Eldorado actives lorsqu'un compte en vente est détecté banni.",
        "Correspondance exacte via identifiant d'offre ou secret-details (aucune suppression par erreur d'un titre identique).",
      ],
    },
    {
      version: "1.0.9",
      date: "2026-12-18",
      items: [
        "Correction OAuth Eldorado (utilisation de www.eldorado.gg pour éviter la redirection 301 → 405).",
        "Lecture correcte du format réel des commandes Eldorado (order.state et orderOfferDetails.offerTitle).",
      ],
    },
    {
      version: "1.0.8",
      date: "2026-12-18",
      items: [
        "Pastilles « En vente » et « Vendu » toujours visibles sur les cartes de la barre latérale (sans troncature).",
        "Ajout du statut de vente dans le badge du haut et le sélecteur de profil Autopilot.",
      ],
    },
    {
      version: "1.0.7",
      date: "2026-12-17",
      items: [
        "Détection de bannissement renforcée via fallback /member/<pseudo> quand l'API publique retarde sur 'basic'.",
        "Vérification post-partie, garde d'intégrité d'ouverture, rotation des ouvertures et timing blitz bimodal.",
      ],
    },
    {
      version: "1.0.6",
      date: "2026-12-17",
      items: [
        "Inscription anti-boucle, liaison /onboarding, filtrage des pseudos génériques (@Opponent) et visibilité complète de la réserve.",
        "Blocage des coups fantômes sur parties terminées ou échiquier décoratif du lobby.",
      ],
    },
    {
      version: "1.0.5",
      date: "2026-12-17",
      items: [
        "Mise à jour automatique GitHub, vérification des tokens mail et sélection niveau « Je joue en tournoi ».",
        "Modèle d'annonce Blitz → Bullet → Rapid et reconnexion automatique.",
      ],
    },
    {
      version: "1.0.4",
      date: "2026-12-17",
      items: [
        "Mise en page Autopilot pleine hauteur et badges de statut de vente en direct dans la barre latérale.",
      ],
    },
    {
      version: "1.0.3",
      date: "2026-12-17",
      items: [
        "Refonte visuelle OLED, gestionnaire de comptes latéral 1-clic et création assistée Chess.com.",
      ],
    },
    {
      version: "1.0.2",
      date: "2026-12-17",
      items: [
        "Réserve d'e-mails SQLite modulaire, verrou atomique anti-doublon et export Eldorado.",
      ],
    },
    {
      version: "1.0.1",
      date: "2026-12-16",
      items: [
        "Portail d'accès et configuration de dépôt neutre.",
      ],
    },
    {
      version: "1.0.0",
      date: "2026-12-16",
      items: [
        "Première version publique de Chess Assistant Pro.",
      ],
    },
  ];

  function openChangelogModal() {
    const modal = $("changelogModal");
    const list = $("changelogList");
    const tag = $("changelogVerTag");
    if (!modal || !list) return;
    const curVer = String(($("appVerBadge") && $("appVerBadge").textContent) || "v1.0.12").replace(/^v/i, "").trim();
    if (tag) tag.textContent = `v${curVer}`;
    list.innerHTML = "";
    APP_CHANGELOG.forEach((entry) => {
      const card = document.createElement("div");
      card.className = `changelog-entry${entry.version === curVer ? " current" : ""}`;
      const head = document.createElement("div");
      head.className = "changelog-entry-head";
      const ver = document.createElement("span");
      ver.className = "changelog-entry-ver";
      ver.textContent = `v${entry.version}${entry.version === curVer ? " · actuelle" : ""}`;
      const dt = document.createElement("span");
      dt.className = "changelog-entry-date";
      dt.textContent = entry.date;
      head.append(ver, dt);
      const ul = document.createElement("ul");
      ul.className = "changelog-entry-items";
      entry.items.forEach((txt) => {
        const li = document.createElement("li");
        li.textContent = txt;
        ul.appendChild(li);
      });
      card.append(head, ul);
      list.appendChild(card);
    });
    modal.classList.remove("hidden");
  }

  function closeChangelogModal() {
    if ($("changelogModal")) $("changelogModal").classList.add("hidden");
  }

  if ($("appVerBadge")) {
    $("appVerBadge").addEventListener("click", openChangelogModal);
  }
  if ($("btnCloseChangelogModal")) {
    $("btnCloseChangelogModal").addEventListener("click", closeChangelogModal);
  }
  if ($("changelogModal")) {
    $("changelogModal").addEventListener("click", (e) => {
      if (e.target === $("changelogModal")) closeChangelogModal();
    });
  }
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && $("changelogModal") && !$("changelogModal").classList.contains("hidden")) {
      closeChangelogModal();
    }
  });

  let restartArmed = false;
  let restartTimer = null;
  $("btnRestartApp").addEventListener("click", () => {
    const btn = $("btnRestartApp");
    if (!restartArmed) {
      restartArmed = true;
      btn.textContent = "Confirmer ?";
      btn.classList.add("confirming");
      clearTimeout(restartTimer);
      restartTimer = setTimeout(() => {
        restartArmed = false;
        btn.textContent = "Redémarrer";
        btn.classList.remove("confirming");
      }, 3000);
    } else {
      clearTimeout(restartTimer);
      btn.textContent = "Redémarrage...";
      if (bridge) bridge.restart_app();
    }
  });

  // Autopilot controls
  if ($("apProfileSelect")) {
    $("apProfileSelect").addEventListener("change", (e) => {
      const pid = e.target.value;
      currentState.autopilot_profile_id = pid;
      currentState.active_browser_profile = pid;
      renderBrowserProfiles();
      if (bridge && bridge.select_browser_profile) bridge.select_browser_profile(pid);
      pushConfig();
      renderApAccountStrip();
      _renderApLogList(pid);
      renderAutopilotState(apStatesByProfile[pid] || { profile_id: pid, running: false, phase: "idle", status: "Inactif", wins: 0, draws: 0, losses: 0, games_played: 0, max_games: currentState.autopilot_max_games || 15, target_elo: currentState.autopilot_target_elo || 2000 });
    });
  }
  document.querySelectorAll("#apTcGrid .ap-tc-btn").forEach((b) => {
    b.addEventListener("click", () => {
      document.querySelectorAll("#apTcGrid .ap-tc-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      currentState.autopilot_time_control = b.dataset.tc;
      pushConfig();
    });
  });
  if ($("apTargetEloInput")) {
    $("apTargetEloInput").addEventListener("change", (e) => {
      const v = Math.max(600, Math.min(3000, Number(e.target.value) || 2000));
      currentState.autopilot_target_elo = v;
      e.target.value = String(v);
      const wasSmart = currentState.autopilot_smart_quota_allocation !== false;
      if (wasSmart) {
        currentState.autopilot_smart_quota_allocation = false;
        if ($("chkApSmartQuotas")) $("chkApSmartQuotas").checked = false;
      }
      updateTargetEloModeBadge();
      if ($("apEloGoalSub")) $("apEloGoalSub").textContent = `Objectif : ${v} ELO`;
      pushConfig();
      showToast(
        wasSmart
          ? `Objectif ELO manuel appliqué en direct : ${v} ELO (répartition auto désactivée).`
          : `Objectif ELO appliqué en direct : ${v} ELO.`,
        "info"
      );
    });
  }
  if ($("apMaxGamesInput")) {
    $("apMaxGamesInput").addEventListener("change", (e) => {
      const v = Math.max(1, Math.min(100, Number(e.target.value) || 15));
      currentState.autopilot_max_games = v;
      e.target.value = String(v);
      pushConfig();
      showToast(`Max parties appliqué en direct : ${v}.`, "info");
    });
  }
  if ($("apMaxConcurrentInput")) {
    $("apMaxConcurrentInput").addEventListener("change", (e) => {
      const v = Math.max(0, Math.min(64, Number(e.target.value || 0)));
      currentState.autopilot_max_concurrent = v;
      e.target.value = String(v);
      pushConfig();
      renderPoolSummary();
      showToast(v === 0 ? "Simultanés en direct : illimité." : `Simultanés appliqué en direct : ${v}.`, "info");
    });
  }
  if ($("apMaxReloginInput")) {
    $("apMaxReloginInput").addEventListener("change", (e) => {
      const v = Math.max(0, Math.min(10, Number(e.target.value ?? 3)));
      currentState.autopilot_max_relogin_attempts = v;
      e.target.value = String(v);
      pushConfig();
    });
  }
  document.querySelectorAll("#apWinrateSeg .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      document.querySelectorAll("#apWinrateSeg .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      currentState.autopilot_target_winrate = Number(b.dataset.winrate || 100);
      pushConfig();
    });
  });
  document.querySelectorAll("#apHeadlessSeg .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      document.querySelectorAll("#apHeadlessSeg .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      currentState.autopilot_headless = b.dataset.headless === "true";
      pushConfig();
    });
  });
  document.querySelectorAll("#apPresetSeg .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      document.querySelectorAll("#apPresetSeg .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      currentState.autopilot_stealth_preset = b.dataset.preset;
      pushConfig();
    });
  });
  function _selectPoolProfilesByPredicate(predicate) {
    const profiles = Array.isArray(currentState.browser_profiles) ? currentState.browser_profiles : [];
    const excluded = [];
    let selectedCount = 0;
    profiles.forEach((p) => {
      const pid = p.id || "default";
      if (!pid || pid === "default") return;
      const pst = apStatesByProfile[pid] || null;
      if (predicate(p, pst)) {
        selectedCount += 1;
      } else {
        excluded.push(pid);
      }
    });
    currentState.autopilot_pool_excluded = excluded;
    renderPoolAccountPicker();
    pushConfig();
    return selectedCount;
  }
  if ($("btnApPoolAll")) {
    $("btnApPoolAll").addEventListener("click", () => {
      currentState.autopilot_pool_excluded = [];
      renderPoolAccountPicker();
      pushConfig();
    });
  }
  if ($("btnApPoolReady")) {
    $("btnApPoolReady").addEventListener("click", () => {
      const n = _selectPoolProfilesByPredicate((p, pst) => _isProfileReadyStatus(p, pst));
      showToast(`${n} compte(s) Prêts sélectionnés dans le pool.`, n > 0 ? "ok" : "warn");
    });
  }
  if ($("btnApPoolFilter")) {
    $("btnApPoolFilter").addEventListener("click", () => {
      const n = _selectPoolProfilesByPredicate((p, pst) => _profileMatchesFilter(p, pst));
      showToast(`${n} compte(s) du filtre actifs sélectionnés dans le pool.`, n > 0 ? "ok" : "warn");
    });
  }
  if ($("btnApPoolNone")) {
    $("btnApPoolNone").addEventListener("click", () => {
      _selectPoolProfilesByPredicate(() => false);
    });
  }
  if ($("chkApQueue")) {
    $("chkApQueue").addEventListener("change", () => {
      currentState.autopilot_queue_enabled = $("chkApQueue").checked;
      pushConfig();
      showToast(
        currentState.autopilot_queue_enabled
          ? "File d'attente activée : enchaînement automatique entre comptes."
          : "File d'attente désactivée.",
        "info"
      );
    });
  }
  if ($("chkApSmartQuotas")) {
    $("chkApSmartQuotas").addEventListener("change", () => {
      currentState.autopilot_smart_quota_allocation = $("chkApSmartQuotas").checked;
      if ($("apSmartMaxEloRow")) {
        $("apSmartMaxEloRow").classList.toggle("hidden", !currentState.autopilot_smart_quota_allocation);
      }
      updateTargetEloModeBadge();
      pushConfig();
      const maxElo = Number(currentState.autopilot_smart_quota_max_elo || 2200);
      showToast(
        currentState.autopilot_smart_quota_allocation
          ? `Répartition intelligente par quotas activée en direct (2000 → ${maxElo}).`
          : `Objectif ELO manuel activé en direct (${currentState.autopilot_target_elo || 2000} ELO).`,
        "info"
      );
    });
  }
  document.querySelectorAll("#apSmartMaxEloSeg .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      const cap = Math.max(2000, Math.min(2400, Number(b.dataset.maxelo || 2200)));
      currentState.autopilot_smart_quota_max_elo = cap;
      document.querySelectorAll("#apSmartMaxEloSeg .seg-btn").forEach((x) => {
        x.classList.toggle("active", Number(x.dataset.maxelo || 2200) === cap);
      });
      if ($("chkApSmartQuotas") && !$("chkApSmartQuotas").checked) {
        $("chkApSmartQuotas").checked = true;
        currentState.autopilot_smart_quota_allocation = true;
        if ($("apSmartMaxEloRow")) $("apSmartMaxEloRow").classList.remove("hidden");
      }
      updateTargetEloModeBadge();
      pushConfig();
      showToast(`Répartition auto plafonnée en direct à ${cap} ELO (2000 → ${cap}).`, "info");
    });
  });
  if ($("chkApAutoPublish")) {
    $("chkApAutoPublish").addEventListener("change", () => {
      currentState.autopilot_auto_publish_on_goal = $("chkApAutoPublish").checked;
      pushConfig();
      showToast(
        currentState.autopilot_auto_publish_on_goal
          ? "Vérif rang + mail & mise en vente auto (~60s) activée."
          : "Mise en vente automatique désactivée.",
        "info"
      );
    });
  }
  if ($("chkApG2gReserve")) {
    $("chkApG2gReserve").addEventListener("change", () => {
      currentState.autopilot_g2g_reserve_enabled = $("chkApG2gReserve").checked;
      pushConfig();
      const pct = Number(currentState.autopilot_g2g_reserve_pct ?? 20);
      showToast(
        currentState.autopilot_g2g_reserve_enabled
          ? `Répartition auto activée : ${100 - pct}% Eldorado / ${pct}% G2G (hors bans).`
          : "Répartition G2G désactivée : 100% iront sur Eldorado.",
        "info"
      );
    });
  }
  if ($("apG2gReservePct")) {
    $("apG2gReservePct").addEventListener("change", () => {
      const val = Math.max(0, Math.min(100, Number($("apG2gReservePct").value || 20)));
      $("apG2gReservePct").value = String(val);
      currentState.autopilot_g2g_reserve_pct = val;
      pushConfig();
      showToast(`Quota G2G mis à jour : ${100 - val}% Eldorado / ${val}% G2G par palier.`, "info");
    });
  }
  if ($("chkApSellOpeningLoss")) {
    $("chkApSellOpeningLoss").addEventListener("change", () => {
      currentState.autopilot_sell_on_opening_loss = $("chkApSellOpeningLoss").checked;
      pushConfig();
      showToast(
        currentState.autopilot_sell_on_opening_loss
          ? "Défaite Partie 1 → vente immédiate groupée 1200+/1300+ ($0.08) activée."
          : "Défaite Partie 1 → le compte continuera de monter vers les quotas 2000–2400.",
        "info"
      );
    });
  }
  if ($("chkGamingMode")) {
    $("chkGamingMode").addEventListener("change", () => {
      const enabled = !!$("chkGamingMode").checked;
      currentState.gaming_mode_enabled = enabled;
      if (bridge && bridge.toggle_gaming_mode) {
        bridge.toggle_gaming_mode(enabled);
      } else {
        pushConfig();
      }
      renderPoolSummary();
    });
  }
  if ($("btnSaveProxyPool")) {
    $("btnSaveProxyPool").addEventListener("click", () => {
      const lines = ($("apProxyPoolInput")?.value || "")
        .split(/\r?\n/)
        .map((s) => s.trim())
        .filter(Boolean);
      currentState.autopilot_proxy_pool = lines;
      currentState.autopilot_proxies_enabled = $("chkApProxiesEnabled") ? !!$("chkApProxiesEnabled").checked : currentState.autopilot_proxies_enabled !== false;
      if ($("apProxyCountBadge")) $("apProxyCountBadge").textContent = String(lines.length);
      if (bridge && bridge.save_proxy_settings) {
        bridge.save_proxy_settings(JSON.stringify({
          autopilot_proxy_pool: lines,
          autopilot_proxies_enabled: currentState.autopilot_proxies_enabled,
        }));
      } else {
        pushConfig();
      }
    });
  }
  if ($("chkApProxiesEnabled")) {
    $("chkApProxiesEnabled").addEventListener("change", () => {
      const enabled = !!$("chkApProxiesEnabled").checked;
      currentState.autopilot_proxies_enabled = enabled;
      const lines = ($("apProxyPoolInput")?.value || "")
        .split(/\r?\n/)
        .map((s) => s.trim())
        .filter(Boolean);
      currentState.autopilot_proxy_pool = lines.length ? lines : (Array.isArray(currentState.autopilot_proxy_pool) ? currentState.autopilot_proxy_pool : []);
      if (bridge && bridge.save_proxy_settings) {
        bridge.save_proxy_settings(JSON.stringify({
          autopilot_proxy_pool: currentState.autopilot_proxy_pool,
          autopilot_proxies_enabled: enabled,
        }));
      } else {
        pushConfig();
      }
    });
  }
  if ($("chkRefundAutoFill")) {
    $("chkRefundAutoFill").addEventListener("change", () => {
      currentState.auto_fill_refund_reserve = $("chkRefundAutoFill").checked;
      pushConfig();
      renderMarketQuotas();
      showToast(
        currentState.auto_fill_refund_reserve
          ? "Remplissage auto de la réserve refund activé (dès qu'un palier est complet)."
          : "Réserve refund désactivée — aucun compte ne sera mis en réserve.",
        "info"
      );
    });
  }
  if ($("refundPerTierInput")) {
    $("refundPerTierInput").addEventListener("change", () => {
      const val = Math.max(0, Math.min(20, Number($("refundPerTierInput").value || 0)));
      $("refundPerTierInput").value = String(val);
      currentState.refund_reserve_per_tier = val;
      pushConfig();
      renderMarketQuotas();
    });
  }
  if ($("btnFillRefundReserve")) {
    $("btnFillRefundReserve").addEventListener("click", () => {
      if (bridge && bridge.fill_refund_reserve_pool) {
        bridge.fill_refund_reserve_pool();
      }
    });
  }
  if ($("chkApCalibrateModes")) {
    $("chkApCalibrateModes").addEventListener("change", () => {
      currentState.autopilot_calibrate_bullet_rapid = $("chkApCalibrateModes").checked;
      pushConfig();
      showToast(
        currentState.autopilot_calibrate_bullet_rapid
          ? "Calibration auto post-Blitz (1 Bullet 2|1 + 1 Rapide 10m vitesse Blitz) activée."
          : "Calibration post-Blitz Bullet/Rapide désactivée.",
        "info"
      );
    });
  }
  if ($("btnRefreshSoldBadges")) {
    $("btnRefreshSoldBadges").addEventListener("click", () => {
      if (bridge && bridge.refresh_account_badges) {
        bridge.refresh_account_badges();
        showToast("Actualisation du suivi des comptes vendus...", "info");
      }
    });
  }
  if ($("btnSyncOrdersTop")) {
    $("btnSyncOrdersTop").addEventListener("click", () => {
      if (bridge && bridge.sync_eldorado_orders) {
        bridge.sync_eldorado_orders();
        showToast("Synchronisation des commandes Eldorado...", "info");
      }
    });
  }
  if ($("btnApToggle")) {
    $("btnApToggle").addEventListener("click", () => {
      pushConfig();
      if (bridge && bridge.toggle_autopilot) bridge.toggle_autopilot();
    });
  }
  if ($("btnApPoolStart")) {
    $("btnApPoolStart").addEventListener("click", () => {
      pushConfig();
      if (bridge && bridge.launch_autopilot_pool) bridge.launch_autopilot_pool();
    });
  }
  if ($("btnApPoolStop")) {
    $("btnApPoolStop").addEventListener("click", () => {
      if (bridge && bridge.stop_autopilot_pool) bridge.stop_autopilot_pool();
    });
  }
  if ($("btnRemoteStream")) {
    $("btnRemoteStream").addEventListener("click", () => {
      if (bridge && bridge.toggle_remote_stream) bridge.toggle_remote_stream();
    });
  }
  if ($("btnApCalib1500")) {
    $("btnApCalib1500").addEventListener("click", () => {
      const pid = currentState.autopilot_profile_id || currentState.active_browser_profile || "";
      const tc = currentState.autopilot_time_control || "";
      if (bridge && bridge.start_calibrate_1500) bridge.start_calibrate_1500(pid, tc);
    });
  }
  if ($("apStreamUrl")) {
    $("apStreamUrl").addEventListener("click", () => {
      $("apStreamUrl").select();
      if ($("apStreamUrl").value && navigator.clipboard) {
        navigator.clipboard.writeText($("apStreamUrl").value).catch(() => {});
        showToast("Lien mobile copié !", "ok");
      }
    });
  }
  if ($("btnApOpenLogin")) {
    $("btnApOpenLogin").addEventListener("click", () => {
      pushConfig();
      if (bridge && bridge.open_autopilot_login) {
        bridge.open_autopilot_login(currentState.autopilot_profile_id || currentState.active_browser_profile || "default");
      }
    });
  }

  // GPU accordion
  $("gpuToggle").addEventListener("click", () => {
    const sec = $("gpuSection");
    const isOpen = sec.classList.toggle("open");
    $("gpuToggle").setAttribute("aria-expanded", isOpen ? "true" : "false");
    $("gpuChevron").textContent = isOpen ? "Masquer" : "Afficher";
  });

  // Keyboard shortcuts (F8 Pause/Resume, Ctrl+E Export PGN, Alt+1/2/3/4 Tabs, Alt+-/= ELO step)
  document.addEventListener("keydown", (e) => {
    const tag = (e.target && e.target.tagName || "").toLowerCase();
    if (tag === "input" || tag === "textarea" || tag === "select") return;
    if (e.key === "F8") {
      e.preventDefault();
      if (bridge) bridge.toggle_scan();
    } else if (e.ctrlKey && e.key.toLowerCase() === "e") {
      e.preventDefault();
      if (bridge) bridge.export_pgn();
    } else if (e.altKey && e.key === "1") {
      e.preventDefault();
      $("tabBtnAnalysis").click();
    } else if (e.altKey && e.key === "2") {
      e.preventDefault();
      $("tabBtnGame").click();
    } else if (e.altKey && e.key === "3") {
      e.preventDefault();
      if ($("tabBtnAutopilot")) $("tabBtnAutopilot").click();
    } else if (e.altKey && e.key === "4") {
      e.preventDefault();
      if ($("tabBtnHistory")) $("tabBtnHistory").click();
    } else if (e.altKey && (e.key === "-" || e.key === "_" || e.key === "=" || e.key === "+")) {
      e.preventDefault();
      const step = (e.key === "-" || e.key === "_") ? -50 : 50;
      const base = currentState.mode === "elo_1500" ? 1500 : (currentState.mode === "elo_2000" ? 2000 : currentState.custom_elo);
      currentState.mode = "elo_custom";
      currentState.custom_elo = Math.max(800, Math.min(3150, base + step));
      updateModeUI();
      pushConfig();
      showToast(`Cible réglée sur ${currentState.custom_elo} ELO`, "info");
    }
  });

  const syncDocVisibility = () => {
    document.body.classList.toggle("app-hidden", !!document.hidden);
  };
  document.addEventListener("visibilitychange", syncDocVisibility);
  window.addEventListener("blur", () => {
    if (document.hidden) syncDocVisibility();
  });
  syncDocVisibility();

  // Connect QWebChannel
  if (typeof qt !== "undefined" && qt.webChannelTransport) {
    new QWebChannel(qt.webChannelTransport, (channel) => {
      bridge = channel.objects.bridge;
      bridge.stateChanged.connect(handleBackendEvent);
      bridge.request_init();
    });
  }
});
