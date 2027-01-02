/* Chess Assistant Pro - ui/sale/sale.js */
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
let stateData = null;
let selectedPid = null;
let lastReservedId = 0;
let accPage = 1;
const ACC_PAGE_SIZE = 20;
let _loadedFormSig = { pid: '', title: '', desc: '', price: '' };
let _publishApiBusy = false;
let activeMarketplace = 'eldorado';
const quotaDraft = new Map();

const PROVIDER_MAP = {
  outlook: { id: 'outlook', label: 'Outlook / Hotmail', url: 'https://outlook.live.com/', domain: 'outlook.com' },
  proton: { id: 'proton', label: 'Proton Mail', url: 'https://mail.proton.me/', domain: 'proton.me' },
  gmail: { id: 'gmail', label: 'Gmail', url: 'https://mail.google.com/', domain: 'gmail.com' },
  yahoo: { id: 'yahoo', label: 'Yahoo Mail', url: 'https://mail.yahoo.com/', domain: 'yahoo.com' },
  icloud: { id: 'icloud', label: 'iCloud Mail', url: 'https://www.icloud.com/mail/', domain: 'icloud.com' },
  gmx: { id: 'gmx', label: 'GMX Mail', url: 'https://www.gmx.com/', domain: 'gmx.com' },
};

function inferProviderFromEmail(email) {
  const dom = String(email || '').trim().toLowerCase().split('@')[1] || '';
  if (!dom) return '';
  if (dom.includes('outlook.') || dom.includes('hotmail.') || dom.includes('live.') || dom.includes('msn.')) return 'outlook';
  if (dom.includes('proton.') || dom === 'pm.me') return 'proton';
  if (dom === 'gmail.com' || dom === 'googlemail.com') return 'gmail';
  if (dom.includes('yahoo.') || dom === 'ymail.com') return 'yahoo';
  if (dom === 'icloud.com' || dom === 'me.com' || dom === 'mac.com') return 'icloud';
  if (dom.includes('gmx.')) return 'gmx';
  return '';
}

function resolveUiProvider(email, explicitId = '') {
  const defId = stateData?.eldorado?.default_mail_provider || 'outlook';
  const inferred = inferProviderFromEmail(email);
  const pid = (explicitId && explicitId !== 'auto') ? explicitId : (inferred || defId);
  return PROVIDER_MAP[pid] || PROVIDER_MAP.outlook;
}

const $ = (id) => document.getElementById(id);

function escapeHtml(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function toast(msg) {
  const t = $('toast');
  if (!t) return;
  t.textContent = msg;
  t.style.display = 'block';
  clearTimeout(t._tm);
  t._tm = setTimeout(() => { t.style.display = 'none'; }, 3200);
}

function setMasked(input, masked) {
  input.classList.toggle('pw-masked', masked);
  const control = input.nextElementSibling;
  control.textContent = masked ? 'Voir' : 'Masquer';
  control.setAttribute('aria-pressed', String(!masked));
}

function togglePw(id) {
  const input = $(id);
  if (input) setMasked(input, !input.classList.contains('pw-masked'));
}

function showActivePasswords(visible) {
  const button = $('toggleActivePasswords');
  button.setAttribute('aria-pressed', String(visible));
  button.textContent = visible ? 'Masquer les mots de passe' : 'Voir les mots de passe';
  $('resActiveBanner').classList.toggle('revealed', visible);
}

function maskFields() {
  showActivePasswords(false);
  document.querySelectorAll('.pw-wrap input').forEach((input) => setMasked(input, true));
  const gp = $('g2gDeliveryPayload');
  const gpBtn = $('toggleG2gPayload');
  if (gp && gpBtn) {
    gp.classList.remove('pw-masked');
    gpBtn.textContent = 'Masquer identifiants G2G';
  }
}

function toggleG2gPayloadMask() {
  const gp = $('g2gDeliveryPayload');
  const gpBtn = $('toggleG2gPayload');
  if (!gp || !gpBtn) return;
  const masked = gp.classList.toggle('pw-masked');
  gpBtn.textContent = masked ? 'Voir identifiants G2G' : 'Masquer identifiants G2G';
}

function _isAccountG2gEligible(a) {
  if (!a || a.banned) return false;
  if (a.g2g_eligible !== undefined && !a.g2g_eligible) return false;
  const elSt = String(a.status || 'ready').toLowerCase();
  const gSt = String(a.g2g_status || 'ready').toLowerCase();
  if (elSt !== 'ready' || gSt !== 'ready') return false;
  if (!(a.chess_email && a.chess_password)) return false;
  return Number(a.best_elo || a.blitz_elo || 0) >= 800 || !!a.g2g_eligible;
}

function _findBestG2gAccount(excludePid = '') {
  const accs = Array.isArray(stateData?.accounts) ? stateData.accounts : [];
  const candidates = accs.filter((a) => a.profile_id !== excludePid && _isAccountG2gEligible(a));
  if (!candidates.length) return null;
  candidates.sort((a, b) => Number(b.blitz_elo || b.best_elo || 0) - Number(a.blitz_elo || a.best_elo || 0));
  return candidates[0];
}

function selectNextG2gAccount(excludePid = '') {
  const next = _findBestG2gAccount(excludePid);
  if (!next) {
    toast('Aucun compte libre prêt pour G2G (tous déjà en vente, bannis ou sans ELO/identifiants).');
    return false;
  }
  selectedPid = next.profile_id;
  accPage = 1;
  fillAccountForm(next);
  renderAccSidebar();
  toast(`Compte libre prêt pour G2G sélectionné : ${next.username || next.label} (${next.best_elo || next.blitz_elo || '—'} ELO)`);
  return true;
}

function _syncMarketplaceChrome() {
  const isG2g = activeMarketplace === 'g2g';
  if ($('btnMktEldorado')) {
    $('btnMktEldorado').classList.toggle('active', !isG2g);
    $('btnMktEldorado').setAttribute('aria-pressed', String(!isG2g));
  }
  if ($('btnMktG2g')) {
    $('btnMktG2g').classList.toggle('active', isG2g);
    $('btnMktG2g').setAttribute('aria-pressed', String(isG2g));
  }
  if ($('topbarTitle')) $('topbarTitle').textContent = isG2g ? 'Ventes G2G' : 'Ventes Eldorado';
  if ($('topbarSub')) $('topbarSub').textContent = isG2g ? 'Mode G2G (:9235 · exclusif d\'Eldorado)' : 'Eldorado principal (auto)';
  document.querySelectorAll('.eldorado-only').forEach((el) => { el.style.display = isG2g ? 'none' : ''; });
  document.querySelectorAll('.g2g-only').forEach((el) => { el.style.display = isG2g ? '' : 'none'; });
}

function switchMarketplace(mkt) {
  activeMarketplace = mkt === 'g2g' ? 'g2g' : 'eldorado';
  _syncMarketplaceChrome();
  if (activeMarketplace === 'g2g') {
    const cur = (stateData?.accounts || []).find((x) => x.profile_id === selectedPid);
    if (!cur || !_isAccountG2gEligible(cur)) {
      const best = _findBestG2gAccount();
      if (best) {
        selectedPid = best.profile_id;
        fillAccountForm(best);
      }
    }
  }
  accPage = 1;
  renderAccSidebar();
  switchTab(activeMarketplace === 'g2g' ? 'g2g' : 'sell');
}

function fmtRelativeTs(unixTs) {
  if (!unixTs || unixTs <= 0) return 'inconnue';
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - unixTs));
  if (diff < 120) return 'à l’instant';
  if (diff < 3600) return `il y a ${Math.floor(diff / 60)} min`;
  if (diff < 86400) return `il y a ${Math.floor(diff / 3600)} h`;
  const days = Math.floor(diff / 86400);
  if (days === 1) return 'hier';
  if (days < 30) return `il y a ${days} j`;
  return new Date(unixTs * 1000).toLocaleDateString('fr-FR');
}

