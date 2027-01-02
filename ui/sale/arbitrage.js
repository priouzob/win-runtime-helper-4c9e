/* Chess Assistant Pro — Sniper Eldorado (ui/sale/arbitrage.js) */
function readSaleToken() {
  const fromUrl = new URLSearchParams(location.search).get('token') || '';
  const fromWin = (typeof window.__SALE_TOKEN__ === 'string' ? window.__SALE_TOKEN__ : '');
  let stored = '';
  try { stored = sessionStorage.getItem('sale_ui_token') || ''; } catch {}
  const tok = fromUrl || fromWin || stored;
  if (tok) {
    try { sessionStorage.setItem('sale_ui_token', tok); } catch {}
  }
  return tok;
}
const TOKEN = readSaleToken();
let arbState = null;
let lastAlertCount = 0;
let pollTimer = null;
let alertLiveOnly = true;

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s == null ? '' : s)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
const fmtUsd = (n) => '$' + Number(n || 0).toFixed(2);

function fmtAgo(iso) {
  if (!iso) return '—';
  const t = new Date(iso).getTime();
  if (!Number.isFinite(t)) return iso;
  const sec = Math.max(0, Math.round((Date.now() - t) / 1000));
  if (sec < 60) return `il y a ${sec}s`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `il y a ${min} min`;
  const h = Math.floor(min / 60);
  const m = min % 60;
  return `il y a ${h}h${String(m).padStart(2, '0')}`;
}

function fmtCountdown(targetEpoch) {
  if (!targetEpoch) return '';
  const diff = Math.max(0, Math.round(targetEpoch - Date.now() / 1000));
  const m = Math.floor(diff / 60);
  const s = diff % 60;
  return `${m}m ${String(s).padStart(2, '0')}s`;
}

function toast(msg) {
  const el = $('toast');
  if (!el) return;
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(el._tm);
  el._tm = setTimeout(() => { el.style.display = 'none'; }, 3500);
}

function playAlertChime() {
  if (!arbState?.config?.sound_alerts) return;
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = 'sine';
    osc.frequency.setValueAtTime(660, ctx.currentTime);
    osc.frequency.exponentialRampToValueAtTime(880, ctx.currentTime + 0.14);
    gain.gain.setValueAtTime(0.08, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.35);
    osc.connect(gain); gain.connect(ctx.destination);
    osc.start(); osc.stop(ctx.currentTime + 0.36);
  } catch {}
}