async function api(path, body = null) {
  const opts = { headers: { 'X-Sale-Token': TOKEN } };
  if (body !== null) {
    opts.method = 'POST';
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  try {
    const r = await fetch(path + (path.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(TOKEN), opts);
    let data = {};
    try {
      data = await r.json();
    } catch (_) {
      data = {};
    }
    if (!r.ok) {
      const msg = data.error || `Erreur serveur HTTP ${r.status}`;
      toast(msg);
      return { ok: false, error: msg, status: r.status, ...data };
    }
    return data;
  } catch (err) {
    const msg = 'Serveur local indisponible (redémarrage ou connexion coupée)';
    toast(msg);
    return { ok: false, error: msg, network_error: String(err || '') };
  }
}

async function refreshState(keepForm = false) {
  const data = await api('/api/state');
  if (!data || !data.ok) return;
  stateData = data;
  if ($('logoTop')) $('logoTop').src = '/logo.jpg?token=' + encodeURIComponent(TOKEN) + '&v=' + (data.has_custom_logo ? 'custom' : 'def');
  if ($('navPageChess')) $('navPageChess').href = '/?token=' + encodeURIComponent(TOKEN);
  if ($('navPageArbitrage')) $('navPageArbitrage').href = '/arbitrage?token=' + encodeURIComponent(TOKEN);
  if ($('logoCard')) $('logoCard').src = '/logo.jpg?token=' + encodeURIComponent(TOKEN) + '&v=' + (data.has_custom_logo ? 'custom' : 'def');
  if ($('customLogoPreview')) $('customLogoPreview').src = '/logo.jpg?token=' + encodeURIComponent(TOKEN) + '&v=' + (data.has_custom_logo ? 'custom' : 'def') + '&ts=' + Date.now();
  if ($('g2gMediaPreview')) $('g2gMediaPreview').src = '/g2g-logo.jpg?token=' + encodeURIComponent(TOKEN);
  if ($('btnResetCustomLogo')) $('btnResetCustomLogo').style.display = data.has_custom_logo ? '' : 'none';

  const tok = data.token_status || {};
  const pApi = $('pillApi');
  if (pApi) {
    if (tok.has_token) {
      pApi.textContent = `API Token actif (${Math.ceil(tok.expires_in_sec / 60)} min)`;
      pApi.className = 'pill ok';
    } else if (tok.has_credentials) {
      pApi.textContent = 'API configurée (token à rafraîchir)';
      pApi.className = 'pill warn';
    } else {
      pApi.textContent = 'API non configurée';
      pApi.className = 'pill';
    }
  }
  if ($('swaggerHint') && tok.swagger_endpoints_count > 0) {
    $('swaggerHint').textContent = `Swagger synchronisé : ${tok.swagger_endpoints_count} endpoints connus (${tok.swagger_synced_at}).`;
  }

  const br = data.browser_status || {};
  const pBr = $('pillBrowser');
  if (pBr) {
    if (br.connected && br.logged_in) {
      pBr.textContent = 'Chrome Eldorado connecté';
      pBr.className = 'pill ok';
    } else if (br.connected) {
      pBr.textContent = 'Chrome ouvert (connexion requise)';
      pBr.className = 'pill warn';
    } else {
      pBr.textContent = 'Chrome Eldorado fermé';
      pBr.className = 'pill';
    }
  }

  const gbr = data.g2g_browser_status || {};
  const pgBr = $('pillG2gBrowser');
  if (pgBr) {
    if (gbr.connected && gbr.logged_in) {
      pgBr.textContent = 'Chrome G2G connecté (:9235)';
      pgBr.className = 'pill ok';
    } else if (gbr.connected) {
      pgBr.textContent = gbr.has_2fa_prompt ? 'G2G ouvert (2FA attendue)' : 'Chrome G2G ouvert (connexion requise)';
      pgBr.className = 'pill warn';
    } else {
      pgBr.textContent = 'Chrome G2G fermé';
      pgBr.className = 'pill';
    }
  }

  if (!keepForm) {
    const g2g = data.g2g || {};
    if ($('g2gAutoDelivery')) $('g2gAutoDelivery').checked = g2g.auto_delivery !== false;
    if ($('g2gMediaTitle') && document.activeElement !== $('g2gMediaTitle')) $('g2gMediaTitle').value = (g2g.media_title || 'Chesscom Account').replace(/chess\.com/gi, 'Chesscom');
    if ($('g2gMediaUrl') && document.activeElement !== $('g2gMediaUrl')) $('g2gMediaUrl').value = g2g.media_url || '';
    window._g2gLocalLogoPath = g2g.local_logo_path || '';
    window._g2gTierSpecs = Array.isArray(g2g.tier_specs) ? g2g.tier_specs : [];
    window._g2gTierOffers = g2g.tier_offers || {};
    window._g2gBulkCounts = g2g.bulk_counts || { reserved: {}, all_free: {} };
    window._g2gLastBulk = g2g.last_bulk_export || {};
    if ($('g2gCsvHeaders') && document.activeElement !== $('g2gCsvHeaders')) {
      $('g2gCsvHeaders').value = Array.isArray(g2g.csv_headers) ? g2g.csv_headers.join(',') : '';
    }
    renderG2gTierGrid();
    renderG2gBulkCounts();
    renderG2gBulkFiles();
    const el = data.eldorado || {};
    if ($('elClientId')) $('elClientId').value = el.client_id || '';
    if ($('elClientSecret')) $('elClientSecret').value = el.client_secret || '';
    if ($('elDefPrice')) $('elDefPrice').value = el.default_price ?? 19.99;
    if ($('elCurrency')) $('elCurrency').value = el.currency || 'EUR';
    if ($('elDefProvider')) $('elDefProvider').value = el.default_mail_provider || 'outlook';
    if ($('elAutoPublish')) $('elAutoPublish').checked = !!el.auto_publish;
    if ($('imapHost')) $('imapHost').value = el.imap_host || 'imap.gmail.com';
    if ($('imapEmail')) $('imapEmail').value = el.imap_email || '';
    if ($('imapPw')) $('imapPw').value = el.imap_password || '';
  }

  const accounts = data.accounts || [];
  if (!selectedPid && accounts.length) {
    const firstActive = accounts.find((x) => !x.banned && x.status !== 'sold');
    selectedPid = (firstActive || accounts[0]).profile_id;
  }
  renderMarketQuotas();
  renderAccSidebar();
  renderSoldTracker();
  if (!keepForm && selectedPid) {
    const cur = accounts.find((x) => x.profile_id === selectedPid);
    if (cur) fillAccountForm(cur);
  } else if (selectedPid) {
    const cur = accounts.find((x) => x.profile_id === selectedPid);
    if (cur) {
      renderSoldBanner(cur);
      syncLiveAccountStatusFields(cur);
    }
  }
  renderReserveList();
  renderLogs(data.logs || []);
}

function onAccFilterChange() {
  $('accList').scrollTop = 0;
  accPage = 1;
  renderAccSidebar();
}

function setAccPage(nextPage) {
  accPage = Math.max(1, Number(nextPage) || 1);
  const list = $('accList');
  if (list) list.scrollTop = 0;
  renderAccSidebar();
}

function _buildPageWindow(cur, total) {
  if (total <= 7) {
    return Array.from({ length: total }, (_, i) => i + 1);
  }
  const pages = [1];
  if (cur > 3) pages.push('…');
  for (let p = Math.max(2, cur - 1); p <= Math.min(total - 1, cur + 1); p++) {
    pages.push(p);
  }
  if (cur < total - 2) pages.push('…');
  pages.push(total);
  return pages;
}

function _matchesSaleAccFilter(a, q, flt) {
  if (
    q
    && !(
      String(a.username || '').toLowerCase().includes(q)
      || String(a.chess_email || '').toLowerCase().includes(q)
      || String(a.label || '').toLowerCase().includes(q)
    )
  ) {
    return false;
  }
  if (flt === 'any') return true;
  if (flt === 'banned') return !!a.banned;
  const isG2gMode = activeMarketplace === 'g2g';
  const gSt = String(a.g2g_status || 'ready').toLowerCase();
  const eSt = String(a.status || 'ready').toLowerCase();
  if (isG2gMode) {
    if (flt === 'sold') return gSt === 'sold';
    if (flt === 'listed') return !a.banned && gSt === 'listed';
    if (flt === 'ready') return _isAccountG2gEligible(a);
    return !a.banned && eSt !== 'sold' && gSt !== 'sold';
  }
  if (flt === 'sold') return eSt === 'sold';
  if (flt === 'listed') return !a.banned && eSt === 'listed';
  if (flt === 'ready') return !a.banned && eSt === 'ready' && gSt === 'ready';
  return !a.banned && eSt !== 'sold' && gSt !== 'sold';
}

function renderAccSidebar() {
  const list = $('accList');
  if (!list) return;
  const accounts = stateData?.accounts || [];
  const q = ($('accSearchInput')?.value || '').trim().toLowerCase();
  const flt = $('accFilterSel')?.value || 'all';
  const isG2gMode = activeMarketplace === 'g2g';
  let filtered = accounts.filter((a) => _matchesSaleAccFilter(a, q, flt));
  if (isG2gMode && (flt === 'all' || flt === 'ready')) {
    filtered = [...filtered].sort((a, b) => {
      const rank = (x) => {
        if (_isAccountG2gEligible(x)) return 0;
        if (String(x.g2g_status || 'ready').toLowerCase() === 'listed') return 1;
        if (String(x.status || 'ready').toLowerCase() === 'ready') return 2;
        return 3;
      };
      const ra = rank(a);
      const rb = rank(b);
      if (ra !== rb) return ra - rb;
      return Number(b.blitz_elo || b.best_elo || 0) - Number(a.blitz_elo || a.best_elo || 0);
    });
  }
  const totalPages = Math.max(1, Math.ceil(filtered.length / ACC_PAGE_SIZE));
  accPage = Math.max(1, Math.min(totalPages, accPage));
  const startIdx = (accPage - 1) * ACC_PAGE_SIZE;
  const pageItems = filtered.slice(startIdx, startIdx + ACC_PAGE_SIZE);

  if ($('accCount')) {
    $('accCount').textContent = flt === 'all' && !q
      ? `${filtered.length} actifs / ${accounts.length}`
      : `${filtered.length}/${accounts.length}`;
  }
  const previousScroll = list.scrollTop;
  const previousFocus = list.querySelector(':focus')?.dataset.pid;
  list.innerHTML = '';
  if (pageItems.length === 0) {
    list.innerHTML = '<div class="sub" style="padding:14px 8px;text-align:center;">Aucun compte pour ce filtre.</div>';
  }
  pageItems.forEach((a) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.dataset.pid = a.profile_id;
    btn.setAttribute('aria-pressed', String(a.profile_id === selectedPid));
    btn.className = 'acc-item' + (a.profile_id === selectedPid ? ' active' : '');
    const hasCreds = !!(a.chess_email && a.chess_password);
    const gSt = String(a.g2g_status || 'ready').toLowerCase();
    const eSt = String(a.status || 'ready').toLowerCase();
    const mktStatus = isG2gMode ? gSt : eSt;
    const mktOrder = isG2gMode ? a.g2g_order_id : a.eldorado_order_id;
    let statusLbl;
    if (isG2gMode) {
      if (eSt === 'listed') statusLbl = 'Sur Eldorado (bloqué)';
      else if (eSt === 'sold') statusLbl = 'Vendu Eldorado';
      else if (gSt === 'sold') statusLbl = mktOrder ? `Vendu G2G #${mktOrder}` : 'Vendu G2G';
      else if (gSt === 'listed') statusLbl = 'En vente G2G';
      else if (_isAccountG2gEligible(a)) statusLbl = 'Prêt G2G ✓';
      else statusLbl = hasCreds ? 'ELO insuffisant (<800)' : 'À remplir';
    } else {
      if (gSt === 'listed') statusLbl = 'Sur G2G (bloqué)';
      else if (gSt === 'sold') statusLbl = 'Vendu G2G';
      else if (eSt === 'sold') statusLbl = mktOrder ? `Vendu #${mktOrder}` : 'Vendu';
      else if (eSt === 'listed') statusLbl = 'En vente';
      else statusLbl = a.pending_publish ? 'À valider (Chrome)' : (hasCreds ? 'Prêt' : 'À remplir');
    }
    const badgeCls = a.banned ? 'badge-ban' : (mktStatus === 'sold' ? 'badge-sold' : 'badge-elo');
    const badgeTxt = a.banned ? 'BAN' : (a.best_elo ? `${a.best_mode} ${a.best_elo}` : '—');
    btn.title = [a.username || a.label, a.chess_email, statusLbl].filter(Boolean).join(" · ");
    btn.innerHTML = `
      <div class="acc-row">
        <span>${escapeHtml(a.username || a.label)}</span>
        <span class="${badgeCls}">${escapeHtml(badgeTxt)}</span>
      </div>
      <div class="acc-meta">
        <span>${escapeHtml(a.chess_email || 'Email manquant')}</span>
        <span>${escapeHtml(statusLbl)}</span>
      </div>`;
    btn.onclick = () => {
      selectedPid = a.profile_id;
      fillAccountForm(a);
      renderAccSidebar();
    };
    list.appendChild(btn);
    if (previousFocus === btn.dataset.pid) btn.focus({ preventScroll: true });
  });

  list.scrollTop = previousScroll;
  const pager = $('accPager');
  if (pager) {
    if (filtered.length <= ACC_PAGE_SIZE) {
      pager.classList.add('hidden');
      pager.innerHTML = '';
    } else {
      pager.classList.remove('hidden');
      const pagesHtml = _buildPageWindow(accPage, totalPages)
        .map((p) => (
          p === '…'
            ? '<span class="acc-pager-ellipsis">…</span>'
            : `<button type="button" class="acc-pager-btn${p === accPage ? ' active' : ''}" onclick="setAccPage(${p})">${p}</button>`
        ))
        .join('');
      pager.innerHTML = `
        <button type="button" class="acc-pager-btn" ${accPage <= 1 ? 'disabled' : ''} onclick="setAccPage(${accPage - 1})" title="Page précédente">‹</button>
        <div class="acc-pager-pages">${pagesHtml}</div>
        <button type="button" class="acc-pager-btn" ${accPage >= totalPages ? 'disabled' : ''} onclick="setAccPage(${accPage + 1})" title="Page suivante">›</button>
      `;
    }
  }
}

function renderSoldBanner(a) {
  const banner = $('soldStatusBanner');
  if (!banner) return;
  if (!a || a.status !== 'sold') {
    banner.style.display = 'none';
    return;
  }
  banner.style.display = 'flex';
  banner.classList.toggle('banned', !!a.banned);
  const memberUrl = a.profile_url || (a.username ? `https://www.chess.com/member/${encodeURIComponent(a.username)}` : '');
  const actTxt = a.last_online ? `Dernière activité : ${fmtRelativeTs(a.last_online)}` : 'Activité non vérifiée';
  const stateTxt = a.banned ? 'COMPTE BANNI après vente' : 'Compte sain (non banni)';
  const orderTxt = a.eldorado_order_id ? ` · Commande #${escapeHtml(a.eldorado_order_id)}` : '';
  const soldDateTxt = a.sold_at ? ` · Vendu le ${escapeHtml(String(a.sold_at).slice(0, 16).replace('T', ' '))}` : '';
  banner.innerHTML = `
    <div>
      <strong>${escapeHtml(stateTxt)}</strong>${orderTxt}${soldDateTxt}<br />
      <span class="sub">${escapeHtml(actTxt)}${a.best_elo ? ` · ${escapeHtml(a.ratings_line || '')}` : ''}</span>
    </div>
    <div style="display:flex; gap:8px; align-items:center;">
      ${memberUrl ? `<a class="btn" href="${escapeHtml(memberUrl)}" target="_blank" rel="noopener noreferrer">Voir profil Chess.com ↗</a>` : ''}
    </div>
  `;
}

function renderSoldTracker() {
  const box = $('soldList');
  if (!box) return;
  const sold = (stateData?.accounts || []).filter((a) => a.status === 'sold');
  const q = $('soldSearch').value.trim().toLowerCase();
  const status = $('soldFilter').value;
  const accounts = sold.filter((a) =>
    (!status || (status === 'banned') === !!a.banned) &&
    (!q || [a.username, a.label, a.chess_email, a.eldorado_order_id].some((v) =>
      String(v || '').toLowerCase().includes(q))));
  $('soldCountBadge').textContent = q || status ? accounts.length + ' / ' + sold.length : String(sold.length);
  if (!accounts.length) {
    box.innerHTML = sold.length ? '<div class="sub">Aucune vente pour ce filtre.</div>' :
      '<div class="sub">Aucun compte vendu pour le moment.</div>';
    return;
  }
  box.innerHTML = accounts
    .map((a) => {
      const memberUrl = a.profile_url || (a.username ? `https://www.chess.com/member/${encodeURIComponent(a.username)}` : '');
      const statusBadge = a.banned
        ? '<span class="badge-ban">BANNI</span>'
        : '<span class="badge-elo">ACTIF</span>';
      const orderPart = a.eldorado_order_id ? ` · Commande #${a.eldorado_order_id}` : '';
      const datePart = a.sold_at ? ` · Vendu ${String(a.sold_at).slice(0, 10)}` : '';
      const actPart = a.last_online ? ` · En ligne : ${fmtRelativeTs(a.last_online)}` : '';
      return `
        <div class="sold-row ${a.banned ? 'banned' : ''}">
          <div>
            <div class="sold-row-title">
              <span>${escapeHtml(a.username || a.label)}</span>
              ${statusBadge}
              <span class="sub">${escapeHtml(a.best_elo ? `${a.best_mode} ${a.best_elo}` : '')}</span>
            </div>
            <div class="sold-row-meta">${escapeHtml(a.chess_email || 'Email inconnu')}${escapeHtml(orderPart)}${escapeHtml(datePart)}${escapeHtml(actPart)}</div>
          </div>
          <div style="display:flex; gap:6px; align-items:center;">
            ${memberUrl ? `<a class="btn" href="${escapeHtml(memberUrl)}" target="_blank" rel="noopener noreferrer">Voir profil Chess.com ↗</a>` : ''}
            <button class="btn" type="button" onclick="selectFromSold('${escapeHtml(a.profile_id)}')">Fiche</button>
          </div>
        </div>
      `;
    })
    .join('');
}

function selectFromSold(pid) {
  selectedPid = pid;
  const accounts = stateData?.accounts || [];
  const cur = accounts.find((x) => x.profile_id === pid);
  if (cur) {
    if ($('accFilterSel')) {
      $('accFilterSel').value = cur.status === 'sold' ? 'sold' : (cur.banned ? 'banned' : 'all');
    }
    $('accSearchInput').value = '';
    const flt = $('accFilterSel')?.value || 'all';
    const idx = accounts.filter((a) => _matchesSaleAccFilter(a, '', flt)).findIndex((x) => x.profile_id === pid);
    if (idx >= 0) accPage = Math.floor(idx / ACC_PAGE_SIZE) + 1;
    fillAccountForm(cur);
  }
  renderAccSidebar();
  switchTab('sell');
  const list = $('accList');
  const item = list.querySelector('.active');
  if (item) list.scrollTop += item.getBoundingClientRect().top - list.getBoundingClientRect().top;
}

function _syncMarketplaceGuards(a) {
  if (!a) return;
  const eSt = String(a.status || 'ready').toLowerCase();
  const gSt = String(a.g2g_status || 'ready').toLowerCase();
  const gBanner = $('g2gGuardBanner');
  const gPubBtn = $('btnPublishG2g');
  const elLock = String(a.g2g_lock_reason || '');
  if (gBanner) {
    if (a.banned) {
      gBanner.style.display = 'flex';
      gBanner.classList.add('banned');
      gBanner.innerHTML = '<div><strong>Compte banni — publication G2G bloquée</strong></div><button class="btn" type="button" onclick="selectNextG2gAccount()">Prochain compte libre G2G →</button>';
    } else if (eSt === 'listed' || eSt === 'sold' || elLock) {
      gBanner.style.display = 'flex';
      gBanner.classList.add('banned');
      gBanner.innerHTML = `<div><strong>Exclusivité Eldorado :</strong> ${escapeHtml(elLock || (eSt === 'sold' ? 'Compte déjà Vendu sur Eldorado.' : 'Compte déjà En vente sur Eldorado — bloqué pour G2G.'))}</div><button class="btn" type="button" onclick="selectNextG2gAccount()">Prendre compte libre G2G →</button>`;
    } else if (gSt === 'listed' || gSt === 'sold') {
      gBanner.style.display = 'flex';
      gBanner.classList.remove('banned');
      gBanner.innerHTML = `<div><strong>${gSt === 'sold' ? 'Vendu sur G2G' : 'En vente sur G2G'} :</strong> verrouillé — ne sera jamais publié sur Eldorado.</div>`;
    } else {
      gBanner.style.display = 'none';
    }
  }
  if (gPubBtn) {
    gPubBtn.disabled = !!(a.banned || eSt === 'listed' || eSt === 'sold' || gSt === 'sold' || elLock);
  }

  const elLockBanner = $('eldoradoG2gLockBanner');
  const elPubBtn = $('btnPublishBrowser');
  const elApiBtn = $('btnPublishApi');
  const g2gLock = String(a.eldorado_lock_reason || '');
  const lockedByG2g = (gSt === 'listed' || gSt === 'sold') && !!g2gLock;
  if (elLockBanner) {
    if (lockedByG2g || gSt === 'listed' || gSt === 'sold') {
      elLockBanner.style.display = 'flex';
      elLockBanner.innerHTML = `<div><strong>Exclusivité G2G :</strong> ${escapeHtml(g2gLock || (gSt === 'sold' ? 'Compte déjà Vendu sur G2G.' : 'Compte déjà En vente sur G2G — publication Eldorado bloquée.'))}</div>`;
    } else {
      elLockBanner.style.display = 'none';
    }
  }
  if (elPubBtn) elPubBtn.disabled = !!(gSt === 'listed' || gSt === 'sold');
  if (elApiBtn) elApiBtn.disabled = !!(gSt === 'listed' || gSt === 'sold');
}

function syncLiveAccountStatusFields(a) {
  if (!a) return;
  const active = document.activeElement;
  const stSel = $('accStatus');
  if (stSel && active !== stSel) {
    const srvStatus = a.vault_status || 'ready';
    if (stSel.value !== srvStatus) stSel.value = srvStatus;
  }
  const ordInp = $('accOrderId');
  if (ordInp && active !== ordInp) {
    const srvOrd = a.eldorado_order_id || '';
    if (ordInp.value !== srvOrd) ordInp.value = srvOrd;
  }
  const gStSel = $('g2gStatus');
  if (gStSel && active !== gStSel) {
    const srvG = a.g2g_status || 'ready';
    if (gStSel.value !== srvG) gStSel.value = srvG;
  }
  const bBtn = $('btnToggleBan');
  if (bBtn) {
    bBtn.textContent = a.banned ? 'Retirer le BAN' : 'Marquer Banni (BAN)';
    bBtn.style.borderColor = a.banned ? '#22c55e' : '#ef4444';
  }
  _syncMarketplaceGuards(a);
  updateAccountSummary();
}

function fillAccountForm(a) {
  maskFields();
  if ($('selTitle')) $('selTitle').textContent = `${a.username || a.label} (${a.profile_id})`;
  const selElo = $('selElo');
  if (selElo) {
    selElo.textContent = a.banned ? 'COMPTE BANNI' : (a.ratings_line || '');
    selElo.className = a.banned ? 'badge-ban' : 'badge-elo';
  }
  const linkEl = $('selMemberLink');
  if (linkEl) {
    const u = a.profile_url || (a.username ? `https://www.chess.com/member/${encodeURIComponent(a.username)}` : '');
    if (u) {
      linkEl.href = u;
      linkEl.style.display = 'inline-block';
    } else {
      linkEl.style.display = 'none';
    }
  }
  renderSoldBanner(a);
  $('accChessLogin').value = a.chess_login || '';
  $('accEmail').value = a.chess_email || '';
  $('accChessPw').value = a.chess_password || '';
  $('accMailPw').value = a.mail_password || '';
  const inferred = inferProviderFromEmail(a.chess_email || '');
  const provId = a.mail_provider || inferred || (stateData?.eldorado?.default_mail_provider || 'outlook');
  const provSpec = PROVIDER_MAP[provId] || PROVIDER_MAP.outlook;
  if ($('accMailProviderSel')) {
    $('accMailProviderSel').value = PROVIDER_MAP[provId] ? provId : 'custom';
  }
  const provUrl = a.mail_provider_url || provSpec.url;
  $('accMailProvider').value = provUrl;
  $('accAdditionalInfo').value = a.additional_info || provUrl;
  if ($('accOAuthTag')) {
    $('accOAuthTag').textContent = a.has_auth_token ? '(OAuth2 + UUID liés)' : '';
  }
  if ($('mailStatusPill')) {
    $('mailStatusPill').style.display = 'none';
    $('mailStatusPill').textContent = '';
    $('mailStatusPill').className = 'pill';
  }
  if ($('btnOpenWebmail')) {
    $('btnOpenWebmail').textContent = `Ouvrir ${provSpec.label} (2FA)`;
  }
  if ($('btnToggleBan')) {
    const bBtn = $('btnToggleBan');
    bBtn.textContent = a.banned ? 'Retirer le BAN' : 'Marquer Banni (BAN)';
    bBtn.style.borderColor = a.banned ? '#22c55e' : '#ef4444';
  }
  $('accOrigEmail').value = a.original_email || 'Yes';
  $('accStatus').value = a.vault_status || 'ready';
  $('accPrice').value = a.price ?? 19.99;
  $('accDelivery').value = a.delivery_type || 'instant';
  $('accTitle').value = a.title || '';
  $('accDesc').value = a.description || '';
  _loadedFormSig = {
    pid: a.profile_id || '',
    title: ($('accTitle').value || '').trim(),
    desc: ($('accDesc').value || '').trim(),
    price: Number($('accPrice').value || 0).toFixed(2),
  };
  if ($('accOrderId')) $('accOrderId').value = a.eldorado_order_id || '';
  updateAccountSummary();
  if ($('prepAccBadge')) $('prepAccBadge').textContent = a.username || a.label || '';
  if ($('prepEmail')) $('prepEmail').value = a.chess_email || '';
  if ($('prepPw')) $('prepPw').value = a.chess_password || '';
  if ($('prepProviderSel') && PROVIDER_MAP[provId]) $('prepProviderSel').value = provId;
  fillG2gForm(a);
}

function fillG2gForm(a) {
  if (!a) return;
  if ($('g2gSelTitle')) $('g2gSelTitle').textContent = `G2G · ${a.username || a.label} (${a.profile_id})`;
  if ($('g2gSelElo')) {
    $('g2gSelElo').textContent = a.banned ? 'COMPTE BANNI' : (a.ratings_line || '');
    $('g2gSelElo').className = a.banned ? 'badge-ban' : 'badge-elo';
  }
  if ($('g2gStatus')) $('g2gStatus').value = a.g2g_status || 'ready';
  if ($('g2gPrice')) $('g2gPrice').value = a.g2g_price ?? a.price ?? 19.99;
  if ($('g2gOrderId')) $('g2gOrderId').value = a.g2g_order_id || '';
  if ($('g2gTitle')) $('g2gTitle').value = (a.g2g_title || a.title || '').slice(0, 128);
  if ($('g2gDesc')) $('g2gDesc').value = a.g2g_description || a.description || '';
  if ($('g2gDeliveryPayload')) $('g2gDeliveryPayload').value = a.g2g_delivery_payload || '';
  _syncMarketplaceGuards(a);
}

function onAccEmailInput() {
  const email = $('accEmail').value.trim();
  const inferred = inferProviderFromEmail(email);
  if (!inferred) return;
  const spec = PROVIDER_MAP[inferred];
  if (!spec) return;
  const selVal = $('accMailProviderSel')?.value || 'auto';
  if (selVal === 'auto' || selVal !== 'custom') {
    if ($('accMailProviderSel')) $('accMailProviderSel').value = inferred;
    const curUrl = ($('accMailProvider').value || '').trim().toLowerCase();
    const curInfo = ($('accAdditionalInfo').value || '').trim().toLowerCase();
    const isDefaultOrStale = !curUrl || Object.values(PROVIDER_MAP).some((p) => curUrl === p.url.toLowerCase() || (p.domain && curUrl.includes(p.domain)));
    if (isDefaultOrStale) {
      $('accMailProvider').value = spec.url;
      if (!curInfo || curInfo === curUrl || curInfo.includes('proton.me') && inferred !== 'proton') {
        $('accAdditionalInfo').value = spec.url;
      }
    }
    if ($('btnOpenWebmail')) $('btnOpenWebmail').textContent = `Ouvrir ${spec.label} (2FA)`;
  }
}

function onAccProviderSelect() {
  const sel = $('accMailProviderSel')?.value || 'auto';
  const email = $('accEmail').value.trim();
  const spec = resolveUiProvider(email, sel);
  if (sel !== 'custom' && spec) {
    const prevUrl = $('accMailProvider').value.trim();
    $('accMailProvider').value = spec.url;
    if (!$('accAdditionalInfo').value.trim() || $('accAdditionalInfo').value.trim() === prevUrl) {
      $('accAdditionalInfo').value = spec.url;
    }
    if ($('btnOpenWebmail')) $('btnOpenWebmail').textContent = `Ouvrir ${spec.label} (2FA)`;
  }
}

function renderLogs(logs) {
  const box = $('logsBox');
  if (!box) return;
  box.innerHTML =
    logs.map((l) => `<div class="log-${escapeHtml(l.kind || 'info')}">[${escapeHtml(l.time)}] ${escapeHtml(l.message)}</div>`).join('')
    || '<div class="sub">Aucune action pour le moment.</div>';
  box.scrollTop = box.scrollHeight;
}

async function saveAccount() {
  if (!selectedPid) return;
  const cur = (stateData?.accounts || []).find((x) => x.profile_id === selectedPid);
  const titleVal = $('accTitle').value.trim();
  const descVal = $('accDesc').value.trim();
  const priceNum = parseFloat($('accPrice').value || '19.99');
  const priceStr = Number.isFinite(priceNum) ? priceNum.toFixed(2) : '';
  const samePid = _loadedFormSig.pid === selectedPid;
  const autoTitlePat = /chess\s+account.*(?:blitz|bullet|rapid|unrated)/i.test(titleVal);
  const manualTitleLock = cur?.manual_title_lock ? (titleVal === _loadedFormSig.title || !autoTitlePat) : (samePid && titleVal !== _loadedFormSig.title && !autoTitlePat);
  const manualDescLock = cur?.manual_desc_lock ? (descVal === _loadedFormSig.desc) : (samePid && descVal !== _loadedFormSig.desc && !descVal.includes('Chess.com Account |'));
  const manualPriceLock = cur?.manual_price_lock ? (priceStr === _loadedFormSig.price) : (samePid && priceStr !== _loadedFormSig.price);
  const res = await api('/api/account/save', {
    profile_id: selectedPid,
    username: cur?.username || '',
    chess_login: $('accChessLogin').value.trim(),
    chess_email: $('accEmail').value.trim(),
    chess_password: $('accChessPw').value,
    mail_password: $('accMailPw').value,
    mail_provider: $('accMailProviderSel') ? $('accMailProviderSel').value : 'auto',
    mail_provider_url: $('accMailProvider').value.trim(),
    additional_info: $('accAdditionalInfo').value.trim(),
    original_email: $('accOrigEmail').value,
    status: $('accStatus').value,
    price: priceNum,
    delivery_type: $('accDelivery').value,
    title: titleVal,
    description: descVal,
    manual_title_lock: !!manualTitleLock,
    manual_desc_lock: !!manualDescLock,
    manual_price_lock: !!manualPriceLock,
    eldorado_order_id: $('accOrderId') ? $('accOrderId').value.trim() : '',
  });
  if (res.ok) {
    _loadedFormSig = { pid: selectedPid, title: titleVal, desc: descVal, price: priceStr };
  }
  if (res.ok && res.eldorado_offer_removed) {
    toast('Compte marqué Vendu et annonce supprimée d’Eldorado !');
  } else if (res.ok && res.eldorado_remove && res.eldorado_remove.error) {
    toast(`Vendu enregistré, mais retrait Eldorado échoué : ${res.eldorado_remove.error}`);
  } else {
    toast(res.ok ? 'Identifiants et annonce enregistrés !' : (res.error || 'Erreur'));
  }
  await refreshState(true);
}

async function toggleAccountBan() {
  if (!selectedPid) return;
  const cur = (stateData?.accounts || []).find((x) => x.profile_id === selectedPid);
  const nextBan = !cur?.banned;
  const res = await api('/api/account/ban', {
    profile_id: selectedPid,
    banned: nextBan,
    reason: nextBan ? 'manual_ban' : '',
  });
  if (res.ok) {
    toast(nextBan ? 'Compte marqué Banni (BAN) !' : 'Statut Banni retiré.');
  } else {
    toast(res.error || 'Erreur changement statut BAN');
  }
  await refreshState(false);
}

async function setAccountStatus(st) {
  if (!selectedPid) return;
  $('accStatus').value = st;
  await saveAccount();
}

async function regenDraft() {
  if (!selectedPid) return;
  const res = await api('/api/draft/generate', { profile_id: selectedPid });
  if (res.ok && res.draft) {
    $('accTitle').value = res.draft.title;
    $('accDesc').value = res.draft.description;
    if (res.draft.price !== undefined && $('accPrice')) {
      $('accPrice').value = Number(res.draft.price).toFixed(2);
    }
    _loadedFormSig = {
      pid: selectedPid,
      title: String(res.draft.title || '').trim(),
      desc: String(res.draft.description || '').trim(),
      price: $('accPrice') ? Number($('accPrice').value || 0).toFixed(2) : '',
    };
    const cur = (stateData?.accounts || []).find((x) => x.profile_id === selectedPid);
    if (cur) {
      cur.manual_title_lock = false;
      cur.manual_desc_lock = false;
      cur.manual_price_lock = false;
    }
    toast('Titre, description et prix régénérés depuis ton ELO !');
  }
}

function copyDelivery() {
  const cur = (stateData?.accounts || []).find((x) => x.profile_id === selectedPid);
  const txt = [
    `Chess.com Username: ${cur?.username || ''}`,
    `Chess.com Login: ${$('accChessLogin').value.trim() || $('accEmail').value.trim()}`,
    `Chess.com Email: ${$('accEmail').value.trim()}`,
    `Chess.com Password: ${$('accChessPw').value}`,
    `Email Password: ${$('accMailPw').value || $('accChessPw').value}`,
    `Email Provider: ${$('accMailProvider').value.trim()}`,
  ].join('\n');
  navigator.clipboard.writeText(txt).then(() => toast('Bloc livraison copié !'));
}

function switchTab(name) {
  const selected = $('tabBtn' + name[0].toUpperCase() + name.slice(1));
  if (!selected) return;
  if (name === 'g2g' && activeMarketplace !== 'g2g') {
    activeMarketplace = 'g2g';
    _syncMarketplaceChrome();
    const cur = (stateData?.accounts || []).find((x) => x.profile_id === selectedPid);
    if (!cur || !_isAccountG2gEligible(cur)) {
      const best = _findBestG2gAccount();
      if (best) {
        selectedPid = best.profile_id;
        fillAccountForm(best);
      }
    }
    accPage = 1;
    renderAccSidebar();
  } else if (name === 'sell' && activeMarketplace !== 'eldorado') {
    activeMarketplace = 'eldorado';
    _syncMarketplaceChrome();
    accPage = 1;
    renderAccSidebar();
  }
  maskFields();
  document.querySelectorAll('.tab-btn').forEach((button) => {
    const active = selected === button;
    $(button.getAttribute('aria-controls')).style.display = active ? 'block' : 'none';
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', String(active));
  });
  // The sticky tab bar itself stays at y=0 even after a long scroll.
  const main = selected.closest('main');
  if (main.getBoundingClientRect().top < 0) main.scrollIntoView({ block: 'start' });
  if (name === 'sell') updateAccountSummary();
}

function updateAccountSummary() {
  const missing = !$('accEmail').value.trim() || !$('accChessPw').value;
  $('accountSummary').textContent = missing ? 'À compléter' : $('accEmail').value;
  $('accountSummary').classList.toggle('missing', missing);
}

function renderReserveList() {
  const resData = stateData?.reserve || {};
  const st = resData.stats || {};
  if ($('resStatsBadge')) {
    $('resStatsBadge').textContent = `${st.available || 0} dispo · ${st.in_progress || 0} en cours · ${st.created || 0} prêts · ${st.failed || 0} échecs`;
  }
  const box = $('resList');
  if (!box) return;
  const flt = $('resFilter') ? $('resFilter').value : '';
  const rows = (resData.entries || []).filter((r) => !flt || r.status === flt);
  const inProg = (resData.entries || []).find((r) => r.status === 'in_progress');
  if (!inProg || inProg.id !== lastReservedId) showActivePasswords(false);
  $('toggleActivePasswords').hidden = !inProg;
  if (inProg) lastReservedId = inProg.id;
  if ($('resActiveBanner')) {
    if (inProg) {
      $('resActiveBanner').innerHTML =
        `<div><strong>En cours (#${escapeHtml(inProg.id)})</strong> · Profil <code>${escapeHtml(inProg.profile_id || 'nouveau')}</code></div>` +
        `<div style="margin-top:4px;font-family:monospace;font-size:12px;line-height:1.5">` +
        `Email : <strong>${escapeHtml(inProg.email || '')}</strong> · ` +
        `MDP Chess : <strong class="private-value">${escapeHtml(inProg.chess_password || '')}</strong> · ` +
        `MDP Mail : <strong class="private-value">${escapeHtml(inProg.email_password || '')}</strong>` +
        (inProg.chess_username ? ` · Pseudo : <strong>@${escapeHtml(inProg.chess_username)}</strong>` : '') +
        `</div>`;
    } else {
      $('resActiveBanner').textContent = 'Aucune réservation active (`in_progress`).';
    }
  }
  box.innerHTML =
    rows
      .map((r) => {
        const cls =
          r.status === 'created' || r.status === 'delivered_eldorado'
            ? 'log-ok'
            : (r.status === 'failed' || r.queue_state === 'banned' ? 'log-err' : (r.status === 'in_progress' ? 'log-warn' : 'log-info'));
        const tokTag = r.has_auth_token ? ' · OAuth2' : '';
        const provTag = r.mail_provider ? ` · ${r.mail_provider}` : '';
        const qTag = r.queue_state && r.queue_state !== 'idle' ? ` · ${r.queue_state}` : '';
        const extra = (r.chess_username ? ` · @${r.chess_username}` : (r.failure_reason ? ` · ${r.failure_reason}` : '')) + provTag + tokTag + qTag;
        return `<div class="${cls}">[#${escapeHtml(r.id)}] [${escapeHtml(r.status)}] ${escapeHtml(r.email)}${escapeHtml(extra)}</div>`;
      })
      .join('') || '<div class="sub">Réserve vide pour ce filtre.</div>';
  const failedRows = (resData.entries || []).filter((r) => r.status === 'failed');
  if ($('resFailedCount')) $('resFailedCount').textContent = `(${failedRows.length})`;
  if ($('resFailedList')) {
    $('resFailedList').innerHTML =
      failedRows
        .map((r) => `<div class="log-err">[#${escapeHtml(r.id)}] ${escapeHtml(r.email)} — ${escapeHtml(r.failure_reason || 'échec')}</div>`)
        .join('') || '<div class="sub">Aucun e-mail mis de côté pour le moment.</div>';
  }
}

async function resVerifyTokens() {
  toast('Vérification des tokens Outlook disponibles en cours...');
  const r = await api('/api/reserve/verify_tokens', {});
  if (r.ok) {
    toast(`Tokens vérifiés : ${r.valid}/${r.checked} OK · ${r.blocked} bloqué(s) mis de côté.`);
    await refreshState(true);
  } else {
    toast(r.error || 'Erreur vérification tokens');
  }
}

async function resRecheckBlocked() {
  toast('Re-test des e-mails mis de côté via Outlook REST v2...');
  const r = await api('/api/reserve/recheck_blocked', {});
  if (r.ok) {
    toast(`Re-test terminé : ${r.restored}/${r.checked} restauré(s) en Dispo (${r.still_bad} toujours bloqués).`);
    await refreshState(true);
  } else {
    toast(r.error || 'Erreur re-test');
  }
}

async function resCancelCreation() {
  const entries = stateData?.reserve?.entries || [];
  const target = entries.find((r) => r.status === 'in_progress') || entries.find((r) => r.id === lastReservedId);
  const r = await api('/api/reserve/cancel', { entry_id: target ? target.id : 0 });
  toast(r.ok ? 'Création coupée.' : (r.error || 'Erreur arrêt'));
  await refreshState(true);
}

function _bindSaleTextPicker(pickerId, targetId, label) {
  const p = $(pickerId);
  const ta = $(targetId);
  const loadObj = async (f) => {
    if (!f || !ta) return;
    const txt = await f.text();
    const prev = (ta.value || '').trim();
    ta.value = prev ? `${prev}\n${txt.trim()}` : txt.trim();
    const cnt = txt.split(/\r?\n/).filter((x) => x.trim()).length;
    toast(`${label} chargé (${cnt} ligne(s)).`);
  };
  if (p) {
    p.addEventListener('change', async (e) => {
      const f = e.target?.files?.[0];
      if (f) await loadObj(f);
      p.value = '';
    });
  }
  if (ta) {
    ta.addEventListener('dragover', (e) => e.preventDefault());
    ta.addEventListener('drop', async (e) => {
      e.preventDefault();
      const f = e.dataTransfer?.files?.[0];
      if (f) await loadObj(f);
    });
  }
}
_bindSaleTextPicker('resSaleFilePicker', 'resImportTxt', 'Fichier e-mails');
_bindSaleTextPicker('resSaleBlocklistPicker', 'resBlocklistTxt', 'Fichier blocklist');

async function resImportEmails() {
  const raw = ($('resImportTxt')?.value || '').trim();
  const blk = ($('resBlocklistTxt')?.value || '').trim();
  if (!raw && !blk) {
    toast('Colle ou charge d’abord un .txt d’e-mails ou une blocklist.');
    return;
  }
  toast('Importation & vérification automatique des mails en cours...');
  const r = await api('/api/reserve/import', { raw_text: raw, blocklist_text: blk, auto_verify: true });
  if (r.ok) {
    if ($('resImportTxt')) $('resImportTxt').value = '';
    if ($('resBlocklistTxt')) $('resBlocklistTxt').value = '';
    let msg = `Importé : +${r.added} ajouté(s), ${r.skipped_duplicate} doublon(s), ${r.skipped_invalid} invalide(s)`;
    if (r.skipped_blocklist) msg += `, ${r.skipped_blocklist} blocklist`;
    if (r.blocklist) msg = `Blocklist : +${r.blocklist.added} règle(s), ${r.blocklist.quarantined_available} dispo mis de côté`;
    if (r.verify) msg += ` · Tri auto : ${r.verify.valid}/${r.verify.checked} OK, ${r.verify.blocked} bloqué(s)`;
    toast(msg + '.');
  } else {
    toast(r.error || 'Erreur import');
  }
  await refreshState(true);
}

async function resReserveAndOpen() {
  const cd = parseFloat($('resCooldown')?.value || '5');
  toast('Création d’un profil vierge + ouverture Chess.com /register...');
  const r = await api('/api/reserve/start', {
    profile_id: '',
    cooldown_sec: isNaN(cd) ? 5 : cd,
    username: '',
  });
  if (r.ok && r.entry) {
    lastReservedId = r.entry.id;
    if (r.profile_id) selectedPid = r.profile_id;
    toast(`Réservé #${r.entry.id} (${r.entry.email}) sur un nouveau profil Chrome vierge !`);
    await refreshState(false);
  } else {
    toast(r.error || 'Impossible de réserver');
    await refreshState(true);
  }
}

async function resConfirmCreated() {
  const entries = stateData?.reserve?.entries || [];
  const target = entries.find((r) => r.status === 'in_progress') || entries.find((r) => r.id === lastReservedId);
  if (!target) {
    toast('Aucune entrée in_progress à valider.');
    return;
  }
  const defaultUser = (stateData?.accounts || []).find((x) => x.profile_id === (target.profile_id || selectedPid))?.username || '';
  const uname = prompt(`Pseudo Chess.com créé pour ${target.email} :`, defaultUser);
  if (!uname) return;
  const r = await api('/api/reserve/complete', {
    entry_id: target.id,
    profile_id: target.profile_id || selectedPid || '',
    chess_username: uname.trim(),
  });
  toast(r.ok ? `Compte @${uname.trim()} enregistré et lié pour Eldorado !` : (r.error || 'Erreur validation'));
  await refreshState(false);
}

async function resMarkFailed() {
  const entries = stateData?.reserve?.entries || [];
  const target = entries.find((r) => r.status === 'in_progress') || entries.find((r) => r.id === lastReservedId);
  if (!target) {
    toast('Aucune entrée in_progress à marquer en échec.');
    return;
  }
  const reason = prompt(`Raison de l'échec pour ${target.email} :`, 'captcha_required');
  if (!reason) return;
  const r = await api('/api/reserve/fail', { entry_id: target.id, reason: reason.trim() });
  toast(r.ok ? `Entrée #${target.id} marquée failed (${reason.trim()}).` : (r.error || 'Erreur'));
  await refreshState(true);
}

async function resExportReady(fmt) {
  const r = await fetch(`/api/reserve/export?format=${encodeURIComponent(fmt || 'text')}&token=${encodeURIComponent(TOKEN)}`);
  const txt = await r.text();
  if (navigator.clipboard && txt) await navigator.clipboard.writeText(txt).catch(() => {});
  toast('Comptes prêts (avec mot de passe e-mail) copiés !');
}

function copyText(txt, okMsg) {
  if (!txt || txt === '—') return;
  navigator.clipboard.writeText(txt).then(() => toast(okMsg || 'Copié !'));
}

async function prepGenerateAll() {
  const chars = 'abcdefghjkmnpqrstuvwxyz23456789';
  const pwChars = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789';
  const syms = '!@#$';
  const a1 = new Uint32Array(9);
  const a2 = new Uint32Array(14);
  const a3 = new Uint32Array(1);
  crypto.getRandomValues(a1);
  crypto.getRandomValues(a2);
  crypto.getRandomValues(a3);
  const selProv = $('prepProviderSel')?.value || stateData?.eldorado?.default_mail_provider || 'outlook';
  const spec = PROVIDER_MAP[selProv] || PROVIDER_MAP.outlook;
  const userPart = 'ch' + Array.from(a1, (x) => chars[x % chars.length]).join('');
  const email = `${userPart}@${spec.domain}`;
  const pw = Array.from(a2, (x) => pwChars[x % pwChars.length]).join('') + syms[a3[0] % syms.length];
  $('prepEmail').value = email;
  $('prepPw').value = pw;
  $('accEmail').value = email;
  $('accChessLogin').value = email;
  $('accChessPw').value = pw;
  $('accMailPw').value = pw;
  if ($('accMailProviderSel')) $('accMailProviderSel').value = spec.id;
  $('accMailProvider').value = spec.url;
  $('accAdditionalInfo').value = spec.url;
  await saveAccount();
  toast(`Préparé (${spec.label}) : ${email}`);
}

async function openMailSignup() {
  const email = $('prepEmail').value.trim() || $('accEmail').value.trim();
  const pw = $('prepPw').value || $('accMailPw').value || $('accChessPw').value;
  const selProv = $('prepProviderSel')?.value || stateData?.eldorado?.default_mail_provider || 'outlook';
  const spec = resolveUiProvider(email, selProv);
  if (!email || !pw) {
    toast('Renseigne ou génère d\'abord les identifiants.');
    return;
  }
  const userPart = email.split('@')[0] || email;
  if (navigator.clipboard) {
    navigator.clipboard.writeText(userPart).catch(() => {});
  }
  toast(`Ouverture inscription ${spec.label}...`);
  const res = await api('/api/mail/signup', { email, password: pw, mail_provider: spec.id });
  toast(res.ok ? `${spec.label} ouvert ! Identifiant "${userPart}" copié.` : (res.error || `Erreur ouverture ${spec.label}`));
  await refreshState(true);
}
const openProtonSignup = openMailSignup;

async function openChessRegister(mode) {
  if (!selectedPid) return;
  toast('Ouverture Chess.com...');
  await api('/api/chesscom/open', {
    profile_id: selectedPid,
    mode: mode || 'register',
    email: $('prepEmail').value.trim() || $('accEmail').value.trim(),
    password: $('prepPw').value || $('accChessPw').value,
  });
}

async function readWebmailCode() {
  const email = $('prepEmail').value.trim() || $('accEmail').value.trim();
  const selProv = $('prepProviderSel')?.value || $('accMailProviderSel')?.value || '';
  toast('Lecture du code (Webmail / Outlook OAuth)...');
  const res = await api('/api/mail/read_code', {
    profile_id: selectedPid || '',
    email,
    mail_provider: selProv,
  });
  if (res.ok) {
    $('detectedCodeVal').textContent = res.code || res.link || '—';
    toast(res.code ? `Code trouvé : ${res.code}` : 'Lien trouvé !');
  } else {
    toast(res.error || 'Aucun code trouvé');
  }
}
const readProtonCode = readWebmailCode;

async function saveImapConfig() {
  await api('/api/eldorado/save', {
    imap_host: $('imapHost').value.trim(),
    imap_email: $('imapEmail').value.trim(),
    imap_password: $('imapPw').value,
  });
  toast('Config IMAP enregistrée !');
}

async function readImapCode() {
  await saveImapConfig();
  toast('Lecture des mails IMAP...');
  const res = await api('/api/imap/read_code', {});
  if (res.ok && res.code) {
    $('detectedCodeVal').textContent = res.code;
    toast(`Code IMAP trouvé : ${res.code}`);
  } else {
    toast(res.error || 'Aucun code trouvé');
  }
}

async function readChessEmail() {
  if (!selectedPid) return;
  toast("Lecture de l'email depuis Chess.com...");
  const res = await api('/api/account/read_email', { profile_id: selectedPid });
  if (res.ok && res.email) {
    $('accEmail').value = res.email;
    $('accChessLogin').value = res.email;
    if (res.provider_url) {
      $('accMailProvider').value = res.provider_url;
      $('accAdditionalInfo').value = res.provider_url;
    }
    toast(`Email lu : ${res.email}`);
    await refreshState(true);
  } else {
    toast(res.error || 'Email non trouvé');
  }
}

function genStrongPassword() {
  const chars = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789';
  const syms = '!@#$';
  const arr = new Uint32Array(14);
  const sArr = new Uint32Array(1);
  crypto.getRandomValues(arr);
  crypto.getRandomValues(sArr);
  const pw = Array.from(arr, (x) => chars[x % chars.length]).join('') + syms[sArr[0] % syms.length];
  $('accChessPw').value = pw;
  if (!$('accMailPw').value.trim()) {
    $('accMailPw').value = pw;
  }
  toast('Mot de passe fort généré pour Chess.com (mot de passe e-mail existant conservé) !');
}

async function openWebmail() {
  const email = $('accEmail').value.trim() || $('prepEmail').value.trim();
  const selProv = $('accMailProviderSel')?.value || '';
  const customUrl = $('accMailProvider').value.trim();
  const spec = resolveUiProvider(email, selProv);
  toast(`Ouverture ${spec.label} (:9233)...`);
  const res = await api('/api/mail/open', {
    email,
    password: $('accMailPw').value || $('prepPw').value || $('accChessPw').value,
    mail_provider: selProv,
    provider_url: customUrl,
  });
  if (!res.ok) toast(res.error || `Erreur ouverture ${spec.label}`);
}
const openProtonMail = openWebmail;

async function saveEldorado(testToken) {
  const res = await api('/api/eldorado/save', {
    client_id: $('elClientId').value.trim(),
    client_secret: $('elClientSecret').value.trim(),
    default_price: parseFloat($('elDefPrice').value || '19.99'),
    currency: $('elCurrency').value,
    default_mail_provider: $('elDefProvider') ? $('elDefProvider').value : 'outlook',
    auto_publish: $('elAutoPublish').checked,
    test_token: !!testToken,
  });
  if (res.token_result && res.token_result.ok) {
    toast('API connectée : Token JWT actif !');
  } else if (res.token_result && res.token_result.error) {
    toast(res.token_result.error);
  } else {
    toast('Réglages Eldorado enregistrés.');
  }
  await refreshState(true);
}

async function syncOrders() {
  toast('Synchronisation des commandes Eldorado...');
  const res = await api('/api/eldorado/sync_orders', {});
  if (res.ok) {
    toast(`Commandes synchronisées : ${res.updated_count || 0} compte(s) passés en Vendu (${res.orders_checked || 0} analysées).`);
    await refreshState(true);
  } else {
    toast(res.error || 'Impossible de synchroniser les commandes');
  }
}

async function openEldorado(dest) {
  toast('Ouverture de Chrome Eldorado...');
  await api('/api/eldorado/browser/open', { dest });
  setTimeout(() => refreshState(true), 1500);
}

async function syncSwagger() {
  toast('Lecture Swagger Eldorado en cours...');
  const res = await api('/api/eldorado/browser/swagger', {});
  toast(res.ok ? `${res.count} endpoints lus !` : (res.error || 'Échec Swagger'));
  await refreshState(true);
}

async function publishOffer() {
  await saveAccount();
  toast('Automatisation Chrome Eldorado lancée...');
  const res = await api('/api/eldorado/publish', {
    profile_id: selectedPid,
    auto_publish: $('elAutoPublish').checked,
  });
  toast(res.ok ? 'Annonce pré-remplie sur Eldorado.gg !' : (res.error || 'Vérifie Chrome Eldorado'));
  await refreshState(true);
}

async function openG2g(dest) {
  toast('Ouverture de Chrome G2G (:9235)...');
  const res = await api('/api/g2g/browser/open', { dest: dest || 'sell' });
  if (!res.ok) toast(res.error || 'Impossible d’ouvrir Chrome G2G');
  setTimeout(() => refreshState(true), 1500);
}

async function inspectG2gDom() {
  const res = await api('/api/g2g/browser/dom');
  if (!res.ok) {
    toast(res.error || 'Ouvre d’abord Chrome G2G (:9235)');
    return;
  }
  const nFields = Array.isArray(res.fields) ? res.fields.length : 0;
  toast(`Page G2G analysée : ${nFields} champ(s) détecté(s) (${res.url || ''})`);
}

async function saveG2gSettings(showToast = false) {
  const res = await api('/api/g2g/save', {
    auto_delivery: $('g2gAutoDelivery') ? $('g2gAutoDelivery').checked : true,
    requires_2fa: true,
    media_title: ($('g2gMediaTitle')?.value.trim() || 'Chesscom Account').replace(/chess\.com/gi, 'Chesscom'),
    media_url: $('g2gMediaUrl')?.value.trim() || '',
  });
  if (showToast) toast(res.ok ? 'Média & réglages G2G enregistrés !' : (res.error || 'Erreur G2G'));
  return !!res.ok;
}

function copyG2gLogoPath() {
  const p = window._g2gLocalLogoPath || '';
  if (!p) { toast('Chemin image introuvable.'); return; }
  navigator.clipboard.writeText(p).then(() => toast('Chemin copié : ' + p));
}

async function saveG2gAccount(skipRefresh = false) {
  if (!selectedPid) return false;
  const priceNum = parseFloat($('g2gPrice')?.value || '19.99');
  const res = await api('/api/g2g/account/save', {
    profile_id: selectedPid,
    g2g_status: $('g2gStatus')?.value || 'ready',
    g2g_price: Number.isFinite(priceNum) ? priceNum : 19.99,
    g2g_order_id: $('g2gOrderId')?.value.trim() || '',
    g2g_title: $('g2gTitle')?.value.trim() || '',
    g2g_description: $('g2gDesc')?.value.trim() || '',
    g2g_delivery_payload: $('g2gDeliveryPayload')?.value || '',
  });
  if (!skipRefresh) {
    toast(res.ok ? 'Fiche G2G enregistrée !' : (res.error || 'Erreur G2G'));
    await refreshState(true);
  } else if (!res.ok) {
    toast(res.error || 'Erreur G2G');
  }
  return !!res.ok;
}

async function setG2gAccountStatus(st) {
  if (!selectedPid || !$('g2gStatus')) return false;
  $('g2gStatus').value = st;
  return await saveG2gAccount();
}

function renderG2gTierGrid() {
  const host = $('g2gTierGrid');
  if (!host) return;
  const specs = Array.isArray(window._g2gTierSpecs) ? window._g2gTierSpecs : [];
  const offers = window._g2gTierOffers || {};
  if (host.contains(document.activeElement)) return;
  host.innerHTML = specs.map((sp) => {
    const key = sp.g2g_tier;
    const oid = String(offers[key] || '').trim();
    const isActive = Boolean(oid);
    const badge = isActive
      ? `<span style="font-size:10px;color:#34d399;font-weight:600;">● Active</span>`
      : `<span style="font-size:10px;color:#fbbf24;opacity:.9;">À créer</span>`;
    const primaryBtn = isActive
      ? `<a class="btn btn-primary" style="padding:3px 7px;font-size:11px;" href="https://www.g2g.com/offers/${encodeURIComponent(oid)}/stock/upload" target="_blank" rel="noopener">Stock ↗</a>`
      : `<button class="btn btn-primary" type="button" style="padding:3px 7px;font-size:11px;" onclick="prefillG2gTierOffer('${key}')">1. Créer fiche</button>`;
    const editBtn = isActive
      ? `<a class="btn" style="padding:3px 7px;font-size:11px;" href="https://www.g2g.com/offers/${encodeURIComponent(oid)}/edit" target="_blank" rel="noopener">Éditer ↗</a>`
      : '';
    const recreateBtn = isActive
      ? `<button class="btn" type="button" style="padding:3px 7px;font-size:11px;" onclick="prefillG2gTierOffer('${key}')" title="Ouvrir une nouvelle fiche vierge pour ce palier">Recréer</button>`
      : '';
    return `<div style="border:1px solid ${isActive ? 'rgba(52,211,153,0.28)' : 'rgba(255,255,255,0.08)'};border-radius:8px;padding:7px 9px;background:rgba(255,255,255,0.02);">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;gap:6px;">
        <strong style="font-size:12px;">${sp.label}</strong>
        <span style="display:flex;align-items:center;gap:6px;">${badge}<span style="font-size:11px;opacity:.75;">${Number(sp.g2g_price || 0).toFixed(2)} €</span></span>
      </div>
      <input data-g2g-tier="${key}" type="text" value="${oid}" placeholder="ID offre G… (vide = créer)" style="width:100%;font-size:11px;padding:4px 6px;margin-bottom:5px;" />
      <div style="display:flex;gap:4px;flex-wrap:wrap;">
        ${primaryBtn}${editBtn}${recreateBtn}
      </div>
    </div>`;
  }).join('');
}

async function saveG2gTierOffers() {
  const map = {};
  document.querySelectorAll('input[data-g2g-tier]').forEach((el) => {
    map[el.getAttribute('data-g2g-tier')] = el.value.trim().toUpperCase();
  });
  const res = await api('/api/g2g/save', { tier_offers: map });
  if (res.ok) {
    window._g2gTierOffers = (res.g2g && res.g2g.tier_offers) || map;
    renderG2gTierGrid();
    toast('IDs des 8 annonces groupées G2G enregistrés !');
  } else {
    toast(res.error || 'Erreur enregistrement IDs G2G');
  }
}

function renderG2gBulkCounts() {
  const host = $('g2gBulkCounts');
  if (!host) return;
  const scope = $('g2gBulkScope')?.value || 'reserved';
  const counts = (window._g2gBulkCounts && window._g2gBulkCounts[scope]) || {};
  const specs = Array.isArray(window._g2gTierSpecs) ? window._g2gTierSpecs : [];
  const pills = specs.map((sp) => {
    const n = Number(counts[sp.g2g_tier] || 0);
    const sty = n > 0
      ? 'background:rgba(52,211,153,0.14);border:1px solid rgba(52,211,153,0.35);color:#6ee7b7;'
      : 'background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.08);opacity:.6;';
    return `<span style="font-size:11px;padding:3px 8px;border-radius:999px;${sty}">${sp.label} : <strong>${n}</strong></span>`;
  });
  host.innerHTML = pills.join('');
}

function renderG2gBulkFiles() {
  const host = $('g2gBulkFilesList');
  const zipBtn = $('btnG2gBulkZip');
  if (!host) return;
  const m = window._g2gLastBulk || {};
  const files = Array.isArray(m.files) ? m.files : [];
  if (zipBtn) zipBtn.style.display = (m.batch_id && files.length) ? 'inline-flex' : 'none';
  if (!files.length) {
    host.innerHTML = '<div class="sub">Aucun export CSV généré pour le moment.</div>';
    return;
  }
  const safeEsc = (s) => String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  host.innerHTML = `<div class="sub">Dernier lot : <code>${safeEsc(m.batch_id)}</code> · <strong>${Number(m.total_exported || 0)}</strong> compte(s) dans <strong>${files.length}</strong> fichier(s)</div>` +
    files.map((f, idx) => {
      const dlUrl = `/api/g2g/bulk/download?batch=${encodeURIComponent(m.batch_id)}&file=${encodeURIComponent(f.filename)}&token=${encodeURIComponent(TOKEN)}`;
      const st = f.marked_listed
        ? '<span style="font-size:11px;color:#34d399;font-weight:600;">✓ Marqué en vente G2G</span>'
        : `<button class="btn btn-ok" type="button" style="padding:3px 8px;font-size:11px;" onclick="markG2gBulkFileListed(${idx})">Marquer en vente G2G</button>`;
      return `<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:space-between;border:1px solid rgba(255,255,255,0.08);border-radius:8px;padding:7px 10px;background:rgba(0,0,0,0.22);">
        <div>
          <strong style="font-size:12px;">${safeEsc(f.label)}</strong>
          <span class="sub"> · ${f.count} compte(s) · <code>${safeEsc(f.filename)}</code></span>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:5px;align-items:center;">
          ${f.upload_url ? `<a class="btn" style="padding:3px 8px;font-size:11px;" href="${safeEsc(f.upload_url)}" target="_blank" rel="noopener">Ouvrir /stock/upload ↗</a>` : ''}
          <a class="btn" style="padding:3px 8px;font-size:11px;" href="${dlUrl}" download="${safeEsc(f.filename)}">CSV ↓</a>
          ${st}
        </div>
      </div>`;
    }).join('');
}

async function saveG2gCsvHeaders() {
  const hdr = $('g2gCsvHeaders')?.value.trim() || '';
  const res = await api('/api/g2g/save', { csv_headers: hdr });
  if (res.ok) {
    toast('En-tête CSV G2G sauvegardé !');
    await refreshState(true);
  } else {
    toast(res.error || 'Erreur sauvegarde en-tête CSV');
  }
}

async function exportG2gBulkCsv() {
  const scope = $('g2gBulkScope')?.value || 'reserved';
  const tierVal = $('g2gBulkTiers')?.value || 'all';
  const chunkSize = Number($('g2gBulkChunk')?.value || 0) || 0;
  let tiers = null;
  if (tierVal === 'fresh') tiers = ['fresh_800', 'fresh_1500'];
  else if (tierVal !== 'all') tiers = [tierVal];
  const rawHdr = $('g2gCsvHeaders')?.value.trim();
  const body = { scope, tiers, chunk_size: chunkSize };
  if (rawHdr) body.csv_headers = rawHdr;
  toast('Génération des fichiers CSV G2G par palier...');
  const res = await api('/api/g2g/bulk/export', body);
  if (res.ok) {
    window._g2gLastBulk = res;
    renderG2gBulkFiles();
    toast(`${res.total_exported} compte(s) exporté(s) dans ${res.files.length} fichier(s) CSV G2G !`);
    await refreshState(true);
  } else {
    toast(res.error || 'Aucun compte éligible G2G.');
  }
}

async function markG2gBulkFileListed(idx) {
  const files = window._g2gLastBulk?.files || [];
  const f = files[idx];
  if (!f) return;
  const res = await api('/api/g2g/bulk/mark_listed', {
    profile_ids: f.profile_ids || [],
    offer_id: f.offer_id || '',
    filename: f.filename || '',
  });
  if (res.ok) {
    f.marked_listed = true;
    renderG2gBulkFiles();
    toast(`${res.marked} compte(s) marqué(s) En vente G2G (protégés d'Eldorado) !`);
    await refreshState(true);
  } else {
    toast(res.error || 'Erreur mise à jour statut G2G');
  }
}

function downloadG2gBulkZip() {
  const bid = window._g2gLastBulk?.batch_id;
  if (!bid) return;
  window.location.href = `/api/g2g/bulk/download?batch=${encodeURIComponent(bid)}&file=ALL.zip&token=${encodeURIComponent(TOKEN)}`;
}

async function openG2gBulkFolder() {
  const res = await api('/api/g2g/bulk/open_folder', {});
  toast(res.opened ? 'Dossier CSV G2G ouvert !' : (res.folder || 'Dossier créé'));
}

async function prefillG2gTierOffer(tierKey) {
  toast(`Pré-remplissage fiche générique G2G (${tierKey})...`);
  const res = await api('/api/g2g/tier/prefill', { tier_key: tierKey });
  toast(res.ok ? `Fiche générique ${tierKey} pré-remplie dans Chrome (:9235) !` : (res.error || 'Erreur G2G'));
}

async function regenG2gDraft() {
  if (!selectedPid) return;
  const specs = Array.isArray(window._g2gTierSpecs) ? window._g2gTierSpecs : [];
  const acc = (lastState?.accounts || []).find((x) => x.profile_id === selectedPid);
  const tierKey = acc?.g2g_tier || '2000';
  const sp = specs.find((x) => x.g2g_tier === tierKey);
  if (sp) {
    if ($('g2gTitle')) $('g2gTitle').value = sp.g2g_title.slice(0, 128);
    if ($('g2gDesc')) $('g2gDesc').value = sp.g2g_description || '';
    if ($('g2gPrice')) $('g2gPrice').value = Number(sp.g2g_price || 1.98).toFixed(2);
    toast(`Modèle groupé G2G « ${sp.label} » appliqué (sans ELO exact, sans URL) !`);
    return;
  }
  const res = await api('/api/draft/generate', { profile_id: selectedPid });
  if (res.ok && res.draft) {
    if ($('g2gTitle')) $('g2gTitle').value = (res.draft.g2g_title || res.draft.title || '').slice(0, 128);
    if ($('g2gDesc')) $('g2gDesc').value = res.draft.g2g_description || res.draft.description || '';
    if ($('g2gPrice') && res.draft.price !== undefined) $('g2gPrice').value = Number(res.draft.price).toFixed(2);
    if ($('g2gDeliveryPayload') && res.draft.g2g_delivery_payload) $('g2gDeliveryPayload').value = res.draft.g2g_delivery_payload;
    toast('Annonce G2G régénérée depuis l’ELO (sans URL, prête pour G2G) !');
  }
}

function copyG2gDelivery() {
  const txt = $('g2gDeliveryPayload')?.value || '';
  navigator.clipboard.writeText(txt).then(() => toast('Payload Auto-Delivery G2G copié !'));
}

async function publishG2gOffer() {
  const savedOk = await saveG2gAccount(true);
  if (!savedOk) return;
  const payload = $('g2gDeliveryPayload')?.value || '';
  if (payload && navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(payload).catch(() => {});
  }
  toast('Pré-remplissage G2G dans Chrome (:9235)...');
  const res = await api('/api/g2g/publish', {
    profile_id: selectedPid,
    g2g_title: $('g2gTitle')?.value.trim() || '',
    g2g_description: $('g2gDesc')?.value.trim() || '',
    g2g_price: parseFloat($('g2gPrice')?.value || '19.99'),
    g2g_delivery_payload: payload,
    g2g_media_title: ($('g2gMediaTitle')?.value.trim() || 'Chesscom Account').replace(/chess\.com/gi, 'Chesscom'),
    g2g_media_url: $('g2gMediaUrl')?.value.trim() || '',
  });
  if (res.ok) {
    if (res.saved_tier_offer_id && res.g2g_tier) {
      window._g2gTierOffers = Object.assign({}, window._g2gTierOffers || {}, { [res.g2g_tier]: res.saved_tier_offer_id });
      renderG2gTierGrid();
    }
    if (res.delivery_payload && navigator.clipboard?.writeText) {
      navigator.clipboard.writeText(res.delivery_payload).catch(() => {});
    }
    const cnt = Array.isArray(res.matched_fields) ? res.matched_fields.length : 0;
    if (res.step === 'inventory_upload') {
      toast(`Étape 2 G2G pré-remplie (${cnt} champ(s)) + bloc copié !`);
    } else if (res.needs_2fa) {
      toast(`Formulaire G2G pré-rempli (${cnt} champ(s)) — vérifie, clique Publier, puis valide la 2FA / Ctrl+V !`);
    } else {
      toast(`Annonce G2G pré-remplie (${cnt} champ(s)) + Auto-Delivery copié : clique Publier puis Ctrl+V à l'étape 2 !`);
    }
  } else {
    toast(res.error || 'Connecte-toi sur G2G (:9235) avec ta 2FA.');
  }
  await refreshState(true);
}

async function markG2gListedAndNext() {
  if (!selectedPid) return;
  const ok = await setG2gAccountStatus('listed');
  if (!ok) return;
  if (!selectNextG2gAccount(selectedPid)) {
    toast('Marqué En vente G2G (protégé d\'Eldorado) — aucun autre compte libre G2G en attente.');
  }
}

function handleCustomLogoPick(inputEl) {
  const file = inputEl?.files?.[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = async () => {
    const res = await api('/api/eldorado/custom_image', { data_url: String(reader.result || '') });
    inputEl.value = '';
    if (res.ok) {
      toast('Image d’annonce personnalisée enregistrée (locale uniquement) !');
      await refreshState(true);
    } else {
      toast(res.error || 'Impossible d’enregistrer cette image.');
    }
  };
  reader.readAsDataURL(file);
}

async function resetCustomLogo() {
  const res = await api('/api/eldorado/custom_image', { reset: true });
  if (res.ok) {
    toast('Image par défaut restaurée !');
    await refreshState(true);
  }
}

async function publishViaApi() {
  if (_publishApiBusy) {
    toast('Publication déjà en cours...');
    return;
  }
  _publishApiBusy = true;
  const btn = $('btnPublishApi');
  if (btn) btn.disabled = true;
  try {
    await saveAccount();
    toast('Publication directe via API Eldorado...');
    const res = await api('/api/eldorado/publish_api', {
      profile_id: selectedPid,
    });
    if (res.ok) {
      toast('Offre créée directement sur Eldorado via API !');
    } else if (res.duplicate) {
      toast(res.error || 'Offre déjà présente sur Eldorado (doublon bloqué).');
    } else if (res.needs_browser_image) {
      toast('Logo pas encore en cache Eldorado : utilise « Pré-remplir sur Chrome (+ Logo) » pour ta 1ère offre.');
    } else {
      toast(res.error || 'Erreur API Eldorado');
    }
    await refreshState(false);
  } finally {
    _publishApiBusy = false;
    if (btn) btn.disabled = false;
  }
}

async function cleanupDuplicateOffers() {
  const btn = $('btnDedupOffers');
  if (btn) btn.disabled = true;
  try {
    toast('Analyse des offres Eldorado (Active + En pause) en cours...');
    const preview = await api('/api/eldorado/dedup_offers', { dry_run: true });
    if (!preview.ok) {
      toast(preview.error || 'Erreur analyse doublons Eldorado');
      return;
    }
    const groups = Array.isArray(preview.duplicate_groups) ? preview.duplicate_groups : [];
    const dupCount = Number(preview.duplicates_count || 0);
    if (!dupCount || !groups.length) {
      toast(`Aucun doublon trouvé sur Eldorado (${preview.total_offers || 0} offre(s) vérifiée(s)).`);
      return;
    }
    const lines = groups.slice(0, 10).map((g) =>
      `• ${g.account_key} : garde 1 ${g.keep_state} (${g.keep_offer_id}), supprime ${g.delete_offer_ids.length} copie(s) en trop`
    );
    if (groups.length > 10) lines.push(`... et ${groups.length - 10} autre(s) compte(s)`);
    const confirmMsg =
      `DOUBLONS DÉTECTÉS (identité email/login Eldorado vérifiée) :\n` +
      `${dupCount} offre(s) en double sur ${groups.length} compte(s) (${preview.total_offers || 0} offres analysées).\n\n` +
      lines.join('\n') +
      `\n\nConfirmer la suppression des ${dupCount} copie(s) en double ?\n(1 offre est toujours conservée par compte.)`;
    if (!window.confirm(confirmMsg)) {
      toast('Nettoyage des doublons annulé.');
      return;
    }
    toast(`Suppression de ${dupCount} doublon(s) sur Eldorado...`);
    const execRes = await api('/api/eldorado/dedup_offers', {
      dry_run: false,
      expected_offer_ids: preview.to_delete_ids || [],
    });
    if (execRes.ok) {
      const errCount = Array.isArray(execRes.errors) ? execRes.errors.length : 0;
      toast(`Nettoyage terminé : ${execRes.deleted_count || 0} doublon(s) supprimé(s)${errCount ? ` (${errCount} erreur(s))` : ''}.`);
      await refreshState(false);
    } else {
      toast(execRes.error || 'Échec nettoyage doublons');
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderMarketQuotas() {
  const grid = $('marketQuotasGrid');
  const pill = $('quotasSummaryPill');
  if (!grid) return;
  const mq = stateData?.market_quotas || {};
  const brackets = Array.isArray(mq.brackets) ? mq.brackets : [];
  const stockBrackets = Array.isArray(mq.stock_brackets) && mq.stock_brackets.length
    ? mq.stock_brackets
    : [
        { key: 'fresh_800', label: 'Fresh 800', price: 0.05, listed: 0, ready: 0, accounts: [] },
        { key: 'fresh_1500', label: 'Fresh 1500', price: 0.10, listed: 0, ready: 0, accounts: [] },
        { key: '1200', label: '1200+', price: 0.08, listed: 0, ready: 0, accounts: [] },
        { key: '1300', label: '1300+', price: 0.08, listed: 0, ready: 0, accounts: [] },
      ];
  const underList = Array.isArray(mq.under_2000_accounts) ? mq.under_2000_accounts : [];
  const underListed = Number(mq.under_2000_listed ?? underList.length);
  const underReady = Number(mq.under_2000_ready ?? 0);
  const stockListed = Number(mq.total_stock_listed ?? stockBrackets.reduce((s, b) => s + Number(b.listed || 0), 0));
  if (pill) {
    const listed = Number(mq.total_listed || 0);
    const extraListed = stockListed + underListed;
    const listedAll = Number(mq.total_listed_all ?? (listed + extraListed));
    const total = Number(mq.total_quota || 0);
    pill.textContent = extraListed > 0
      ? `${listedAll} en vente (${listed}/${total} + ${extraListed} < 2000)`
      : `${listed} / ${total} en vente`;
    pill.className = total > 0 && listed >= total ? 'pill ok' : 'pill warn';
  }
  const activeEl = document.activeElement;
  const focusedKey = activeEl && activeEl.dataset ? activeEl.dataset.quotaBracket : null;
  if (focusedKey) return;

  grid.innerHTML = '';
  const stockBlock = document.createElement('div');
  stockBlock.className = 'quota-block';
  const stockTitle = document.createElement('div');
  stockTitle.className = 'quota-block-title';
  stockTitle.textContent = 'Stock restant · Fresh & 1200/1300';
  const stockGrid = document.createElement('div');
  stockGrid.className = 'quota-stock-grid';
  for (const b of stockBrackets) {
    const listed = Number(b.listed || 0);
    const ready = Number(b.ready || 0);
    const remaining = listed + ready;
    const tile = document.createElement('div');
    tile.className = `quota-tile quota-stock${remaining > 0 ? ' has-items' : ''}`;
    const head = document.createElement('div');
    head.className = 'quota-head';
    const lbl = document.createElement('span');
    lbl.className = 'quota-label';
    lbl.textContent = b.label || b.key;
    const pr = document.createElement('span');
    pr.className = 'quota-price';
    pr.textContent = `$${Number(b.price ?? 0.08).toFixed(2)}`;
    head.appendChild(lbl);
    head.appendChild(pr);
    const countEl = document.createElement('div');
    countEl.className = 'quota-stock-count';
    countEl.textContent = String(remaining);
    const countLbl = document.createElement('div');
    countLbl.className = 'quota-stock-count-lbl';
    countLbl.textContent = remaining > 1 ? 'restants' : 'restant';
    const counts = document.createElement('div');
    counts.className = 'quota-counts';
    const leftC = document.createElement('span');
    leftC.innerHTML = `<strong>${listed}</strong> en vente`;
    const rightC = document.createElement('span');
    rightC.textContent = ready > 0 ? `+${ready} prêt` : 'Stock';
    counts.appendChild(leftC);
    counts.appendChild(rightC);
    tile.appendChild(head);
    tile.appendChild(countEl);
    tile.appendChild(countLbl);
    tile.appendChild(counts);
    stockGrid.appendChild(tile);
  }
  stockBlock.append(stockTitle, stockGrid);
  grid.appendChild(stockBlock);

  const climbBlock = document.createElement('div');
  climbBlock.className = 'quota-block';
  const climbTitle = document.createElement('div');
  climbTitle.className = 'quota-block-title';
  climbTitle.textContent = 'Quotas 2000+';
  const climbGrid = document.createElement('div');
  climbGrid.className = 'quota-climb-grid';
  for (const b of brackets) {
    const key = String(b.key || '');
    const listed = Number(b.listed || 0);
    const ready = Number(b.ready || 0);
    const quota = Number(b.quota || 0);
    const deficit = Number(b.deficit ?? Math.max(0, quota - listed));
    const pct = Math.min(100, Math.max(0, Number(b.pct || 0)));
    const tile = document.createElement('div');
    const stateCls = quota <= 0 ? 'paused' : (deficit <= 0 ? 'full' : 'deficit');
    tile.className = `quota-tile ${stateCls}`;

    const head = document.createElement('div');
    head.className = 'quota-head';
    const lbl = document.createElement('span');
    lbl.className = 'quota-label';
    lbl.textContent = b.label || key;
    const pr = document.createElement('span');
    pr.className = 'quota-price';
    pr.textContent = `$${Number(b.price ?? b.default_price ?? 0).toFixed(2)}`;
    head.appendChild(lbl);
    head.appendChild(pr);

    const counts = document.createElement('div');
    counts.className = 'quota-counts';
    const leftC = document.createElement('span');
    leftC.innerHTML = `<strong>${listed}</strong> / ${quota}`;
    const rightC = document.createElement('span');
    rightC.textContent = ready > 0 ? `${ready} prêt` : 'En vente';
    counts.appendChild(leftC);
    counts.appendChild(rightC);

    const track = document.createElement('div');
    track.className = 'quota-bar-track';
    const fill = document.createElement('div');
    fill.className = 'quota-bar-fill';
    fill.style.width = `${pct}%`;
    track.appendChild(fill);

    const foot = document.createElement('div');
    foot.className = 'quota-foot';
    const st = document.createElement('span');
    st.className = 'quota-status';
    if (quota <= 0) st.textContent = 'Pause';
    else if (deficit <= 0) st.textContent = 'Complet';
    else st.textContent = `Manque ${deficit}`;
    const inp = document.createElement('input');
    inp.type = 'number';
    inp.min = '0';
    inp.max = '200';
    inp.value = quotaDraft.get(key) ?? String(quota);
    inp.addEventListener('input', () => {
      quotaDraft.set(key, inp.value);
      $('quotaDraftHint').hidden = false;
    });
    inp.className = 'quota-input';
    inp.dataset.quotaBracket = key;
    inp.setAttribute('aria-label', `Quota ${b.label || key}`);
    foot.appendChild(st);
    foot.appendChild(inp);

    tile.appendChild(head);
    tile.appendChild(counts);
    tile.appendChild(track);
    tile.appendChild(foot);
    climbGrid.appendChild(tile);
  }
  climbBlock.append(climbTitle, climbGrid);
  grid.appendChild(climbBlock);

  if (underListed <= 0 && underReady <= 0 && underList.length <= 0) {
    return;
  }
  const underTile = document.createElement('div');
  underTile.className = `quota-tile quota-under2000${underListed > 0 ? ' has-items' : ''}`;
  const uHead = document.createElement('div');
  uHead.className = 'quota-head';
  const uLbl = document.createElement('span');
  uLbl.className = 'quota-label';
  uLbl.textContent = 'Autres < 2000 ELO (hors quotas)';
  const uPr = document.createElement('span');
  uPr.className = 'quota-counts';
  uPr.innerHTML = `<strong>${underListed}</strong> en vente${underReady > 0 ? ` · +${underReady} prêt` : ''}`;
  uHead.appendChild(uLbl);
  uHead.appendChild(uPr);
  underTile.appendChild(uHead);
  if (underList.length > 0) {
    const uChips = document.createElement('div');
    uChips.className = 'quota-under-list';
    for (const ua of underList) {
      const sp = document.createElement('span');
      sp.className = 'quota-under-chip';
      const prTxt = Number(ua.price || 0) > 0 ? ` · $${Number(ua.price).toFixed(2)}` : '';
      sp.textContent = `${ua.username || ua.profile_id} · ${Number(ua.elo || 0)}${prTxt}`;
      uChips.appendChild(sp);
    }
    underTile.appendChild(uChips);
  }
  grid.appendChild(underTile);
}

async function saveMarketQuotas() {
  const inputs = document.querySelectorAll('input[data-quota-bracket]');
  const quotas = {};
  inputs.forEach((inp) => {
    const k = inp.dataset.quotaBracket;
    const v = Math.max(0, Math.min(200, parseInt(inp.value || '0', 10) || 0));
    quotas[k] = v;
  });
  const pending = new Map(quotaDraft);
  const res = await api('/api/eldorado/quotas', { market_quotas: quotas });
  if (res.ok) {
    pending.forEach((value, key) => {
      if (quotaDraft.get(key) === value) quotaDraft.delete(key);
    });
    $('quotaDraftHint').hidden = !quotaDraft.size;
    if (stateData && res.market_quotas) stateData.market_quotas = res.market_quotas;
    toast('Quotas marché enregistrés !');
    renderMarketQuotas();
  } else {
    toast(res.error || 'Erreur enregistrement quotas');
  }
}

async function verifyAccountMail() {
  if (!selectedPid) {
    toast('Sélectionne un compte d\'abord');
    return;
  }
  await saveAccount();
  const pill = $('mailStatusPill');
  if (pill) {
    pill.style.display = 'inline-block';
    pill.className = 'pill warn';
    pill.textContent = 'Test mail...';
  }
  const res = await api('/api/account/verify_mail', { profile_id: selectedPid });
  if (pill) {
    pill.style.display = 'inline-block';
    if (res.ok) {
      pill.className = 'pill ok';
      pill.textContent = res.verified ? 'Mail OK' : 'Mail prêt';
    } else {
      pill.className = 'pill err';
      pill.textContent = res.blocked ? 'Mail bloqué' : 'Mail invalide';
    }
  }
  toast(res.message || res.error || (res.ok ? 'Mail OK' : 'Échec test mail'));
  await refreshState(true);
}

$('toggleActivePasswords').addEventListener('click', () => {
  showActivePasswords(!$('resActiveBanner').classList.contains('revealed'));
});
$('soldSearch').addEventListener('input', renderSoldTracker);
$('soldFilter').addEventListener('change', renderSoldTracker);
$('accountDetails').addEventListener('input', updateAccountSummary);
document.querySelectorAll('details').forEach((section) => {
  section.addEventListener('toggle', () => {
    if (section.id === 'accountDetails') updateAccountSummary();
    if (!section.open) section.querySelectorAll('.pw-wrap input').forEach((input) => setMasked(input, true));
  });
});
maskFields();
refreshState(false);
setInterval(() => refreshState(true), 2500);
window.addEventListener('focus', () => refreshState(true));
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) refreshState(true);
});