async function api(path, body = null) {
  const opts = { headers: { 'X-Sale-Token': TOKEN } };
  if (body !== null) {
    opts.method = 'POST';
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  const r = await fetch(path + (path.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(TOKEN), opts);
  return await r.json();
}

function wirePageNav() {
  if ($('navPageChess')) $('navPageChess').href = '/?token=' + encodeURIComponent(TOKEN);
  if ($('navPageArbitrage')) $('navPageArbitrage').href = '/arbitrage?token=' + encodeURIComponent(TOKEN);
}

function switchTab(tab) {
  const map = {
    alerts: ['tabAlerts', 'paneAlerts'],
    chess: ['tabChess', 'paneChess'],
    markets: ['tabMarkets', 'paneMarkets'],
    inventory: ['tabInventory', 'paneInventory'],
    tools: ['tabTools', 'paneTools'],
    settings: ['tabSettings', 'paneSettings'],
  };
  for (const [k, [btnId, paneId]] of Object.entries(map)) {
    const on = k === tab;
    $(btnId).classList.toggle('active', on);
    $(btnId).setAttribute('aria-selected', String(on));
    $(paneId).hidden = !on;
  }
}

function renderScannerPill() {
  if (!arbState) return;
  const sc = $('pillScanner');
  if (arbState.scanning) {
    sc.className = 'pill warn';
    sc.innerHTML = `<span class="live-dot pulse"></span> Scan en cours · ${esc(arbState.scan_progress_pct || 0)}%`;
  } else if (arbState.running) {
    sc.className = 'pill ok';
    const cd = fmtCountdown(arbState.next_scan_at);
    sc.innerHTML = `<span class="live-dot"></span> Auto (${arbState.config?.scan_interval_sec || 180}s)${cd ? ` · dans ${cd}` : ''}`;
  } else {
    sc.className = 'pill';
    sc.textContent = 'Scanner : arrêté';
  }
  const pw = $('scanProgressWrap');
  if (pw) {
    pw.hidden = !arbState.scanning;
    if (arbState.scanning) {
      $('scanProgressText').textContent = arbState.scan_phase || 'Scan des marchés…';
      $('scanProgressPct').textContent = `${arbState.scan_progress_pct || 0}%`;
      $('scanProgressFill').style.width = `${Math.max(4, arbState.scan_progress_pct || 0)}%`;
    }
  }
  $('lastScanLabel').textContent = arbState.last_scan_at
    ? `Dernier scan : ${fmtAgo(arbState.last_scan_at)} (${((arbState.last_scan_duration_ms || 0) / 1000).toFixed(1)}s)`
    : 'Aucun scan lancé';
}

function renderHealth() {
  const h = arbState.source_health || {};
  const setPill = (id, name, st) => {
    const el = $(id);
    if (!el) return;
    if (!st || !Object.keys(st).length) {
      el.className = 'src-pill';
      el.textContent = `${name} : en attente`;
      return;
    }
    if (st.ok) {
      el.className = 'src-pill ok';
      el.textContent = `${name} : ${st.fetched || 0} offres`;
    } else {
      el.className = 'src-pill warn';
      el.textContent = `${name} : ${st.last_error || 'indispo'}`;
    }
  };
  setPill('srcEl', 'Eldorado', h.eldorado);
  setPill('srcFp', 'FunPay', h.funpay);
  setPill('srcG2g', 'G2G', h.g2g);
  $('fxReadout').textContent = Number(arbState.config?.eur_to_usd || 1.08).toFixed(4);
  const fxPill = $('fxPill');
  if (fxPill) {
    const fxTs = arbState.config?.fx_updated_at || '';
    const staleFx = !fxTs || (Date.now() - new Date(fxTs).getTime()) > 24 * 3600 * 1000;
    fxPill.title = fxTs ? `Taux mis à jour ${fmtAgo(fxTs)}` : 'Taux par défaut — clique sur Actualiser EUR→USD dans Frais & Sécurité';
    fxPill.style.borderColor = staleFx ? 'rgba(255, 159, 10, 0.38)' : '';
  }

  const ts = arbState.eldorado_token_status || {};
  const apiEl = $('pillApi');
  if (ts.has_credentials) {
    apiEl.className = 'pill ok';
    apiEl.textContent = 'API Eldorado : connectée';
  } else {
    apiEl.className = 'pill warn';
    apiEl.textContent = 'API Eldorado : non configurée';
  }
  $('btnToggleAuto').textContent = arbState.running ? 'Arrêter auto' : 'Démarrer auto';
  $('btnScanNow').disabled = Boolean(arbState.scanning);
  renderScannerPill();
}

function renderKpis() {
  const alerts = arbState.alerts || [];
  const liveAlerts = alerts.filter((a) => a.is_live !== false);
  const inv = arbState.inventory || [];
  const listed = inv.filter((x) => x.status === 'listed').length;
  $('kpiAlerts').textContent = String(liveAlerts.length);
  $('badgeAlerts').textContent = String(liveAlerts.length);
  const best = liveAlerts.reduce((acc, a) => ((a.expected_profit_usd || a.economics?.net_profit_usd || 0) > (acc?.expected_profit_usd || acc?.economics?.net_profit_usd || -1e9) ? a : acc), null);
  $('kpiBestProfit').textContent = best ? '+' + fmtUsd(best.expected_profit_usd || best.economics.net_profit_usd) : '$0.00';
  $('kpiBestLabel').textContent = best ? `${best.sku_label} · score ${best.opportunity_score || '—'} · ROI ${best.economics.roi_pct}%` : '—';
  const enabledCount = (arbState.watchlist || []).filter((x) => x.enabled).length;
  $('kpiSkus').textContent = `${enabledCount} / ${(arbState.watchlist || []).length}`;
  $('kpiInventory').textContent = String(inv.length);
  $('kpiInventorySub').textContent = `${listed} en vente sur Eldorado`;
  const chDeals = arbState.chess_intel?.deals?.length || 0;
  if ($('badgeChess')) $('badgeChess').textContent = String(chDeals);
}

function setAlertLiveFilter(liveOnly) {
  alertLiveOnly = Boolean(liveOnly);
  if ($('alFiltLive')) $('alFiltLive').classList.toggle('active', alertLiveOnly);
  if ($('alFiltAll')) $('alFiltAll').classList.toggle('active', !alertLiveOnly);
  renderAlerts();
}

function renderAlerts() {
  const host = $('alertsList');
  const allAlerts = arbState.alerts || [];
  const srcFilter = $('alFiltSrc')?.value || 'all';
  const sortMode = $('alSort')?.value || 'profit';
  const staleCount = allAlerts.filter((a) => a.is_live === false).length;

  let alerts = allAlerts.filter((a) => {
    if (alertLiveOnly && a.is_live === false) return false;
    if (srcFilter !== 'all' && String(a.source || '').toLowerCase() !== srcFilter) return false;
    return true;
  });
  alerts.sort((a, b) => {
    if (Boolean(a.is_live !== false) !== Boolean(b.is_live !== false)) return (a.is_live === false) ? 1 : -1;
    if (sortMode === 'roi') return Number(b.economics?.roi_pct || 0) - Number(a.economics?.roi_pct || 0);
    if (sortMode === 'recent') return String(b.last_seen_at || b.ts || '').localeCompare(String(a.last_seen_at || a.ts || ''));
    if (sortMode === 'profit') return Number(b.economics?.net_profit_usd || 0) - Number(a.economics?.net_profit_usd || 0);
    return Number(b.expected_profit_usd || b.opportunity_score || 0) - Number(a.expected_profit_usd || a.opportunity_score || 0);
  });

  if (!alerts.length) {
    if (alertLiveOnly && staleCount > 0) {
      host.innerHTML = `<div class="empty">Aucune alerte <strong>en ligne</strong> ne dépasse actuellement les seuils après frais et filtre pureté.<br/><button class="btn btn-sm btn-ghost" type="button" style="margin-top:10px;" onclick="setAlertLiveFilter(false)">Afficher les ${staleCount} alerte(s) archivée(s)</button></div>`;
    } else {
      host.innerHTML = '<div class="empty">Aucune alerte rentable pour le moment. Clique sur <strong>Scanner maintenant</strong> ou ajuste tes seuils dans <strong>Frais &amp; Sécurité</strong>.</div>';
    }
    return;
  }
  host.innerHTML = alerts.map((a) => {
    const e = a.economics || {};
    const isLive = a.is_live !== false;
    const liveBadge = isLive
      ? `<span class="badge ok"><span class="live-dot"></span> En ligne</span>`
      : `<span class="badge warn"><span class="live-dot off"></span> Disparue / prix changé</span>`;
    const dlvBadge = a.source_instant
      ? '<span class="badge ok">⚡ Instant</span>'
      : '<span class="badge warn">⏱ Manuel</span>';
    const purityBadge = a.purity === 'bundle'
      ? '<span class="badge warn">⚠ Combo perso/arme</span>'
      : (a.purity === 'pure' ? '<span class="badge ok">Pure</span>' : '');
    const confBadge = a.match_confidence
      ? `<span class="badge ${a.match_confidence === 'Haute' ? 'ok' : (a.match_confidence === 'Moyenne' ? 'blue' : 'warn')}">Confiance : ${esc(a.match_confidence)}</span>`
      : '';
    const dropBadge = (Number(a.price_delta_usd || 0) < -0.01)
      ? `<span class="badge drop">↓ Baisse ${fmtUsd(Math.abs(a.price_delta_usd))}</span>`
      : '';
    const scoreBadge = (a.opportunity_score != null)
      ? `<span class="badge blue">Score ${esc(a.opportunity_score)}/100</span>`
      : '';
    const reasonTxt = Array.isArray(a.score_reasons) && a.score_reasons.length
      ? ` · ${esc(a.score_reasons.join(' · '))}`
      : '';
    const buyFees = Math.max(0, (e.total_buy_cost_usd || 0) - (e.buy_raw_usd || 0));
    const sellFees = Math.max(0, (e.sell_price_usd || 0) - (e.eldorado_net_payout_usd || 0));
    const seenTxt = `Trouvée ${fmtAgo(a.first_seen_at || a.ts)} · vérifiée ${fmtAgo(a.last_seen_at || a.ts)}${a.seen_count > 1 ? ` (×${a.seen_count})` : ''}`;
    return `<article class="alert-card ${isLive ? '' : 'stale'}">
      <div>
        <div class="alert-meta">
          ${liveBadge}
          <span class="badge blue">${esc(a.source.toUpperCase())}</span>
          ${dlvBadge}
          ${purityBadge}
          ${confBadge}
          ${scoreBadge}
          ${dropBadge}
          <strong>${esc(a.sku_label)}</strong>
          <span>· <strong>${esc(a.source_seller)}</strong> (${esc(a.source_rating_pct)}% / ${esc(a.source_reviews)} avis)</span>
        </div>
        <div class="alert-title">${esc(a.source_title)}</div>
        <div class="alert-ref">Comparé au P25 Eldorado${a.bench_sample_count ? ` (${a.bench_sample_count} offres)` : ''} : ${esc(a.ref_eldorado_title || 'Référence P25')}${reasonTxt}</div>
        <div class="alert-math">Calcul : ${fmtUsd(e.buy_raw_usd)} + ${fmtUsd(buyFees)} frais source = <strong>${fmtUsd(e.total_buy_cost_usd)}</strong> → Revente ${fmtUsd(e.sell_price_usd)} − ${fmtUsd(sellFees)} frais/retrait = <strong>${fmtUsd(e.eldorado_net_payout_usd)}</strong> → Profit <strong>${e.net_profit_usd >= 0 ? '+' : ''}${fmtUsd(e.net_profit_usd)}</strong> · ${seenTxt}</div>
        <div class="btn-row" style="margin-top:10px;">
          ${a.source_url ? `<a class="btn btn-sm" href="${esc(a.source_url)}" target="_blank" rel="noopener">Voir source ↗</a>` : ''}
          ${a.ref_eldorado_url ? `<a class="btn btn-sm" href="${esc(a.ref_eldorado_url)}" target="_blank" rel="noopener">Voir Eldorado ↗</a>` : ''}
          <button class="btn btn-sm btn-ok" type="button" onclick="addAlertToStock('${esc(a.id)}')">+ Ajouter au stock</button>
          <button class="btn btn-sm btn-ghost" type="button" onclick="dismissAlert('${esc(a.id)}')">Ignorer</button>
        </div>
      </div>
      <div class="alert-econ">
        <div>Achat brut (${esc(a.source_price_native)})<strong>${fmtUsd(e.buy_raw_usd)}</strong></div>
        <div>Coût rendu (+frais ${e.buy_fee_pct}%)<strong>${fmtUsd(e.total_buy_cost_usd)}</strong></div>
        <div>Revente cible Eldorado<strong>${fmtUsd(e.sell_price_usd)}</strong></div>
        <div>Net reçu après frais<strong>${fmtUsd(e.eldorado_net_payout_usd)}</strong></div>
        <div>Profit net<strong class="profit ${isLive ? '' : 'stale-val'}">${e.net_profit_usd >= 0 ? '+' : ''}${fmtUsd(e.net_profit_usd)} (${e.roi_pct}%)</strong></div>
        <div>Profit attendu<strong>${fmtUsd(a.expected_profit_usd || e.net_profit_usd)}</strong></div>
        <div>Prix plancher<strong class="floor">${fmtUsd(e.floor_price_usd)}</strong></div>
      </div>
    </article>`;
  }).join('');
}

function renderChessIntel() {
  const ci = arbState.chess_intel || {};
  const strip = $('chessSummaryStrip');
  const bBody = $('chessBracketsBody');
  const dList = $('chessDealsList');
  const lBody = $('chessLeaderboardBody');
  if (!ci.ok) {
    strip.innerHTML = '<span class="src-pill">Aucune analyse Chess lancée — clique sur <strong>Analyser Chess.com</strong>.</span>';
    bBody.innerHTML = '<tr><td colspan="7" class="sub">Clique sur <strong>Analyser Chess.com</strong> (ou lance un scan complet) pour inspecter les paliers, ta boutique et les pépites.</td></tr>';
    dList.innerHTML = '<div class="sub">En attente d’analyse.</div>';
    lBody.innerHTML = '';
    return;
  }
  strip.innerHTML = `
    <span class="src-pill ok">${ci.fetched_offers || 0} / ${ci.total_market_offers || 0} offres analysées</span>
    <span class="src-pill">${ci.services_skipped || 0} services/custom exclus</span>
    <span class="src-pill muted">Boutique : <strong>${esc(ci.own_seller_name || 'KeenHero-EuFk')}</strong></span>
    <span class="last-scan">Analysé ${fmtAgo(ci.scanned_at)} (${((ci.duration_ms || 0) / 1000).toFixed(1)}s)</span>
  `;
  bBody.innerHTML = (ci.brackets || []).map((b) => {
    const top = (b.top_sellers || [])[0];
    const unsafeTag = (top && top.safe === false) ? ' <span class="badge warn" title="Exclu du P25 sûr (note < 95 % ou < 10 avis)">hors filtre</span>' : '';
    const topTxt = top
      ? `<a href="${esc(top.url)}" target="_blank" rel="noopener">${esc(top.seller)}</a> <strong>${fmtUsd(top.price_usd)}</strong> <span class="sub">(${top.rating_pct}% / ${top.reviews})</span>${unsafeTag}`
      : '<span class="sub">—</span>';
    return `<tr>
      <td><strong>${esc(b.bracket)}</strong></td>
      <td>${b.comp_count} <span class="sub">/ ${b.seller_count} vend.</span></td>
      <td>${fmtUsd(b.min_usd)} / <strong>${fmtUsd(b.p25_usd)}</strong> / ${fmtUsd(b.median_usd)}</td>
      <td>${b.own_min_usd > 0 ? `<strong>${fmtUsd(b.own_min_usd)}</strong> <span class="sub">(${b.own_count})</span>` : '<span class="sub">—</span>'}</td>
      <td>${b.recommended_usd > 0 ? `<strong>${fmtUsd(b.recommended_usd)}</strong>` : '—'}</td>
      <td><span class="badge ${esc(b.verdict_cls)}">${esc(b.verdict)}</span></td>
      <td>${topTxt}</td>
    </tr>`;
  }).join('');

  const modeFilter = $('chessModeFilter')?.value || 'all';
  const allDeals = ci.deals || [];
  const deals = modeFilter === 'all' ? allDeals : allDeals.filter((d) => String(d.mode || '') === modeFilter);
  dList.innerHTML = deals.length
    ? deals.slice(0, 12).map((d) => {
        const origIdx = allDeals.indexOf(d);
        const tagCls = d.tag === 'Pépite' ? 'ok' : (d.tag === 'Intéressant' ? 'blue' : '');
        const scopeLbl = d.bench_scope ? ` (${esc(d.bench_scope)})` : '';
        return `<div class="chess-deal-row">
          <div class="chess-deal-top">
            <span><span class="badge ${tagCls}">${esc(d.tag)} · ${d.score}/100</span> <strong>${esc(d.bracket)}</strong> · ${esc(d.mode)} ${d.canonical_elo || ''}</span>
            <strong style="color:${d.net_profit_usd >= 0 ? 'var(--ok)' : 'var(--muted)'}">${d.net_profit_usd >= 0 ? '+' : ''}${fmtUsd(d.net_profit_usd)} (${d.roi_pct}%) · EV ${fmtUsd(d.expected_profit_usd || d.net_profit_usd)}</strong>
          </div>
          <div class="sub">${esc(d.title)}</div>
          <div class="alert-meta">
            <span>${esc(d.seller)} (${d.rating_pct}% / ${d.reviews} avis)</span>
            <span>· Demande <strong>${fmtUsd(d.ask_usd)}</strong> vs P25${scopeLbl} <strong>${fmtUsd(d.bracket_p25_usd)}</strong> (−${d.discount_pct}% vs méd.)</span>
            ${d.url ? `<a href="${esc(d.url)}" target="_blank" rel="noopener">Voir ↗</a>` : ''}
            <button class="btn btn-sm btn-ok" type="button" onclick="addChessDealToStock(${origIdx})">+ Stock</button>
          </div>
        </div>`;
      }).join('')
    : '<div class="sub">Aucune pépite Chess sous-cotée pour ce filtre.</div>';

  lBody.innerHTML = (ci.leaderboard || []).map((s) => `
    <tr class="${s.is_own ? 'own-row' : ''}">
      <td><strong>${esc(s.seller)}</strong>${s.is_own ? ' <span class="badge blue">Toi</span>' : ''}</td>
      <td>${s.offers}</td>
      <td>${s.rating_pct}% <span class="sub">(${s.reviews})</span></td>
      <td>${fmtUsd(s.avg_usd)}</td>
      <td>${s.instant_pct}%</td>
    </tr>
  `).join('');
}

function renderWatchlist() {
  const body = $('watchlistBody');
  const snaps = arbState.snapshots || {};
  const q = String($('wlSearch')?.value || '').trim().toLowerCase();
  const rows = (arbState.watchlist || []).filter((sku) => {
    if (!q) return true;
    return `${sku.label} ${sku.game_name} ${sku.region} ${sku.platform} ${sku.resource_name}`.toLowerCase().includes(q);
  });
  body.innerHTML = rows.map((sku) => {
    const sn = snaps[sku.id] || {};
    const bd = sn.best_deal;
    const e = bd?.economics;
    const exclCombos = Math.max(0, Number(sn.el_total_count || 0) - Number(sn.el_count || 0));
    const pureTag = sn.used_pure_bench ? ` <span class="badge ok">Pure${exclCombos ? ` · -${exclCombos} combo` : ''}</span>` : '';
    const top3Html = (sn.el_top3 || []).length
      ? `<details class="top3-fold"><summary>Top ${sn.el_top3.length} concurrents ▾</summary>${sn.el_top3.map((c) => `<div class="top3-item"><strong>${fmtUsd(c.price_usd)}</strong> <a href="${esc(c.url)}" target="_blank" rel="noopener">${esc(c.seller)}</a> <span>(${c.rating_pct}%/${c.reviews})</span></div>`).join('')}</details>`
      : '';
    const elSummary = sn.el_count
      ? `${fmtUsd(sn.el_min_usd)} / <strong>${fmtUsd(sn.el_p25_usd)}</strong> / ${fmtUsd(sn.el_median_usd)} <span class="sub">(${sn.el_count})</span>${pureTag}${top3Html}`
      : '<span class="sub">Non scanné</span>';
    const srcSummary = bd
      ? `<strong>${fmtUsd(bd.price_usd)}</strong> · ${esc(bd.source.toUpperCase())} <span class="sub">(${esc(bd.seller)})</span>`
      : '<span class="sub">—</span>';
    const profHtml = e
      ? `<span class="${e.net_profit_usd >= (sku.min_profit_usd || 0) ? 'profit-pos' : 'profit-neg'}">${e.net_profit_usd >= 0 ? '+' : ''}${fmtUsd(e.net_profit_usd)} (${e.roi_pct}%)</span>`
      : '<span class="sub">—</span>';
    return `<tr>
      <td><input type="checkbox" ${sku.enabled ? 'checked' : ''} onchange="toggleSku('${esc(sku.id)}', this.checked)" aria-label="Activer ${esc(sku.label)}" /></td>
      <td>
        <strong>${esc(sku.label)}</strong>
        <div class="sub">${esc(sku.region)} · ${esc(sku.platform)} · ≥ ${Number(sku.resource_min || 0).toLocaleString('fr-FR')} ${esc(sku.resource_name)}${sku.secondary_min ? ` · ≥ ${sku.secondary_min} ${esc(sku.secondary_name)}` : ''}</div>
      </td>
      <td>${elSummary}</td>
      <td>${srcSummary}</td>
      <td>${profHtml}</td>
      <td>
        <div class="btn-row">
          ${sku.z2u_url ? `<a class="btn btn-sm btn-ghost" href="${esc(sku.z2u_url)}" target="_blank" rel="noopener">Z2U ↗</a>` : ''}
          ${sku.eldorado_url ? `<a class="btn btn-sm btn-ghost" href="${esc(sku.eldorado_url)}" target="_blank" rel="noopener">El ↗</a>` : ''}
          <button class="btn btn-sm" type="button" onclick="openSkuModal('${esc(sku.id)}')">Éditer</button>
          <button class="btn btn-sm btn-danger" type="button" onclick="deleteSku('${esc(sku.id)}')">✕</button>
        </div>
      </td>
    </tr>`;
  }).join('');
}

function renderInventory() {
  const host = $('inventoryList');
  const inv = arbState.inventory || [];
  if (!inv.length) {
    host.innerHTML = '<div class="empty">Ton stock arbitrage est vide. Achète un deal sûr puis clique sur <strong>+ Ajouter au stock</strong> depuis une alerte ou manuellement.</div>';
    return;
  }
  host.innerHTML = inv.map((it) => {
    const stCls = it.status === 'listed' ? 'ok' : (it.status === 'sold' ? 'blue' : 'warn');
    const stLbl = it.status === 'listed' ? 'En vente Eldorado' : (it.status === 'sold' ? 'Vendu' : 'En stock');
    const belowFloor = Number(it.sell_price_usd || 0) < Number(it.floor_price_usd || 0);
    return `<div class="inv-card">
      <div>
        <div class="alert-meta">
          <span class="badge ${stCls}">${stLbl}</span>
          <span class="badge">${esc(it.game_name)}</span>
          ${it.offer_id ? `<code>${esc(it.offer_id)}</code>` : ''}
          ${belowFloor ? '<span class="badge warn">⚠ Sous le plancher</span>' : ''}
        </div>
        <div class="alert-title">${esc(it.title || it.game_name)}</div>
        <div class="inv-meta">
          <span>Achat rendu : <strong>${fmtUsd(it.total_buy_cost_usd)}</strong> (${esc(it.source)})</span>
          <span>· Vente : <strong>${fmtUsd(it.sell_price_usd)}</strong></span>
          <span>· Plancher : <strong style="color:var(--warn)">${fmtUsd(it.floor_price_usd)}</strong></span>
          <span>· Net est. : <strong style="color:${it.expected_net_profit_usd >= 0 ? 'var(--ok)' : 'var(--err)'}">${it.expected_net_profit_usd >= 0 ? '+' : ''}${fmtUsd(it.expected_net_profit_usd)} (${it.expected_roi_pct}%)</strong></span>
        </div>
      </div>
      <div class="btn-row">
        <button class="btn btn-sm" type="button" onclick="openInvModal('${esc(it.id)}')">Éditer</button>
        ${it.status === 'stock' ? `<button class="btn btn-sm btn-primary" type="button" onclick="publishInv('${esc(it.id)}')">Publier Eldorado</button>` : ''}
        <button class="btn btn-sm btn-danger" type="button" onclick="deleteInv('${esc(it.id)}')">✕</button>
      </div>
    </div>`;
  }).join('');
}

function renderRepriceRows(targetId, rows) {
  const host = $(targetId);
  if (!rows || !rows.length) {
    host.innerHTML = '<div class="sub">Aucun ajustement enregistré.</div>';
    return;
  }
  host.innerHTML = rows.map((r) => {
    const badge = r.clamped_at_floor
      ? '<span class="badge warn">Bloqué plancher</span>'
      : (r.direction === 'up' ? '<span class="badge ok">↑ Capture marge</span>' : (r.direction === 'down' ? '<span class="badge blue">↓ Undercut</span>' : ''));
    const mode = r.dry_run ? '<span class="badge">Dry-Run</span>' : '<span class="badge ok">Live</span>';
    if (r.action) {
      return `<div class="reprice-row"><span><code>${esc(r.offer_id)}</code> · ${esc(r.action)}</span>${badge}</div>`;
    }
    return `<div class="reprice-row">
      <span>${mode} <strong>${esc(r.title || r.offer_id)}</strong></span>
      <span>${fmtUsd(r.old_price)} → <strong>${fmtUsd(r.new_price)}</strong> <span class="sub">(comp. ${fmtUsd(r.lowest_competitor)} · plancher ${fmtUsd(r.floor_price)})</span> ${badge}</span>
    </div>`;
  }).join('');
}

function hydrateSettings() {
  if (document.activeElement?.closest?.('#paneSettings')) return;
  const c = arbState.config || {};
  $('cfgElFee').value = c.eldorado_seller_fee_pct ?? 15;
  $('cfgWithdrawFee').value = c.eldorado_withdrawal_fee_pct ?? 4;
  $('cfgFpFee').value = c.funpay_buyer_fee_pct ?? 3.5;
  $('cfgG2gFee').value = c.g2g_buyer_fee_pct ?? 10;
  $('cfgG2gFix').value = c.g2g_buyer_fixed_usd ?? 0.15;
  $('cfgZ2uFee').value = c.z2u_buyer_fee_pct ?? 10;
  $('cfgZ2uFix').value = c.z2u_buyer_fixed_usd ?? 0.30;
  $('cfgFx').value = c.eur_to_usd ?? 1.08;
  $('cfgElMinRate').value = c.min_eldorado_rating_pct ?? 97;
  $('cfgElMinRev').value = c.min_eldorado_reviews ?? 50;
  $('cfgFpMinRev').value = c.min_funpay_reviews ?? 50;
  $('cfgFpMinStars').value = c.min_funpay_stars ?? 5;
  $('cfgG2gMinRat').value = c.min_g2g_rating ?? 1;
  $('cfgBench').value = c.benchmark_mode || 'p25_safe';
  $('cfgFpAuto').checked = Boolean(c.funpay_auto_only);
  $('cfgSelfSnipe').checked = Boolean(c.include_eldorado_self_snipes);
  $('cfgPureOnly').checked = c.benchmark_pure_only !== false;
  $('cfgOwnShop').value = c.own_seller_name || 'KeenHero-EuFk';
  $('cfgMinProfit').value = c.default_min_profit_usd ?? 3;
  $('cfgMinRoi').value = c.default_min_roi_pct ?? 25;
  $('cfgUndercut').value = c.undercut_usd ?? 0.05;
  $('cfgInterval').value = c.scan_interval_sec ?? 180;
  $('cfgSrcFp').checked = c.sources_enabled?.funpay !== false;
  $('cfgSrcG2g').checked = c.sources_enabled?.g2g !== false;
  $('cfgRepriceAuto').checked = Boolean(c.reprice_auto_enabled);
  $('cfgSound').checked = c.sound_alerts !== false;
}

function renderLogs() {
  const logs = arbState.logs || [];
  $('logsBox').innerHTML = logs.length
    ? logs.map((l) => `<div class="log-row ${esc(l.level || '')}">[${esc(l.ts)}] ${esc(l.msg)}</div>`).join('')
    : '<div class="sub">Prêt.</div>';
}

function scheduleNextPoll() {
  clearTimeout(pollTimer);
  const ms = arbState?.scanning ? 1200 : 4000;
  pollTimer = setTimeout(refreshState, ms);
}

async function refreshState() {
  try {
    const res = await api('/api/arbitrage/state');
    if (!res.ok) {
      if (String(res.error || '') === 'Unauthorized') toast('Session expirée : rouvre Vente depuis Chess Assistant.');
      return;
    }
    const prevCount = lastAlertCount;
    arbState = res;
    const liveCount = (res.alerts || []).filter((a) => a.is_live !== false).length;
    lastAlertCount = liveCount;
    if (prevCount > 0 && liveCount > prevCount) playAlertChime();
    renderHealth();
    renderKpis();
    renderAlerts();
    renderChessIntel();
    renderWatchlist();
    renderInventory();
    renderRepriceRows('repriceHistory', res.reprice_history || []);
    hydrateSettings();
    renderLogs();
  } catch {} finally {
    scheduleNextPoll();
  }
}

async function runScanNow() {
  $('btnScanNow').disabled = true;
  toast('Scan en cours sur Eldorado, FunPay, G2G et Chess.com…');
  setTimeout(refreshState, 350);
  const res = await api('/api/arbitrage/scan', {});
  await refreshState();
  if (res.ok) toast(`Scan terminé (${res.live_alerts ?? res.new_alerts ?? 0} alerte(s) en ligne).`);
  else toast(res.error || 'Échec du scan.');
}

async function runChessScan() {
  const btn = $('btnScanChess');
  if (btn) btn.disabled = true;
  toast('Analyse intelligente du marché Chess.com (800 offres)…');
  try {
    const res = await api('/api/arbitrage/chess/scan', {});
    await refreshState();
    if (res.ok) toast(`Chess.com analysé : ${res.fetched_offers} offres, ${(res.deals || []).length} opportunité(s).`);
    else toast(res.error || 'Échec analyse Chess.');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function toggleScanner() {
  const path = arbState?.running ? '/api/arbitrage/stop' : '/api/arbitrage/start';
  const res = await api(path, {});
  toast(res.running ? 'Scanner automatique démarré.' : 'Scanner automatique arrêté.');
  await refreshState();
}

async function dismissAlert(id) {
  await api('/api/arbitrage/alert/dismiss', { id });
  toast('Alerte masquée (réapparaît seulement si le prix change).');
  await refreshState();
}

async function pruneStaleAlerts() {
  const res = await api('/api/arbitrage/alert/prune', {});
  toast(res.removed ? `${res.removed} alerte(s) disparue(s) purgée(s).` : 'Aucune alerte disparue à purger.');
  await refreshState();
}

async function addChessDealToStock(idx) {
  const d = (arbState?.chess_intel?.deals || [])[idx];
  if (!d) return;
  const res = await api('/api/arbitrage/inventory/save', {
    sku_id: `chess_${d.bracket || 'rated'}`,
    game_name: 'Chess.com',
    eldorado_game_id: d.eldorado_game_id || '547',
    region: 'GLOBAL',
    platform: 'ALL',
    source: 'eldorado',
    source_url: d.url || '',
    source_seller: d.seller || '',
    buy_price_usd: d.ask_usd || 0,
    sell_price_usd: d.target_sell_usd || d.bracket_p25_usd || 0,
    title: d.seo_title || d.title || 'Chess.com Account',
    description: `${d.title || ''}\nFull email access. Delivered instantly after verification.`,
    status: 'stock',
    auto_reprice: true,
  });
  if (res.ok) {
    toast('Pépite Chess ajoutée au stock (aucun achat auto).');
    switchTab('inventory');
    await refreshState();
    openInvModal(res.item.id);
  }
}

async function clearAlerts() {
  await api('/api/arbitrage/alert/clear', {});
  toast('Alertes effacées.');
  await refreshState();
}

async function addAlertToStock(alertId) {
  const a = (arbState.alerts || []).find((x) => x.id === alertId);
  if (!a) return;
  const res = await api('/api/arbitrage/inventory/save', {
    sku_id: a.sku_id,
    game_name: a.game_name,
    eldorado_game_id: a.eldorado_game_id,
    region: a.region,
    platform: a.platform,
    source: a.source,
    source_url: a.source_url,
    source_seller: a.source_seller,
    buy_price_usd: a.economics?.buy_raw_usd || 0,
    sell_price_usd: a.economics?.sell_price_usd || 0,
    title: a.seo_title || a.sku_label,
    description: a.seo_description || '',
    status: 'stock',
    auto_reprice: true,
  });
  if (res.ok) {
    toast('Ajouté au stock ! Aucun achat auto — complète les accès après ton achat.');
    switchTab('inventory');
    await refreshState();
    openInvModal(res.item.id);
  }
}

async function toggleSku(id, enabled) {
  await api('/api/arbitrage/sku/toggle', { id, enabled });
  await refreshState();
}

async function deleteSku(id) {
  await api('/api/arbitrage/sku/delete', { id });
  toast('Produit retiré.');
  await refreshState();
}

async function resetWatchlist() {
  await api('/api/arbitrage/sku/reset', {});
  toast('Watchlist sûre réinitialisée (10 produits).');
  await refreshState();
}

function openSkuModal(id = '') {
  const s = (arbState.watchlist || []).find((x) => x.id === id) || {};
  $('skuModalTitle').textContent = id ? 'Modifier le produit' : 'Ajouter un produit';
  $('skuId').value = s.id || '';
  $('skuGame').value = s.game_name || '';
  $('skuLabel').value = s.label || '';
  $('skuElGid').value = s.eldorado_game_id || '';
  $('skuElSearch').value = s.eldorado_search || '';
  $('skuFpLot').value = s.funpay_lot_id || '';
  $('skuG2gSlug').value = s.g2g_seo_term || '';
  $('skuRegion').value = s.region || 'EU';
  $('skuPlat').value = s.platform || 'ALL';
  $('skuResName').value = s.resource_name || '';
  $('skuResRegex').value = s.resource_regex || '';
  $('skuResMin').value = s.resource_min || 0;
  $('skuMinProfit').value = s.min_profit_usd ?? 3;
  $('skuMinRoi').value = s.min_roi_pct ?? 25;
  $('skuMustAny').value = (s.must_include_any || []).join(', ');
  $('skuMustAll').value = (s.must_include_all || []).join(', ');
  $('skuExclude').value = (s.must_exclude || []).join(', ');
  $('skuZ2uUrl').value = s.z2u_url || '';
  $('skuModal').showModal();
}

$('skuForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const splitList = (v) => String(v || '').split(',').map((x) => x.trim()).filter(Boolean);
  const res = await api('/api/arbitrage/sku/save', {
    id: $('skuId').value.trim(),
    enabled: true,
    game_name: $('skuGame').value.trim(),
    label: $('skuLabel').value.trim(),
    eldorado_game_id: $('skuElGid').value.trim(),
    eldorado_search: $('skuElSearch').value.trim(),
    funpay_lot_id: $('skuFpLot').value.trim(),
    g2g_seo_term: $('skuG2gSlug').value.trim(),
    region: $('skuRegion').value,
    platform: $('skuPlat').value,
    resource_name: $('skuResName').value.trim(),
    resource_regex: $('skuResRegex').value.trim(),
    resource_min: Number($('skuResMin').value || 0),
    min_profit_usd: Number($('skuMinProfit').value || 0),
    min_roi_pct: Number($('skuMinRoi').value || 0),
    must_include_any: splitList($('skuMustAny').value),
    must_include_all: splitList($('skuMustAll').value),
    must_exclude: splitList($('skuExclude').value),
    z2u_url: $('skuZ2uUrl').value.trim(),
  });
  if (res.ok) {
    $('skuModal').close();
    toast('Produit enregistré.');
    await refreshState();
  } else toast(res.error || 'Erreur');
});

function openInvModal(id = '') {
  const it = (arbState.inventory || []).find((x) => x.id === id) || {};
  $('invModalTitle').textContent = id ? 'Modifier article stock' : 'Ajouter un article acheté';
  $('invId').value = it.id || '';
  $('invSkuId').value = it.sku_id || '';
  $('invGame').value = it.game_name || '';
  $('invElGid').value = it.eldorado_game_id || '';
  $('invSource').value = it.source || 'funpay';
  $('invBuy').value = it.buy_price_usd || '';
  $('invSell').value = it.sell_price_usd || '';
  $('invFloorOvr').value = it.floor_price_override_usd || '';
  $('invStatus').value = it.status || 'stock';
  $('invOfferId').value = it.offer_id || '';
  $('invTitle').value = it.title || '';
  $('invDesc').value = it.description || '';
  $('invLogin').value = it.login || '';
  $('invPw').value = it.password || '';
  $('invEmail').value = it.email || '';
  $('invEmailPw').value = it.email_password || '';
  $('invAutoReprice').checked = it.auto_reprice !== false;
  updateInvLivePreview();
  $('invModal').showModal();
}

function computeLocalEcon(buyRawUsd, sellUsd, source, minProfit, minRoi) {
  const c = arbState?.config || {};
  let bPct = 3.5; let bFix = 0.0;
  if (source === 'g2g') { bPct = Number(c.g2g_buyer_fee_pct ?? 10); bFix = Number(c.g2g_buyer_fixed_usd ?? 0.15); }
  else if (source === 'z2u') { bPct = Number(c.z2u_buyer_fee_pct ?? 10); bFix = Number(c.z2u_buyer_fixed_usd ?? 0.30); }
  else if (source === 'eldorado') { bPct = 8.0; bFix = 0.30; }
  else if (source === 'wholesale') { bPct = 0.0; bFix = 0.0; }
  else { bPct = Number(c.funpay_buyer_fee_pct ?? 3.5); bFix = Number(c.funpay_buyer_fixed_usd ?? 0); }
  const sFee = Math.max(0, Math.min(50, Number(c.eldorado_seller_fee_pct ?? 15))) / 100;
  const wFee = Math.max(0, Math.min(30, Number(c.eldorado_withdrawal_fee_pct ?? 4))) / 100;
  const netMult = Math.max(0.01, (1 - sFee) * (1 - wFee));
  const totalBuy = Math.max(0, buyRawUsd) * (1 + bPct / 100) + bFix;
  const netPayout = Math.max(0, sellUsd * (1 - sFee) * (1 - wFee));
  const profit = netPayout - totalBuy;
  const roi = totalBuy > 0 ? (profit / totalBuy) * 100 : 0;
  const targetProfit = Math.max(0, minProfit, totalBuy * Math.max(0, minRoi) / 100);
  const floor = totalBuy > 0 ? Math.ceil(((totalBuy + targetProfit) / netMult) * 100) / 100 : 0;
  return { totalBuy, netPayout, profit, roi, floor };
}

function updateInvLivePreview() {
  const el = $('invLivePreview');
  if (!el) return;
  const buy = Number($('invBuy')?.value || 0);
  const sell = Number($('invSell')?.value || 0);
  if (buy <= 0 || sell <= 0) { el.innerHTML = ''; return; }
  const src = $('invSource')?.value || 'funpay';
  const c = arbState?.config || {};
  const ec = computeLocalEcon(buy, sell, src, Number(c.default_min_profit_usd ?? 3), Number(c.default_min_roi_pct ?? 25));
  const ovr = Number($('invFloorOvr')?.value || 0);
  const floorEff = Math.max(ec.floor, ovr);
  const ok = sell >= floorEff;
  el.innerHTML = `
    <span>Coût rendu : <strong>${fmtUsd(ec.totalBuy)}</strong></span>
    <span>Net Eldorado : <strong>${fmtUsd(ec.netPayout)}</strong></span>
    <span>Profit : <strong style="color:${ec.profit >= 0 ? 'var(--ok)' : 'var(--err)'}">${ec.profit >= 0 ? '+' : ''}${fmtUsd(ec.profit)} (${ec.roi.toFixed(1)}%)</strong></span>
    <span>Plancher : <strong style="color:${ok ? 'var(--warn)' : 'var(--err)'}">${fmtUsd(floorEff)}${ok ? '' : ' (bloqué !)'}</strong></span>
  `;
}

['invBuy', 'invSell', 'invSource', 'invFloorOvr'].forEach((id) => {
  $(id)?.addEventListener('input', updateInvLivePreview);
  $(id)?.addEventListener('change', updateInvLivePreview);
});
['calcSource', 'calcCurr', 'calcBuy', 'calcSell', 'calcMinProfit', 'calcMinRoi'].forEach((id) => {
  $(id)?.addEventListener('input', () => { clearTimeout(window._calcDeb); window._calcDeb = setTimeout(runCalc, 180); });
  $(id)?.addEventListener('change', () => runCalc());
});

$('invForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const res = await api('/api/arbitrage/inventory/save', {
    id: $('invId').value.trim(),
    sku_id: $('invSkuId').value.trim(),
    game_name: $('invGame').value.trim(),
    eldorado_game_id: $('invElGid').value.trim(),
    source: $('invSource').value,
    buy_price_usd: Number($('invBuy').value || 0),
    sell_price_usd: Number($('invSell').value || 0),
    floor_price_override_usd: Number($('invFloorOvr').value || 0),
    status: $('invStatus').value,
    offer_id: $('invOfferId').value.trim(),
    title: $('invTitle').value.trim(),
    description: $('invDesc').value.trim(),
    login: $('invLogin').value.trim(),
    password: $('invPw').value,
    email: $('invEmail').value.trim(),
    email_password: $('invEmailPw').value,
    auto_reprice: $('invAutoReprice').checked,
  });
  if (res.ok) {
    $('invModal').close();
    toast('Article enregistré dans le stock arbitrage.');
    await refreshState();
  } else toast(res.error || 'Erreur');
});

async function publishInv(id) {
  toast('Publication Eldorado Instant Delivery…');
  const res = await api('/api/arbitrage/inventory/publish', { id });
  if (res.ok) toast(`Publié sur Eldorado ! (${res.offer_id || 'OK'})`);
  else toast(res.error || 'Échec publication.');
  await refreshState();
}

async function deleteInv(id) {
  await api('/api/arbitrage/inventory/delete', { id });
  toast('Article supprimé du stock.');
  await refreshState();
}

async function runCalc() {
  const res = await api('/api/arbitrage/calc', {
    source: $('calcSource').value,
    buy_currency: $('calcCurr').value,
    buy_price: Number($('calcBuy').value || 0),
    sell_price_usd: Number($('calcSell').value || 0),
    min_profit_usd: Number($('calcMinProfit').value || 0),
    min_roi_pct: Number($('calcMinRoi').value || 0),
  });
  if (!res.ok) return;
  const e = res.economics;
  const cls = e.sell_price_usd >= e.floor_price_usd ? 'var(--ok)' : 'var(--err)';
  $('calcOutput').innerHTML = `
    <div class="calc-cell"><span>Coût rendu (+frais)</span><strong>${fmtUsd(e.total_buy_cost_usd)}</strong></div>
    <div class="calc-cell"><span>Net reçu Eldorado</span><strong>${fmtUsd(e.eldorado_net_payout_usd)}</strong></div>
    <div class="calc-cell"><span>Profit net / ROI</span><strong style="color:${cls}">${e.net_profit_usd >= 0 ? '+' : ''}${fmtUsd(e.net_profit_usd)} (${e.roi_pct}%)</strong></div>
    <div class="calc-cell"><span>Seuil zéro perte</span><strong>${fmtUsd(e.breakeven_price_usd)}</strong></div>
    <div class="calc-cell"><span>Prix plancher sûr</span><strong style="color:var(--warn)">${fmtUsd(e.floor_price_usd)}</strong></div>
    <div class="calc-cell"><span>Statut marge</span><strong style="color:${cls}">${e.sell_price_usd >= e.floor_price_usd ? 'RENTABLE' : 'TROP BAS'}</strong></div>
  `;
}

async function runReprice(dryRun) {
  toast(dryRun ? 'Simulation repricer…' : 'Application repricer en direct…');
  const res = await api('/api/arbitrage/reprice', { dry_run: dryRun });
  if (res.ok) {
    renderRepriceRows('repriceResults', res.results || []);
    toast(`Repricer (${dryRun ? 'simulation' : 'live'}) terminé.`);
  } else toast(res.error || 'Erreur repricer.');
  await refreshState();
}

async function refreshFx() {
  const res = await api('/api/arbitrage/fx', {});
  toast(res.ok ? `Taux mis à jour : ${res.eur_to_usd}` : (res.error || 'Indisponible'));
  await refreshState();
}

async function saveSettings() {
  const res = await api('/api/arbitrage/config', {
    eldorado_seller_fee_pct: Number($('cfgElFee').value || 15),
    eldorado_withdrawal_fee_pct: Number($('cfgWithdrawFee').value || 4),
    funpay_buyer_fee_pct: Number($('cfgFpFee').value || 3.5),
    g2g_buyer_fee_pct: Number($('cfgG2gFee').value || 10),
    g2g_buyer_fixed_usd: Number($('cfgG2gFix').value || 0.15),
    z2u_buyer_fee_pct: Number($('cfgZ2uFee').value || 10),
    z2u_buyer_fixed_usd: Number($('cfgZ2uFix').value || 0.30),
    eur_to_usd: Number($('cfgFx').value || 1.08),
    min_eldorado_rating_pct: Number($('cfgElMinRate').value || 97),
    min_eldorado_reviews: Number($('cfgElMinRev').value || 50),
    min_funpay_reviews: Number($('cfgFpMinRev').value || 50),
    min_funpay_stars: Number($('cfgFpMinStars').value || 5),
    min_g2g_rating: Number($('cfgG2gMinRat').value || 1),
    benchmark_mode: $('cfgBench').value,
    funpay_auto_only: $('cfgFpAuto').checked,
    include_eldorado_self_snipes: $('cfgSelfSnipe').checked,
    benchmark_pure_only: $('cfgPureOnly').checked,
    own_seller_name: $('cfgOwnShop').value.trim() || 'KeenHero-EuFk',
    default_min_profit_usd: Number($('cfgMinProfit').value || 3),
    default_min_roi_pct: Number($('cfgMinRoi').value || 25),
    undercut_usd: Number($('cfgUndercut').value || 0.05),
    scan_interval_sec: Number($('cfgInterval').value || 180),
    sources_enabled: { funpay: $('cfgSrcFp').checked, g2g: $('cfgSrcG2g').checked },
    reprice_auto_enabled: $('cfgRepriceAuto').checked,
    sound_alerts: $('cfgSound').checked,
  });
  if (res.ok) toast('Frais et filtres enregistrés !');
  await refreshState();
}

wirePageNav();
refreshState();
runCalc();
setInterval(renderScannerPill, 1000);
