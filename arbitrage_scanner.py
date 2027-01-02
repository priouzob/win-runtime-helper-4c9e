# Chess Assistant Pro - arbitrage_scanner.py
"""Eldorado-only arbitrage price scanner, strict SKU matcher, margin/floor engine, and safe repricer.

Completely isolated from Chess accounts (seller_vault.json) and G2G logic.
Uses only documented/public read-only endpoints (Eldorado flexibleOffers JSON, FunPay HTML lots,
G2G sls search JSON with graceful timeout fallback) — never attempts to bypass anti-bot/CAPTCHAs.
"""
from __future__ import annotations

import copy
import html as html_lib
import json
import math
import re
import statistics
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from config import BASE_DIR

ELDORADO_PUBLIC_OFFERS_URL = "https://www.eldorado.gg/api/flexibleOffers"
G2G_PUBLIC_SEARCH_URL = "https://sls.g2g.com/offer/search"
FUNPAY_LOT_URL_TMPL = "https://funpay.com/en/lots/{lot_id}/"
FX_API_URL = "https://open.er-api.com/v6/latest/EUR"

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# Global exclusion terms preventing apples-to-oranges / risky / bait listings from polluting prices
GLOBAL_EXCLUDE_TERMS: tuple[str, ...] = (
    "question",
    "talk with me",
    "contact me",
    "dm me",
    "do not buy",
    "don't buy",
    "shared",
    "offline",
    "rental",
    "rent ",
    "trial",
    "suspended",
    "banned",
    "cracked",
    "stolen",
    "coaching",
    "boost",
    "boosting",
    "top up",
    "top-up",
    "topup",
    "mystery",
    "random account",
    "lucky draw",
    "empty account",
    "0 hours",
    "ps5",
    "ps4",
    "xbox",
)

DEFAULT_CONFIG: dict[str, Any] = {
    "eldorado_seller_fee_pct": 15.0,
    "eldorado_withdrawal_fee_pct": 4.0,
    "eldorado_withdrawal_fixed_usd": 0.0,
    "funpay_buyer_fee_pct": 3.5,
    "funpay_buyer_fixed_usd": 0.0,
    "g2g_buyer_fee_pct": 10.0,
    "g2g_buyer_fixed_usd": 0.15,
    "z2u_buyer_fee_pct": 10.0,
    "z2u_buyer_fixed_usd": 0.30,
    "eur_to_usd": 1.08,
    "min_eldorado_rating_pct": 97.0,
    "min_eldorado_reviews": 50,
    "min_funpay_reviews": 50,
    "min_funpay_stars": 5,
    "funpay_auto_only": False,
    "min_g2g_rating": 1,
    "default_min_profit_usd": 3.0,
    "default_min_roi_pct": 25.0,
    "undercut_usd": 0.05,
    "scan_interval_sec": 180,
    "benchmark_mode": "p25_safe",  # "lowest_safe" | "p25_safe" | "median_safe"
    "include_eldorado_self_snipes": True,
    "reprice_dry_run": True,
    "reprice_auto_enabled": False,
    "sources_enabled": {
        "funpay": True,
        "g2g": True,
    },
    "sound_alerts": True,
    "own_seller_name": "KeenHero-EuFk",
    "benchmark_pure_only": True,
    "fx_updated_at": "",
}

# Curated, strictly standardized, live-verified SKUs (real Eldorado gameIds & FunPay lot IDs)
DEFAULT_WATCHLIST: list[dict[str, Any]] = [
    {
        "id": "hsr_eu_50k_jade",
        "enabled": True,
        "game_name": "Honkai: Star Rail",
        "label": "HSR · EU · 50k+ Stellar Jade",
        "eldorado_game_id": "137",
        "eldorado_search": "50000",
        "funpay_lot_id": "1400",
        "g2g_seo_term": "honkai-star-rail-accounts",
        "region": "EU",
        "platform": "ALL",
        "resource_name": "Stellar Jade",
        "resource_regex": r"(?:jade|stellar\s*jade|gems?)",
        "resource_min": 50000,
        "must_include_any": ["jade", "stellar"],
        "must_include_all": [],
        "must_exclude": ["asia", "na", "america", "tw", "hk", "mo", "starter 1x"],
        "secondary_name": "",
        "secondary_regex": "",
        "secondary_min": 0,
        "min_profit_usd": 4.0,
        "min_roi_pct": 25.0,
        "z2u_url": "https://www.z2u.com/honkai-star-rail/accounts-5-20410",
        "eldorado_url": "https://www.eldorado.gg/honkai-star-rail-accounts/a/137-1-0",
        "notes": "Gros écart mesuré entre vendeurs FunPay (12,88€ pour 60k) et médiane Eldorado (~23,61$).",
    },
    {
        "id": "hsr_na_50k_jade",
        "enabled": True,
        "game_name": "Honkai: Star Rail",
        "label": "HSR · NA · 50k+ Stellar Jade",
        "eldorado_game_id": "137",
        "eldorado_search": "50000",
        "funpay_lot_id": "1400",
        "g2g_seo_term": "honkai-star-rail-accounts",
        "region": "NA",
        "platform": "ALL",
        "resource_name": "Stellar Jade",
        "resource_regex": r"(?:jade|stellar\s*jade|gems?)",
        "resource_min": 50000,
        "must_include_any": ["jade", "stellar"],
        "must_include_all": [],
        "must_exclude": ["europe", "eu", "asia", "tw", "hk", "mo"],
        "secondary_name": "",
        "secondary_regex": "",
        "secondary_min": 0,
        "min_profit_usd": 4.0,
        "min_roi_pct": 25.0,
        "z2u_url": "https://www.z2u.com/honkai-star-rail/accounts-5-20410",
        "eldorado_url": "https://www.eldorado.gg/honkai-star-rail-accounts/a/137-1-0",
        "notes": "Même logique que EU — séparation serveur stricte NA / America uniquement.",
    },
    {
        "id": "wuwa_eu_50k_astrite",
        "enabled": True,
        "game_name": "Wuthering Waves",
        "label": "WuWa · EU · 50k+ Astrite",
        "eldorado_game_id": "190",
        "eldorado_search": "50000",
        "funpay_lot_id": "2390",
        "g2g_seo_term": "wuthering-waves-accounts",
        "region": "EU",
        "platform": "ALL",
        "resource_name": "Astrite",
        "resource_regex": r"astrit(?:e|a)s?",
        "resource_min": 50000,
        "must_include_any": ["astrite", "astrita"],
        "must_include_all": [],
        "must_exclude": ["asia", "sea", "america", "na", "hmt"],
        "secondary_name": "",
        "secondary_regex": "",
        "secondary_min": 0,
        "min_profit_usd": 3.0,
        "min_roi_pct": 30.0,
        "z2u_url": "https://www.z2u.com/wuthering-waves/accounts-5-24839",
        "eldorado_url": "https://www.eldorado.gg/wuthering-waves-accounts/a/190-1-0",
        "notes": "Demande forte à chaque nouvelle bannière ; vérifier que l'intervalle commence bien ≥ 50k.",
    },
    {
        "id": "wuwa_na_50k_astrite",
        "enabled": True,
        "game_name": "Wuthering Waves",
        "label": "WuWa · NA · 50k+ Astrite",
        "eldorado_game_id": "190",
        "eldorado_search": "50000",
        "funpay_lot_id": "2390",
        "g2g_seo_term": "wuthering-waves-accounts",
        "region": "NA",
        "platform": "ALL",
        "resource_name": "Astrite",
        "resource_regex": r"astrit(?:e|a)s?",
        "resource_min": 50000,
        "must_include_any": ["astrite", "astrita"],
        "must_include_all": [],
        "must_exclude": ["europe", "eu", "asia", "sea", "hmt"],
        "secondary_name": "",
        "secondary_regex": "",
        "secondary_min": 0,
        "min_profit_usd": 3.0,
        "min_roi_pct": 30.0,
        "z2u_url": "https://www.z2u.com/wuthering-waves/accounts-5-24839",
        "eldorado_url": "https://www.eldorado.gg/wuthering-waves-accounts/a/190-1-0",
        "notes": "Serveur NA / America uniquement (sans mélange avec EU/Asia).",
    },
    {
        "id": "zzz_eu_25k_poly",
        "enabled": True,
        "game_name": "Zenless Zone Zero",
        "label": "ZZZ · EU · 25k+ Polychrome",
        "eldorado_game_id": "194",
        "eldorado_search": "25000",
        "funpay_lot_id": "2408",
        "g2g_seo_term": "zenless-zone-zero-accounts",
        "region": "EU",
        "platform": "ALL",
        "resource_name": "Polychrome",
        "resource_regex": r"poly(?:chromes?|hromes?)?",
        "resource_min": 25000,
        "must_include_any": ["polychrome", "poly"],
        "must_include_all": [],
        "must_exclude": ["america", "na", "asia", "tw", "hk"],
        "secondary_name": "",
        "secondary_regex": "",
        "secondary_min": 0,
        "min_profit_usd": 3.0,
        "min_roi_pct": 25.0,
        "z2u_url": "https://www.z2u.com/zenless-zone-zero/accounts-5-25614",
        "eldorado_url": "https://www.eldorado.gg/zenless-zone-zero-accounts/a/194-1-0",
        "notes": "Vérifier que la borne basse est ≥ 25k Polychromes (et pas le cumul des pulls).",
    },
    {
        "id": "hs_eu_20k_dust",
        "enabled": True,
        "game_name": "Hearthstone",
        "label": "Hearthstone · EU · 20k+ Arcane Dust",
        "eldorado_game_id": "424",
        "eldorado_search": "20000 dust",
        "funpay_lot_id": "79",
        "g2g_seo_term": "",
        "region": "EU",
        "platform": "ALL",
        "resource_name": "Arcane Dust",
        "resource_regex": r"(?:arcane\s*)?dust",
        "resource_min": 20000,
        "must_include_any": ["dust"],
        "must_include_all": [],
        "must_exclude": ["america", "na", "asia"],
        "secondary_name": "",
        "secondary_regex": "",
        "secondary_min": 0,
        "min_profit_usd": 2.5,
        "min_roi_pct": 30.0,
        "z2u_url": "https://www.z2u.com/hearthstone/accounts-5-177",
        "eldorado_url": "https://www.eldorado.gg/hearthstone-account-for-sale/a/424-1-0",
        "notes": "Très standardisé (Dust vérifiable dès l'ouverture) — parfait pour sniper des sous-cotes Eldorado.",
    },
    {
        "id": "hs_na_20k_dust",
        "enabled": True,
        "game_name": "Hearthstone",
        "label": "Hearthstone · NA · 20k+ Arcane Dust",
        "eldorado_game_id": "424",
        "eldorado_search": "20000 dust",
        "funpay_lot_id": "79",
        "g2g_seo_term": "",
        "region": "NA",
        "platform": "ALL",
        "resource_name": "Arcane Dust",
        "resource_regex": r"(?:arcane\s*)?dust",
        "resource_min": 20000,
        "must_include_any": ["dust"],
        "must_include_all": [],
        "must_exclude": ["europe", "eu", "asia"],
        "secondary_name": "",
        "secondary_regex": "",
        "secondary_min": 0,
        "min_profit_usd": 2.5,
        "min_roi_pct": 30.0,
        "z2u_url": "https://www.z2u.com/hearthstone/accounts-5-177",
        "eldorado_url": "https://www.eldorado.gg/hearthstone-account-for-sale/a/424-1-0",
        "notes": "Marché NA très fluide ($1.86 observé à $7.43 selon vendeurs).",
    },
    {
        "id": "md_30k_gems_600ur",
        "enabled": True,
        "game_name": "Yu-Gi-Oh! Master Duel",
        "label": "Master Duel · 30k+ Gems & 600+ UR",
        "eldorado_game_id": "232",
        "eldorado_search": "600 UR",
        "funpay_lot_id": "",
        "g2g_seo_term": "yu-gi-oh-master-duel-accounts",
        "region": "GLOBAL",
        "platform": "ALL",
        "resource_name": "Gems",
        "resource_regex": r"(?:gems?|diamonds?)",
        "resource_min": 30000,
        "must_include_any": ["gem", "diamond"],
        "must_include_all": ["ur"],
        "must_exclude": ["150 ur", "100 ur"],
        "secondary_name": "UR Dust",
        "secondary_regex": r"ur\s*(?:dust|cp|points?)?",
        "secondary_min": 600,
        "min_profit_usd": 1.5,
        "min_roi_pct": 35.0,
        "z2u_url": "https://www.z2u.com/yugioh-master-duel/accounts-5-16950",
        "eldorado_url": "https://www.eldorado.gg/yugioh-master-duel-accounts/a/232-1-0",
        "notes": "Ne pas confondre 150 UR ($0.29) et 600+ UR ($0.78–$2.90) — double filtre strict Gems + UR.",
    },
    {
        "id": "opbr_android_4k_rd",
        "enabled": True,
        "game_name": "One Piece Bounty Rush",
        "label": "OPBR · Android · 4000+ Diamonds",
        "eldorado_game_id": "135",
        "eldorado_search": "4000",
        "funpay_lot_id": "1670",
        "g2g_seo_term": "one-piece-bounty-rush-account",
        "region": "GLOBAL",
        "platform": "ANDROID",
        "resource_name": "Diamonds",
        "resource_regex": r"(?:diamonds?|gems?|rd)",
        "resource_min": 4000,
        "must_include_any": ["diamond", "gem", "rd"],
        "must_include_all": [],
        "must_exclude": ["ios only", "only ios", "iphone only"],
        "secondary_name": "",
        "secondary_regex": "",
        "secondary_min": 0,
        "min_profit_usd": 1.5,
        "min_roi_pct": 35.0,
        "z2u_url": "https://www.z2u.com/one-piece-bounty-rush/accounts-5-14521",
        "eldorado_url": "https://www.eldorado.gg/one-piece-bounty-rush-accounts/a/135-1-0",
        "notes": "OS strict : Android uniquement (les gemmes disparaissent lors d'un transfert Android ↔ iOS).",
    },
    {
        "id": "opbr_ios_4k_rd",
        "enabled": True,
        "game_name": "One Piece Bounty Rush",
        "label": "OPBR · iOS · 4000+ Diamonds",
        "eldorado_game_id": "135",
        "eldorado_search": "4000",
        "funpay_lot_id": "1670",
        "g2g_seo_term": "one-piece-bounty-rush-account",
        "region": "GLOBAL",
        "platform": "IOS",
        "resource_name": "Diamonds",
        "resource_regex": r"(?:diamonds?|gems?|rd)",
        "resource_min": 4000,
        "must_include_any": ["diamond", "gem", "rd"],
        "must_include_all": [],
        "must_exclude": ["android only", "only android"],
        "secondary_name": "",
        "secondary_regex": "",
        "secondary_min": 0,
        "min_profit_usd": 1.5,
        "min_roi_pct": 35.0,
        "z2u_url": "https://www.z2u.com/one-piece-bounty-rush/accounts-5-14521",
        "eldorado_url": "https://www.eldorado.gg/one-piece-bounty-rush-accounts/a/135-1-0",
        "notes": "OS strict : iOS uniquement (jamais mélangé avec Android).",
    },
]


# Known limited character/weapon/light-cone terms used to separate pure currency starters from combo bundles
_COMBO_BUNDLE_TERMS: tuple[str, ...] = (
    "signature", "light cone", "sig ", "+ sig", "e1 ", "e2 ", "e6 ", "c1 ", "c2 ", "c6 ", "s1 ",
    "sparxie", "dazzled", "sparkle", "firefly", "acheron", "castorice", "phainon", "hyacine",
    "the herta", "feixiao", "sunday", "fugue", "tribbie", "mydei", "anaxa", "aglaea",
    "shorekeeper", "carlotta", "camellya", "roccia", "phoebe", "brant", "zhezhi", "jinhsi",
    "changli", "jiyan", "cartethyia", "phrolova", "miyabi", "ellen", "astra yao", "evelyn",
    "caesar", "burnice", "yanagi", "harumasa", "qingyi", "zhu yuan",
)


def _is_combo_bundle_offer(title: str) -> bool:
    t = f" {str(title or '').lower()} "
    return any(tok in t for tok in _COMBO_BUNDLE_TERMS)


_CHESS_YEAR_RE = re.compile(r"\b(?:og|old|created|since|member|est\.?|year)\s*[:\-]?\s*(20[0-2]\d)\b|\b(20[0-2]\d)\s*(?:account|acc|og|old|created)\b", re.I)
_CHESS_CUSTOM_RE = re.compile(r"\b(custom\s+elo|any\s+elo|your\s+choice|order\s+now|lichess\s*&|dm\s+for|boost(?:ing)?|coach(?:ing)?|lesson)\b", re.I)
_CHESS_DIAMOND_RE = re.compile(r"\b(diamond|platinum|gold\s+member(?:ship)?|premium\s+member|titled|\bgm\b|\bim\b|\bfm\b|\bcm\b)\b", re.I)


def parse_chess_offer_intel(offer: dict[str, Any]) -> dict[str, Any]:
    """Intelligently classify a Chess.com Eldorado offer into exact bracket/type without year or range traps."""
    title = str(offer.get("title") or "").strip()
    t_low = title.lower()
    price = float(offer.get("price_usd") or 0.0)
    is_instant = bool(offer.get("instant"))
    has_email = bool(re.search(r"(full\s*access|full\s*email|original\s*email|email\s*included|mail\s*access)", t_low))

    if _CHESS_CUSTOM_RE.search(t_low):
        return {"kind": "service", "bracket": "Service / Custom", "canonical_elo": 0, "mode": "custom", "is_range_bait": False, "is_diamond": False, "is_og": False, "has_email": has_email, "modes": {}}

    is_diamond = bool(_CHESS_DIAMOND_RE.search(t_low))
    has_year = bool(_CHESS_YEAR_RE.search(t_low))
    og_year = 0
    ym = _CHESS_YEAR_RE.search(t_low)
    if ym:
        og_year = int(ym.group(1) or ym.group(2) or 0)

    # Strip year tokens BEFORE extracting ELO so 'OG 2021' / '2026' NEVER become 2000+ ELO!
    cleaned = _CHESS_YEAR_RE.sub(" ", title)
    cleaned = re.sub(r"\b(201\d|202[0-7])\b(?!\s*(?:\+|elo|rating|blitz|rapid|bullet|daily))", " ", cleaned, flags=re.I)
    # Strip game counts & peak numbers from misleading title fragments
    cleaned_no_games = re.sub(r"\b\d+\s*(?:games?|wins?|puzzles?)\b", " ", cleaned, flags=re.I)

    # Detect range bait like "1500 - 2000" (conservatively take the LOWER bound!)
    is_range_bait = False
    range_low = 0
    for rm in re.finditer(r"\b(\d{3,4})\s*[-–~]\s*(\d{3,4})\b", cleaned_no_games):
        a, b = int(rm.group(1)), int(rm.group(2))
        if 300 <= a < b <= 3200 and (b - a) >= 200:
            is_range_bait = True
            range_low = a if (range_low == 0 or a < range_low) else range_low

    # Extract explicit per-mode ratings (supports both "2100+ Blitz" and "Blitz 2100+")
    modes: dict[str, int] = {}
    for mode_key, pat in (
        ("blitz", r"blitz"),
        ("rapid", r"rapid"),
        ("bullet", r"bullet"),
        ("daily", r"daily"),
    ):
        vals: list[int] = []
        for m in re.finditer(rf"\b{pat}\b\s*[:•\-–|]?\s*(\d{{3,4}})\+?", cleaned_no_games, re.I):
            v = int(m.group(1))
            if 100 <= v <= 3200:
                vals.append(v)
        for m in re.finditer(rf"\b(\d{{3,4}})\+?\s*(?:elo\s*)?\b{pat}\b", cleaned_no_games, re.I):
            v = int(m.group(1))
            if 100 <= v <= 3200:
                vals.append(v)
        if vals:
            modes[mode_key] = min(vals) if is_range_bait else max(vals)

    # Fallback: standalone "<num> Elo / Rating" or "<num>+"
    fallback_elo = 0
    if not modes:
        fb_vals: list[int] = []
        for m in re.finditer(r"\b(\d{3,4})\+?\s*(?:elo|rating)\b|\b(\d{3,4})\+", cleaned_no_games, re.I):
            v = int(m.group(1) or m.group(2) or 0)
            if 100 <= v <= 3200:
                fb_vals.append(v)
        if fb_vals:
            fallback_elo = min(fb_vals) if is_range_bait else max(fb_vals)

    if is_range_bait and range_low > 0:
        canonical = range_low
        primary_mode = "Blitz" if "blitz" in modes else ("Rapid" if "rapid" in modes else ("Bullet" if "bullet" in modes else "Range"))
    elif "blitz" in modes:
        canonical = modes["blitz"]
        primary_mode = "Blitz"
    elif modes:
        best_k = max(modes, key=lambda k: modes[k])
        canonical = modes[best_k]
        primary_mode = best_k.title()
    else:
        canonical = fallback_elo
        primary_mode = "Elo" if fallback_elo > 0 else "Fresh"

    is_fresh_word = bool(re.search(r"\b(fresh|new\s+account|unplayed|0\s+games?|all\s+modes\s+(?:800|1500))\b", t_low))
    if is_diamond:
        bracket = "Diamond / Premium"
        kind = "diamond"
    elif (has_year or og_year > 0) and canonical < 1200:
        bracket = "OG / Ancien"
        kind = "og"
    elif is_fresh_word and canonical in (0, 800):
        bracket = "Fresh 800"
        kind = "fresh"
    elif is_fresh_word and canonical in (1500,):
        bracket = "Fresh 1500"
        kind = "fresh"
    elif is_fresh_word and not modes and price <= 1.2:
        bracket = "Fresh 800"
        kind = "fresh"
    elif canonical >= 2400:
        bracket = "2400+"
        kind = "rated"
    elif canonical >= 2300:
        bracket = "2300–2399"
        kind = "rated"
    elif canonical >= 2200:
        bracket = "2200–2299"
        kind = "rated"
    elif canonical >= 2100:
        bracket = "2100–2199"
        kind = "rated"
    elif canonical >= 2000:
        bracket = "2000–2099"
        kind = "rated"
    elif canonical >= 1800:
        bracket = "1800–1999"
        kind = "rated"
    elif canonical >= 1200:
        bracket = "1300–1799"
        kind = "rated"
    elif has_year:
        bracket = "OG / Ancien"
        kind = "og"
    else:
        bracket = "Autres / Bas ELO"
        kind = "other"

    return {
        "kind": kind,
        "bracket": bracket,
        "canonical_elo": canonical,
        "mode": primary_mode,
        "modes": modes,
        "is_range_bait": is_range_bait,
        "is_diamond": is_diamond,
        "is_og": has_year or og_year > 0,
        "og_year": og_year,
        "has_email": has_email,
        "is_instant": is_instant,
    }


CHESS_BRACKET_ORDER: tuple[str, ...] = (
    "Fresh 800",
    "Fresh 1500",
    "1300–1799",
    "1800–1999",
    "2000–2099",
    "2100–2199",
    "2200–2299",
    "2300–2399",
    "2400+",
    "OG / Ancien",
    "Diamond / Premium",
)


def _fetch_chess_market_offers(max_pages: int = 12, timeout: float = 9.0) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch up to max_pages*50 real live Chess.com Account offers (gameId=547) sorted ascending by price."""
    def _one(page_idx: int) -> tuple[list[dict[str, Any]], int, str]:
        try:
            r = requests.get(
                ELDORADO_PUBLIC_OFFERS_URL,
                params={
                    "category": "Account",
                    "gameId": "547",
                    "pageIndex": str(page_idx),
                    "pageSize": "50",
                    "offerSortingCriterion": "Price",
                    "isAscending": "true",
                },
                headers={**_DEFAULT_HEADERS, "Accept": "application/json"},
                timeout=timeout,
            )
            if r.status_code != 200:
                return [], 0, f"HTTP {r.status_code}"
            d = r.json()
            rows = d.get("results") or []
            out: list[dict[str, Any]] = []
            for row in rows:
                o = row.get("offer") or {}
                u = row.get("user") or {}
                uo = row.get("userOrderInfo") or {}
                pos = int(uo.get("positiveCount") or 0)
                neg = int(uo.get("negativeCount") or 0)
                tot = pos + neg
                rate = round((pos / tot * 100.0), 1) if tot > 0 else 0.0
                price_usd = float(((o.get("pricePerUnitInUSD") or {}).get("amount")) or 0.0)
                if price_usd <= 0:
                    continue
                oid = str(o.get("id") or "")
                alias = str(o.get("gameSeoAlias") or "chess-com-accounts-for-sale")
                gdt = str(o.get("guaranteedDeliveryTime") or "").lower()
                out.append({
                    "offer_id": oid,
                    "title": str(o.get("offerTitle") or ""),
                    "price_usd": round(price_usd, 2),
                    "instant": "instant" in gdt,
                    "seller": str(u.get("username") or "?"),
                    "seller_reviews": tot,
                    "seller_rating_pct": rate,
                    "seller_verified": bool(u.get("isVerifiedSeller")),
                    "url": f"https://www.eldorado.gg/{alias}/oa/{oid}" if oid else "",
                })
            return out, int(d.get("recordCount") or 0), ""
        except Exception as exc:
            return [], 0, str(exc)[:80]

    all_rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    total_records = 0
    errors = 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_one, p) for p in range(1, max_pages + 1)]
        for fut in as_completed(futs):
            rows, tr, err = fut.result()
            if tr > total_records:
                total_records = tr
            if err:
                errors += 1
            for item in rows:
                oid = item["offer_id"]
                if oid and oid in seen_ids:
                    continue
                seen_ids.add(oid)
                all_rows.append(item)
    all_rows.sort(key=lambda x: x["price_usd"])
    return all_rows, {
        "ok": len(all_rows) > 0,
        "fetched": len(all_rows),
        "total_records": total_records,
        "errors": errors,
    }


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _parse_num_token(raw_num: str, suffix: str = "") -> int:
    s = str(raw_num or "").strip().lower().replace(" ", "").replace("\u00a0", "")
    # Handle "32,500" or "32.500" thousands vs "32.5k" decimal
    if suffix.lower() == "k":
        s = s.replace(",", ".")
        try:
            return int(round(float(s) * 1000))
        except Exception:
            return 0
    if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", s):
        s = re.sub(r"[.,]", "", s)
    else:
        s = s.replace(",", "").replace(".", "")
    try:
        return int(s)
    except Exception:
        return 0


def extract_min_resource_value(text: str, resource_regex: str) -> Optional[int]:
    """Extract the conservative LOWER bound of a resource quantity matching `resource_regex`.

    Handles:
      - '32K-35K Gems' -> 32000 (NEVER 35000)
      - '58-100K CC' -> 58000
      - '16000-80000 Stellar Jade' -> 16000
      - '💎 60,000+ Stellar Jade' -> 60000
      - 'Gems 3100-3600' -> 3100
      - 'Gems: 4000+' -> 4000
    """
    if not text or not resource_regex:
        return None
    clean = re.sub(r"\s+", " ", str(text))
    num_pat = r"(?P<a>\d{1,3}(?:[.,\s]\d{3})+|\d+(?:[.,]\d+)?)(?P<sa>[kK])?"
    range_pat = rf"{num_pat}(?:\s*[-–~to/]+\s*(?P<b>\d{{1,3}}(?:[.,\s]\d{{3}})+|\d+(?:[.,]\d+)?)(?P<sb>[kK])?)?\+?"

    found: list[int] = []

    def _collect(m: re.Match[str]) -> None:
        a_raw = m.group("a")
        sa = m.group("sa") or ""
        sb = m.group("sb") or ""
        # Inherit 'k' suffix in shorthand ranges like '58-100K CC' or '32-35k gems'
        eff_sa = sa or (sb if sb and len(re.sub(r"\D", "", a_raw)) <= 3 else "")
        v_a = _parse_num_token(a_raw, eff_sa)
        if v_a <= 0:
            return
        b_raw = m.group("b")
        if b_raw:
            v_b = _parse_num_token(b_raw, sb or eff_sa)
            if v_b > 0:
                found.append(min(v_a, v_b))
                return
        found.append(v_a)

    # Pattern 1: "<amount> <resource>"
    p_before = re.compile(rf"{range_pat}\s*(?:x\s*)?(?:{resource_regex})\b", re.I)
    for m in p_before.finditer(clean):
        _collect(m)

    # Pattern 2: "<resource> [:| ] <amount>"
    if not found:
        p_after = re.compile(rf"\b(?:{resource_regex})\s*[:\-–]?\s*{range_pat}", re.I)
        for m in p_after.finditer(clean):
            _collect(m)

    return max(found) if found else None


def _region_matches(text_low: str, env_text_low: str, target_region: str) -> bool:
    reg = str(target_region or "GLOBAL").strip().upper()
    if reg in ("", "ALL", "ANY", "GLOBAL"):
        return True
    blob = f" {text_low} {env_text_low} "
    has_eu = bool(re.search(r"\b(eu|europe|eur)\b", blob))
    has_na = bool(re.search(r"\b(na|usa|us|america|americas|north america)\b", blob))
    has_asia = bool(re.search(r"\b(asia|as|jp|japan|kr|korea|tw|hk|mo|sea|southeast)\b", blob))
    if reg == "EU":
        return has_eu and not (has_na and not has_eu)
    if reg == "NA":
        return has_na and not (has_eu and not has_na)
    if reg == "ASIA":
        return has_asia
    return True


def _platform_matches(text_low: str, env_text_low: str, target_platform: str) -> bool:
    plat = str(target_platform or "ALL").strip().upper()
    if plat in ("", "ALL", "ANY"):
        return True
    blob = f" {text_low} {env_text_low} "
    has_android = bool(re.search(r"\bandroid\b", blob))
    has_ios = bool(re.search(r"\b(ios|iphone|ipad)\b", blob))
    if plat == "ANDROID":
        if has_ios and not has_android:
            return False
        return has_android or (not has_ios)
    if plat == "IOS":
        if has_android and not has_ios:
            return False
        return has_ios or (not has_android)
    return True


def _token_in_title(raw_tok: str, title_low: str) -> bool:
    """Match short alphanumeric exclude tokens (e.g. 'mo', 'tw', 'hk', 'na', 'eu') on word boundaries.

    Prevents catastrophic substring false-rejects such as 'mo' matching 'Monthly Pass'/'+more',
    'tw' matching 'between'/'two', or 'na ' matching 'arena'/'china'.
    """
    tok = str(raw_tok or "").strip().lower()
    if not tok:
        return False
    if re.fullmatch(r"[a-z0-9]{1,4}", tok):
        return bool(re.search(rf"\b{re.escape(tok)}\b", title_low))
    return tok in title_low


def match_offer_to_sku(offer: dict[str, Any], sku: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """Strictly verify whether an offer matches a standardized watchlist SKU.

    Returns (matched, reject_reason, extracted_specs).
    """
    title = str(offer.get("title") or "").strip()
    desc = str(offer.get("description") or "").strip()
    env = str(offer.get("env_text") or "").strip()
    title_low = f" {title.lower()} "
    full_low = f" {title.lower()} {desc[:350].lower()} "
    env_low = f" {env.lower()} "

    # 1. Exact gameId check when present (Eldorado offers always carry it)
    expected_gid = str(sku.get("eldorado_game_id") or "").strip()
    got_gid = str(offer.get("game_id") or "").strip()
    if expected_gid and got_gid and got_gid != expected_gid:
        return False, "wrong_game", {}

    # 2. Global bait / risky exclusions
    for bad in GLOBAL_EXCLUDE_TERMS:
        if bad in title_low:
            return False, f"global_exclude:{bad.strip()}", {}

    # 3. SKU-specific exclusions (title checked strictly with word boundaries for short tokens)
    for bad in sku.get("must_exclude") or []:
        if _token_in_title(str(bad or ""), title_low):
            return False, f"exclude:{str(bad).strip().lower()}", {}

    # 4. Mandatory include tokens
    req_all = [str(x).lower().strip() for x in (sku.get("must_include_all") or []) if str(x).strip()]
    for tok in req_all:
        if tok not in title_low:
            return False, f"missing:{tok}", {}
    req_any = [str(x).lower().strip() for x in (sku.get("must_include_any") or []) if str(x).strip()]
    if req_any and not any(tok in title_low for tok in req_any):
        return False, "missing_any", {}

    # 5. Region & OS strict checks
    if not _region_matches(title_low, env_low, str(sku.get("region") or "GLOBAL")):
        return False, "wrong_region", {}
    if not _platform_matches(title_low, env_low, str(sku.get("platform") or "ALL")):
        return False, "wrong_platform", {}

    # 6. Numeric primary resource lower bound check (strict title first, fallback brief desc)
    specs: dict[str, Any] = {}
    res_min = int(sku.get("resource_min") or 0)
    res_re = str(sku.get("resource_regex") or "").strip()
    if res_min > 0 and res_re:
        val = extract_min_resource_value(title, res_re)
        if val is None and desc:
            val = extract_min_resource_value(desc[:250], res_re)
        if val is None:
            return False, "resource_unreadable", {}
        if val < res_min:
            return False, f"resource_too_low:{val}<{res_min}", {"resource_val": val}
        specs["resource_val"] = val

    # 7. Optional secondary resource check (e.g., Master Duel UR Dust >= 600)
    sec_min = int(sku.get("secondary_min") or 0)
    sec_re = str(sku.get("secondary_regex") or "").strip()
    if sec_min > 0 and sec_re:
        sval = extract_min_resource_value(title, sec_re)
        if sval is None and desc:
            sval = extract_min_resource_value(desc[:250], sec_re)
        if sval is None:
            return False, "secondary_unreadable", specs
        if sval < sec_min:
            return False, f"secondary_too_low:{sval}<{sec_min}", {**specs, "secondary_val": sval}
        specs["secondary_val"] = sval

    # Ensure no obvious opposing server mismatch inside full_low when region is EU/NA
    reg = str(sku.get("region") or "GLOBAL").upper()
    if reg == "EU" and re.search(r"\b(na|america|asia)\s*server\b", full_low) and not re.search(r"\b(eu|europe)\s*server\b", full_low):
        return False, "desc_wrong_region", specs
    if reg == "NA" and re.search(r"\b(eu|europe|asia)\s*server\b", full_low) and not re.search(r"\b(na|america)\s*server\b", full_low):
        return False, "desc_wrong_region", specs

    return True, "ok", specs


def compute_economics(
    buy_price_usd: float,
    sell_price_usd: float,
    source: str,
    cfg: dict[str, Any],
    min_profit_usd: Optional[float] = None,
    min_roi_pct: Optional[float] = None,
) -> dict[str, float]:
    """Compute exact conservative buy cost, Eldorado net payout, profit, ROI, breakeven, and floor price."""
    src = str(source or "funpay").strip().lower()
    if src == "g2g":
        b_pct = float(cfg.get("g2g_buyer_fee_pct", 10.0))
        b_fix = float(cfg.get("g2g_buyer_fixed_usd", 0.15))
    elif src == "z2u":
        b_pct = float(cfg.get("z2u_buyer_fee_pct", 10.0))
        b_fix = float(cfg.get("z2u_buyer_fixed_usd", 0.30))
    elif src == "eldorado":
        # Eldorado buyer checkout surcharge (~8% + $0.30 documented)
        b_pct = 8.0
        b_fix = 0.30
    elif src in ("wholesale", "manual", "custom"):
        b_pct = 0.0
        b_fix = 0.0
    else:  # funpay
        b_pct = float(cfg.get("funpay_buyer_fee_pct", 3.5))
        b_fix = float(cfg.get("funpay_buyer_fixed_usd", 0.0))

    s_fee = max(0.0, min(50.0, float(cfg.get("eldorado_seller_fee_pct", 15.0)))) / 100.0
    w_fee = max(0.0, min(30.0, float(cfg.get("eldorado_withdrawal_fee_pct", 4.0)))) / 100.0
    w_fix = max(0.0, float(cfg.get("eldorado_withdrawal_fixed_usd", 0.0)))
    net_mult = max(0.01, (1.0 - s_fee) * (1.0 - w_fee))

    buy_raw = max(0.0, float(buy_price_usd or 0.0))
    sell_raw = max(0.0, float(sell_price_usd or 0.0))

    total_buy = round(buy_raw * (1.0 + b_pct / 100.0) + b_fix, 2)
    el_after_seller = sell_raw * (1.0 - s_fee)
    el_net_payout = round(max(0.0, el_after_seller * (1.0 - w_fee) - w_fix), 2)
    net_profit = round(el_net_payout - total_buy, 2)
    roi_pct = round((net_profit / total_buy * 100.0), 1) if total_buy > 0 else 0.0

    req_profit = float(cfg.get("default_min_profit_usd", 3.0) if min_profit_usd is None else min_profit_usd)
    req_roi = float(cfg.get("default_min_roi_pct", 25.0) if min_roi_pct is None else min_roi_pct)
    target_profit = max(0.0, req_profit, total_buy * max(0.0, req_roi) / 100.0)

    breakeven = round((total_buy + w_fix) / net_mult, 2) if total_buy > 0 else 0.0
    floor_price = round((total_buy + target_profit + w_fix) / net_mult, 2) if total_buy > 0 else 0.0
    # Round floor UP to nearest cent so repricer never undershoots breakeven+margin
    if total_buy > 0:
        floor_price = math.ceil(((total_buy + target_profit + w_fix) / net_mult) * 100.0) / 100.0

    return {
        "buy_raw_usd": round(buy_raw, 2),
        "buy_fee_pct": round(b_pct, 2),
        "buy_fee_fixed_usd": round(b_fix, 2),
        "total_buy_cost_usd": total_buy,
        "sell_price_usd": round(sell_raw, 2),
        "eldorado_seller_fee_pct": round(s_fee * 100.0, 2),
        "eldorado_withdrawal_fee_pct": round(w_fee * 100.0, 2),
        "eldorado_net_payout_usd": el_net_payout,
        "net_profit_usd": net_profit,
        "roi_pct": roi_pct,
        "breakeven_price_usd": breakeven,
        "floor_price_usd": floor_price,
    }


def build_seo_title(sku_or_item: dict[str, Any], extracted_val: int = 0, secondary_val: int = 0) -> str:
    """Build a concise, high-ranking Eldorado SEO title (no emoji spam, <= 140 chars)."""
    game = str(sku_or_item.get("game_name") or "").strip()
    reg = str(sku_or_item.get("region") or "").strip().upper()
    plat = str(sku_or_item.get("platform") or "").strip().upper()
    res_name = str(sku_or_item.get("resource_name") or "").strip()
    res_val = int(extracted_val or sku_or_item.get("resource_min") or 0)
    sec_name = str(sku_or_item.get("secondary_name") or "").strip()
    sec_val = int(secondary_val or sku_or_item.get("secondary_min") or 0)

    parts: list[str] = []
    if game:
        parts.append(game)
    if reg and reg not in ("ALL", "ANY"):
        parts.append(reg)
    if plat and plat not in ("ALL", "ANY"):
        parts.append("iOS" if plat == "IOS" else plat.title())
    if res_val > 0 and res_name:
        res_fmt = f"{res_val // 1000}K+" if res_val >= 10000 and res_val % 1000 == 0 else f"{res_val:,}+".replace(",", "")
        parts.append(f"{res_fmt} {res_name}")
    if sec_val > 0 and sec_name:
        parts.append(f"{sec_val}+ {sec_name}")
    parts.append("Full Email Access")
    return " | ".join(parts)[:140]


def build_seo_description(sku_or_item: dict[str, Any], extracted_val: int = 0, secondary_val: int = 0) -> str:
    """Build a clean, buyer-trust Eldorado description with transfer & safety instructions."""
    game = str(sku_or_item.get("game_name") or "Account").strip()
    reg = str(sku_or_item.get("region") or "Global").strip().upper()
    plat = str(sku_or_item.get("platform") or "All Platforms").strip()
    res_name = str(sku_or_item.get("resource_name") or "").strip()
    res_val = int(extracted_val or sku_or_item.get("resource_min") or 0)
    sec_name = str(sku_or_item.get("secondary_name") or "").strip()
    sec_val = int(secondary_val or sku_or_item.get("secondary_min") or 0)
    lines = [
        f"{game} — Verified Account · Instant Automatic Delivery",
        "",
        "Specifications:",
        f"- Region / Server: {reg}",
        f"- Platform: {plat}",
    ]
    if res_val > 0 and res_name:
        lines.append(f"- {res_name}: {res_val:,}+".replace(",", " "))
    if sec_val > 0 and sec_name:
        lines.append(f"- {sec_name}: {sec_val:,}+".replace(",", " "))
    lines.extend([
        "- Full email access included",
        "",
        "After Purchase:",
        "1. Log in and verify all listed resources immediately.",
        "2. Change the email and password to secure full ownership.",
        "3. Avoid using public VPNs during your first logins.",
        "4. Please record your screen from login in case of any dispute.",
        "",
        "Message us anytime if you need help — fast support guaranteed.",
    ])
    return "\n".join(lines)[:1950]


class ArbitrageStore:
    """Thread-safe JSON persistence strictly separated from Chess seller_vault.json."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else (BASE_DIR / "arbitrage_store.json")
        self._lock = threading.RLock()
        self._data: dict[str, Any] = self._load()

    def _default_data(self) -> dict[str, Any]:
        return {
            "config": copy.deepcopy(DEFAULT_CONFIG),
            "watchlist": copy.deepcopy(DEFAULT_WATCHLIST),
            "alerts": [],
            "inventory": [],
            "snapshots": {},
            "last_scan_at": "",
            "last_scan_duration_ms": 0,
            "source_health": {},
            "reprice_history": [],
            "chess_intel": {},
            "dismissed_keys": [],
        }

    def _load(self) -> dict[str, Any]:
        base = self._default_data()
        if not self.path.is_file():
            return base
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return base
            cfg = copy.deepcopy(DEFAULT_CONFIG)
            if isinstance(raw.get("config"), dict):
                cfg.update(raw["config"])
                if isinstance(raw["config"].get("sources_enabled"), dict):
                    src = dict(DEFAULT_CONFIG["sources_enabled"])
                    src.update(raw["config"]["sources_enabled"])
                    cfg["sources_enabled"] = src
            base["config"] = cfg
            if isinstance(raw.get("watchlist"), list) and raw["watchlist"]:
                defaults_by_id = {d["id"]: d for d in DEFAULT_WATCHLIST}
                migrated_wl: list[dict[str, Any]] = []
                for row in raw["watchlist"]:
                    if not isinstance(row, dict):
                        continue
                    item = dict(row)
                    d_ref = defaults_by_id.get(str(item.get("id") or ""))
                    if d_ref:
                        # Auto-fill newly verified G2G slugs without overwriting custom user values
                        if not str(item.get("g2g_seo_term") or "").strip() and d_ref.get("g2g_seo_term"):
                            item["g2g_seo_term"] = d_ref["g2g_seo_term"]
                    migrated_wl.append(item)
                base["watchlist"] = migrated_wl or copy.deepcopy(DEFAULT_WATCHLIST)
            for k in ("alerts", "inventory", "reprice_history", "dismissed_keys"):
                if isinstance(raw.get(k), list):
                    base[k] = raw[k]
            for k in ("snapshots", "source_health", "chess_intel"):
                if isinstance(raw.get(k), dict):
                    base[k] = raw[k]
            base["last_scan_at"] = str(raw.get("last_scan_at") or "")
            base["last_scan_duration_ms"] = int(raw.get("last_scan_duration_ms") or 0)
            return base
        except Exception:
            return base

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cfg = self._data["config"]
            for k, v in (patch or {}).items():
                if k == "sources_enabled" and isinstance(v, dict):
                    cfg.setdefault("sources_enabled", {}).update({sk: bool(sv) for sk, sv in v.items()})
                elif k in DEFAULT_CONFIG:
                    if isinstance(DEFAULT_CONFIG[k], bool):
                        cfg[k] = bool(v)
                    elif isinstance(DEFAULT_CONFIG[k], float):
                        try:
                            cfg[k] = float(v)
                        except Exception:
                            pass
                    elif isinstance(DEFAULT_CONFIG[k], int):
                        try:
                            cfg[k] = int(v)
                        except Exception:
                            pass
                    else:
                        cfg[k] = v
            cfg["scan_interval_sec"] = max(60, int(cfg.get("scan_interval_sec") or 180))
            cfg["eldorado_seller_fee_pct"] = max(0.0, min(50.0, float(cfg.get("eldorado_seller_fee_pct") or 15.0)))
            cfg["eldorado_withdrawal_fee_pct"] = max(0.0, min(30.0, float(cfg.get("eldorado_withdrawal_fee_pct") or 4.0)))
            cfg["eur_to_usd"] = max(0.5, min(2.0, float(cfg.get("eur_to_usd") or 1.08)))
            self._save_locked()
            return copy.deepcopy(cfg)

    def upsert_sku(self, sku: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            sid = str(sku.get("id") or "").strip() or f"sku_{uuid.uuid4().hex[:8]}"
            clean = {
                "id": sid,
                "enabled": bool(sku.get("enabled", True)),
                "game_name": str(sku.get("game_name") or "").strip()[:80],
                "label": str(sku.get("label") or "").strip()[:100],
                "eldorado_game_id": str(sku.get("eldorado_game_id") or "").strip(),
                "eldorado_search": str(sku.get("eldorado_search") or "").strip(),
                "funpay_lot_id": str(sku.get("funpay_lot_id") or "").strip(),
                "g2g_seo_term": str(sku.get("g2g_seo_term") or "").strip(),
                "region": str(sku.get("region") or "GLOBAL").strip().upper(),
                "platform": str(sku.get("platform") or "ALL").strip().upper(),
                "resource_name": str(sku.get("resource_name") or "").strip()[:40],
                "resource_regex": str(sku.get("resource_regex") or "").strip(),
                "resource_min": max(0, int(sku.get("resource_min") or 0)),
                "secondary_name": str(sku.get("secondary_name") or "").strip()[:40],
                "secondary_regex": str(sku.get("secondary_regex") or "").strip(),
                "secondary_min": max(0, int(sku.get("secondary_min") or 0)),
                "must_include_any": [str(x).strip() for x in (sku.get("must_include_any") or []) if str(x).strip()],
                "must_include_all": [str(x).strip() for x in (sku.get("must_include_all") or []) if str(x).strip()],
                "must_exclude": [str(x).strip() for x in (sku.get("must_exclude") or []) if str(x).strip()],
                "min_profit_usd": max(0.0, float(sku.get("min_profit_usd") or 0.0)),
                "min_roi_pct": max(0.0, float(sku.get("min_roi_pct") or 0.0)),
                "z2u_url": str(sku.get("z2u_url") or "").strip(),
                "eldorado_url": str(sku.get("eldorado_url") or "").strip(),
                "notes": str(sku.get("notes") or "").strip()[:300],
            }
            wl = self._data["watchlist"]
            for i, row in enumerate(wl):
                if row.get("id") == sid:
                    wl[i] = clean
                    self._save_locked()
                    return copy.deepcopy(clean)
            wl.append(clean)
            self._save_locked()
            return copy.deepcopy(clean)

    def delete_sku(self, sku_id: str) -> bool:
        with self._lock:
            before = len(self._data["watchlist"])
            self._data["watchlist"] = [x for x in self._data["watchlist"] if x.get("id") != sku_id]
            changed = len(self._data["watchlist"]) != before
            if changed:
                self._data["snapshots"].pop(sku_id, None)
                self._save_locked()
            return changed

    def toggle_sku(self, sku_id: str, enabled: bool) -> bool:
        with self._lock:
            for row in self._data["watchlist"]:
                if row.get("id") == sku_id:
                    row["enabled"] = bool(enabled)
                    self._save_locked()
                    return True
            return False

    def reset_watchlist_defaults(self) -> list[dict[str, Any]]:
        with self._lock:
            self._data["watchlist"] = copy.deepcopy(DEFAULT_WATCHLIST)
            self._save_locked()
            return copy.deepcopy(self._data["watchlist"])

    def save_chess_intel(self, intel: dict[str, Any]) -> None:
        with self._lock:
            self._data["chess_intel"] = intel
            self._save_locked()

    def save_scan_results(
        self,
        snapshots: dict[str, Any],
        new_alerts: list[dict[str, Any]],
        source_health: dict[str, Any],
        duration_ms: int,
    ) -> int:
        with self._lock:
            now_s = _now_iso()
            self._data["snapshots"] = snapshots
            self._data["source_health"] = source_health
            self._data["last_scan_at"] = now_s
            self._data["last_scan_duration_ms"] = int(duration_ms)
            by_key: dict[str, dict[str, Any]] = {}
            last_price_by_offer: dict[str, float] = {}
            dismissed_set = {str(x) for x in (self._data.get("dismissed_keys") or [])}
            for old in self._data["alerts"]:
                dk = str(old.get("dedup_key") or "")
                old["is_live"] = False
                if dk:
                    by_key[dk] = old
                    parts = dk.rsplit(":", 1)
                    if len(parts) == 2:
                        try:
                            prev_p = float(parts[1])
                            okey = parts[0]
                            if okey not in last_price_by_offer or prev_p < last_price_by_offer[okey]:
                                last_price_by_offer[okey] = prev_p
                        except Exception:
                            pass
            added = 0
            for al in new_alerts:
                dk = str(al.get("dedup_key") or "")
                if dk and dk in dismissed_set:
                    continue
                if dk and dk in by_key:
                    ex_al = by_key[dk]
                    ex_al["last_seen_at"] = now_s
                    ex_al["seen_count"] = int(ex_al.get("seen_count") or 1) + 1
                    ex_al["is_live"] = True
                    ex_al["ref_eldorado_title"] = al.get("ref_eldorado_title") or ex_al.get("ref_eldorado_title")
                    ex_al["ref_eldorado_url"] = al.get("ref_eldorado_url") or ex_al.get("ref_eldorado_url")
                    ex_al["ref_eldorado_price_usd"] = al.get("ref_eldorado_price_usd") or ex_al.get("ref_eldorado_price_usd")
                    ex_al["economics"] = al.get("economics") or ex_al.get("economics")
                    ex_al["purity"] = al.get("purity") or ex_al.get("purity")
                    ex_al["match_confidence"] = al.get("match_confidence") or ex_al.get("match_confidence")
                    ex_al["bench_sample_count"] = al.get("bench_sample_count") or ex_al.get("bench_sample_count")
                    for extra_k in ("opportunity_score", "expected_profit_usd", "liquidity", "source_discount_pct", "score_reasons"):
                        if extra_k in al:
                            ex_al[extra_k] = al[extra_k]
                    continue
                # Detect genuine price drop vs an older alert for the same (sku, source, offer_id)
                parts = dk.rsplit(":", 1) if dk else []
                if len(parts) == 2:
                    try:
                        cur_p = float(parts[1])
                        prev_p = last_price_by_offer.get(parts[0])
                        if prev_p is not None and prev_p > 0 and cur_p < prev_p - 0.01:
                            al["prev_price_usd"] = round(prev_p, 2)
                            al["price_delta_usd"] = round(cur_p - prev_p, 2)
                    except Exception:
                        pass
                al["first_seen_at"] = al.get("ts") or now_s
                al["last_seen_at"] = now_s
                al["seen_count"] = 1
                al["is_live"] = True
                self._data["alerts"].insert(0, al)
                if dk:
                    by_key[dk] = al
                added += 1
            # Keep live alerts first, then newest historical
            self._data["alerts"].sort(key=lambda a: (bool(a.get("is_live")), str(a.get("last_seen_at") or a.get("ts") or "")), reverse=True)
            self._data["alerts"] = self._data["alerts"][:150]
            self._save_locked()
            return added

    def dismiss_alert(self, alert_id: str) -> bool:
        with self._lock:
            target = next((a for a in self._data["alerts"] if a.get("id") == alert_id), None)
            if not target:
                return False
            dk = str(target.get("dedup_key") or "").strip()
            if dk:
                dks = list(self._data.get("dismissed_keys") or [])
                if dk not in dks:
                    dks.insert(0, dk)
                self._data["dismissed_keys"] = dks[:300]
            self._data["alerts"] = [a for a in self._data["alerts"] if a.get("id") != alert_id]
            self._save_locked()
            return True

    def prune_stale_alerts(self) -> int:
        with self._lock:
            before = len(self._data["alerts"])
            self._data["alerts"] = [a for a in self._data["alerts"] if a.get("is_live") is not False]
            removed = before - len(self._data["alerts"])
            if removed:
                self._save_locked()
            return removed

    def clear_alerts(self) -> None:
        with self._lock:
            self._data["alerts"] = []
            self._data["dismissed_keys"] = []
            self._save_locked()

    def upsert_inventory_item(self, item: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            iid = str(item.get("id") or "").strip() or f"arb_{uuid.uuid4().hex[:8]}"
            cfg = self._data["config"]
            source = str(item.get("source") or "funpay").strip().lower()
            buy_price = max(0.0, float(item.get("buy_price_usd") or 0.0))
            min_prof = item.get("min_profit_usd")
            min_roi = item.get("min_roi_pct")
            sell_price = float(item.get("sell_price_usd") or 0.0)
            econ = compute_economics(
                buy_price,
                sell_price if sell_price > 0 else 1.0,
                source,
                cfg,
                min_profit_usd=float(min_prof) if min_prof not in (None, "") else None,
                min_roi_pct=float(min_roi) if min_roi not in (None, "") else None,
            )
            floor_price = max(econ["floor_price_usd"], float(item.get("floor_price_override_usd") or 0.0))
            eff_sell = round(sell_price if sell_price > 0 else floor_price, 2)
            # Recompute payout at eff_sell
            econ_eff = compute_economics(
                buy_price,
                eff_sell,
                source,
                cfg,
                min_profit_usd=float(min_prof) if min_prof not in (None, "") else None,
                min_roi_pct=float(min_roi) if min_roi not in (None, "") else None,
            )
            existing = next((x for x in self._data["inventory"] if x.get("id") == iid), None)
            clean = {
                "id": iid,
                "sku_id": str(item.get("sku_id") or (existing or {}).get("sku_id") or "").strip(),
                "game_name": str(item.get("game_name") or (existing or {}).get("game_name") or "").strip(),
                "eldorado_game_id": str(item.get("eldorado_game_id") or (existing or {}).get("eldorado_game_id") or "").strip(),
                "region": str(item.get("region") or (existing or {}).get("region") or "GLOBAL").strip().upper(),
                "platform": str(item.get("platform") or (existing or {}).get("platform") or "ALL").strip().upper(),
                "source": source,
                "source_url": str(item.get("source_url") or (existing or {}).get("source_url") or "").strip(),
                "source_seller": str(item.get("source_seller") or (existing or {}).get("source_seller") or "").strip(),
                "buy_price_usd": round(buy_price, 2),
                "total_buy_cost_usd": econ_eff["total_buy_cost_usd"],
                "min_profit_usd": float(min_prof) if min_prof not in (None, "") else float(cfg.get("default_min_profit_usd", 3.0)),
                "min_roi_pct": float(min_roi) if min_roi not in (None, "") else float(cfg.get("default_min_roi_pct", 25.0)),
                "floor_price_usd": round(floor_price, 2),
                "floor_price_override_usd": round(float(item.get("floor_price_override_usd") or 0.0), 2),
                "sell_price_usd": eff_sell,
                "expected_net_profit_usd": econ_eff["net_profit_usd"],
                "expected_roi_pct": econ_eff["roi_pct"],
                "title": str(item.get("title") or (existing or {}).get("title") or "").strip()[:140],
                "description": str(item.get("description") or (existing or {}).get("description") or "").strip()[:2000],
                "login": str(item.get("login") if "login" in item else (existing or {}).get("login") or "").strip(),
                "password": str(item.get("password") if "password" in item else (existing or {}).get("password") or ""),
                "email": str(item.get("email") if "email" in item else (existing or {}).get("email") or "").strip(),
                "email_password": str(item.get("email_password") if "email_password" in item else (existing or {}).get("email_password") or ""),
                "additional_note": str(item.get("additional_note") if "additional_note" in item else (existing or {}).get("additional_note") or "").strip(),
                "status": str(item.get("status") or (existing or {}).get("status") or "stock").strip().lower(),
                "offer_id": str(item.get("offer_id") if "offer_id" in item else (existing or {}).get("offer_id") or "").strip(),
                "auto_reprice": bool(item.get("auto_reprice", (existing or {}).get("auto_reprice", True))),
                "created_at": str((existing or {}).get("created_at") or _now_iso()),
                "updated_at": _now_iso(),
            }
            if existing is not None:
                idx = self._data["inventory"].index(existing)
                self._data["inventory"][idx] = clean
            else:
                self._data["inventory"].insert(0, clean)
            self._save_locked()
            return copy.deepcopy(clean)

    def delete_inventory_item(self, item_id: str) -> bool:
        with self._lock:
            before = len(self._data["inventory"])
            self._data["inventory"] = [x for x in self._data["inventory"] if x.get("id") != item_id]
            changed = len(self._data["inventory"]) != before
            if changed:
                self._save_locked()
            return changed

    def record_reprice_log(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._data["reprice_history"].insert(0, entry)
            self._data["reprice_history"] = self._data["reprice_history"][:80]
            self._save_locked()


def _parse_eldorado_page_rows(raw_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in raw_rows:
        o = row.get("offer") or {}
        u = row.get("user") or {}
        uo = row.get("userOrderInfo") or {}
        pos = int(uo.get("positiveCount") or 0)
        neg = int(uo.get("negativeCount") or 0)
        tot = pos + neg
        rate = round((pos / tot * 100.0), 1) if tot > 0 else 0.0
        env_vals = [str(ev.get("value") or "") for ev in (o.get("tradeEnvironmentValues") or []) if isinstance(ev, dict)]
        price_usd = float(((o.get("pricePerUnitInUSD") or {}).get("amount")) or 0.0)
        if price_usd <= 0:
            continue
        oid = str(o.get("id") or "")
        alias = str(o.get("gameSeoAlias") or "")
        gdt = str(o.get("guaranteedDeliveryTime") or "").lower()
        out.append({
            "source": "eldorado",
            "offer_id": oid,
            "game_id": str(o.get("gameId") or ""),
            "title": str(o.get("offerTitle") or ""),
            "description": str(o.get("description") or "")[:500],
            "env_text": " ".join(env_vals),
            "price_usd": round(price_usd, 2),
            "price_native": f"${price_usd:.2f}",
            "instant": "instant" in gdt,
            "seller": str(u.get("username") or "?"),
            "seller_reviews": tot,
            "seller_rating_pct": rate,
            "seller_verified": bool(u.get("isVerifiedSeller")),
            "url": f"https://www.eldorado.gg/{alias}/oa/{oid}" if (alias and oid) else "",
        })
    return out


def _fetch_eldorado_offers(
    game_id: str,
    search_query: str = "",
    page_size: int = 50,
    timeout: float = 10.0,
    max_pages: int = 1,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    ps = max(10, min(50, page_size))
    headers = {**_DEFAULT_HEADERS, "Accept": "application/json"}

    def _one(page_idx: int) -> tuple[list[dict[str, Any]], int, int, str]:
        params: dict[str, str] = {
            "category": "Account",
            "gameId": str(game_id),
            "pageIndex": str(page_idx),
            "pageSize": str(ps),
            "offerSortingCriterion": "Price",
            "isAscending": "true",
        }
        if search_query:
            params["searchQuery"] = search_query
        r = requests.get(ELDORADO_PUBLIC_OFFERS_URL, params=params, headers=headers, timeout=timeout)
        if r.status_code != 200:
            return [], 0, r.status_code, f"HTTP {r.status_code}"
        payload = r.json()
        rows = _parse_eldorado_page_rows(payload.get("results") or [])
        return rows, int(payload.get("recordCount") or len(rows)), 200, ""

    rows1, total, status, err = _one(1)
    if err:
        return [], {"ok": False, "status": status, "error": err}

    all_rows: list[dict[str, Any]] = list(rows1)
    seen_ids: set[str] = {x["offer_id"] for x in rows1 if x.get("offer_id")}
    pages_wanted = min(max(1, int(max_pages)), max(1, math.ceil(total / ps))) if total > ps else 1
    if pages_wanted > 1:
        with ThreadPoolExecutor(max_workers=min(4, pages_wanted - 1)) as ex:
            futs = [ex.submit(_one, p) for p in range(2, pages_wanted + 1)]
            for fut in as_completed(futs):
                try:
                    extra, _, _, e = fut.result()
                    if e:
                        continue
                    for item in extra:
                        oid = item.get("offer_id")
                        if oid and oid in seen_ids:
                            continue
                        if oid:
                            seen_ids.add(oid)
                        all_rows.append(item)
                except Exception:
                    pass
    all_rows.sort(key=lambda x: x["price_usd"])
    return all_rows, {"ok": True, "status": 200, "count": len(all_rows), "total": total, "pages_fetched": pages_wanted}


def _strip_tags(s: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html_lib.unescape(txt)).strip()


def _fetch_funpay_lot(lot_id: str, eur_to_usd: float = 1.08, timeout: float = 10.0) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    url = FUNPAY_LOT_URL_TMPL.format(lot_id=lot_id)
    r = requests.get(url, headers={**_DEFAULT_HEADERS, "Accept": "text/html"}, timeout=timeout)
    if r.status_code != 200:
        return [], {"ok": False, "status": r.status_code, "error": f"HTTP {r.status_code}"}
    low = r.text.lower()
    if "cf-challenge" in low or "verify you are human" in low:
        return [], {"ok": False, "status": r.status_code, "error": "Anti-bot / vérification détectée (ignoré)"}
    items = re.findall(
        r'<a href="(https://funpay\.com/en/lots/offer\?id=(\d+))" class="tc-item[^"]*"([^>]*)>(.*?)</a>',
        r.text,
        re.S,
    )
    out: list[dict[str, Any]] = []
    for offer_url, oid, attrs, inner in items:
        dm = re.search(r'class="tc-desc-text"[^>]*>(.*?)</div>', inner, re.S)
        desc = _strip_tags(dm.group(1)) if dm else ""
        pm = re.search(r'class="tc-price"[^>]*data-s="([^"]+)"[^>]*>(.*?)</div>', inner, re.S)
        if not pm:
            continue
        try:
            price_num = float(pm.group(1))
        except Exception:
            continue
        price_txt = _strip_tags(pm.group(2))
        if "$" in price_txt and "€" not in price_txt:
            price_usd = price_num
        elif "₽" in price_txt:
            # Skip RUB-only uncalibrated listings rather than guessing FX
            continue
        else:
            price_usd = price_num * float(eur_to_usd or 1.08)
        um = re.search(r'class="media-user-name"[^>]*>(.*?)</div>', inner, re.S)
        rm = re.search(r'class="rating-mini-count"[^>]*>(\d+)<', inner)
        st = re.search(r'rating-stars rating-(\d)', inner)
        seller = _strip_tags(um.group(1)) if um else "?"
        revs = int(rm.group(1)) if rm else 0
        stars = int(st.group(1)) if st else 0
        is_auto = 'data-auto="1"' in attrs or "auto-dlv" in inner
        out.append({
            "source": "funpay",
            "offer_id": oid,
            "game_id": "",
            "title": desc,
            "description": "",
            "env_text": "",
            "price_usd": round(price_usd, 2),
            "price_native": price_txt or f"{price_num:.2f} €",
            "instant": is_auto,
            "seller": seller,
            "seller_reviews": revs,
            "seller_rating_pct": round(stars / 5.0 * 100.0, 1) if stars else 0.0,
            "seller_stars": stars,
            "online": 'data-online="1"' in attrs,
            "url": offer_url,
        })
    return out, {"ok": True, "status": 200, "count": len(out)}


def _parse_g2g_rows(rows: list[dict[str, Any]], seo_term: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for x in rows:
        try:
            price_usd = float(x.get("converted_unit_price") or x.get("unit_price") or 0.0)
        except Exception:
            price_usd = 0.0
        if price_usd <= 0:
            continue
        oid = str(x.get("offer_id") or "")
        sat = float(x.get("satisfaction_rate") or 0.0)
        dm = str(x.get("delivery_mode") or "").lower()
        out.append({
            "source": "g2g",
            "offer_id": oid,
            "game_id": "",
            "title": str(x.get("title") or ""),
            "description": str(x.get("description") or "")[:400],
            "env_text": "",
            "price_usd": round(price_usd, 2),
            "price_native": f"${price_usd:.2f}",
            "instant": ("instant" in dm or "auto" in dm),
            "seller": str(x.get("username") or "?"),
            "seller_reviews": int(x.get("completed_orders") or 0),
            "seller_rating_pct": round(sat * 100.0, 1) if 0 < sat <= 1.0 else round(sat, 1),
            "seller_g2g_flag": sat,
            "url": f"https://www.g2g.com/categories/{seo_term}/offer/{oid}" if oid else "",
        })
    return out


def _fetch_g2g_offers(seo_term: str, query: str = "", timeout: float = 9.0) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    headers = {**_DEFAULT_HEADERS, "Accept": "application/json"}
    queries = [query] if query else [""]
    if query.isdigit() and int(query) >= 1000 and int(query) % 1000 == 0:
        queries.append(f"{int(query) // 1000}k")
    chunks: list[list[dict[str, Any]]] = []
    last_error = ""
    last_status = 0
    for q in queries:
        for page in (1, 2):
            params: dict[str, str] = {
                "seo_term": seo_term,
                "country": "US",
                "currency": "USD",
                "page_size": "40",
                "page": str(page),
                "sort": "lowest_price",
            }
            if q:
                params["q"] = q
            try:
                r = requests.get(G2G_PUBLIC_SEARCH_URL, params=params, headers=headers, timeout=timeout)
            except requests.Timeout:
                last_error = "Timeout G2G (CDN lent)"
                last_status = 0
                break
            except Exception as exc:
                last_error = str(exc)[:100]
                last_status = 0
                break
            last_status = r.status_code
            if r.status_code != 200:
                last_error = f"HTTP {r.status_code}"
                break
            rows = ((r.json().get("payload") or {}).get("results")) or []
            parsed = _parse_g2g_rows(rows, seo_term)
            chunks.append(parsed)
            if len(rows) < 40:
                break
    merged = merge_offer_rows(chunks)
    if not merged and last_error:
        return [], {"ok": False, "status": last_status, "error": last_error}
    return merged, {"ok": True, "status": 200, "count": len(merged)}


def _is_safe_seller(offer: dict[str, Any], cfg: dict[str, Any]) -> bool:
    src = offer.get("source")
    if src == "eldorado":
        return (
            int(offer.get("seller_reviews") or 0) >= int(cfg.get("min_eldorado_reviews") or 50)
            and float(offer.get("seller_rating_pct") or 0.0) >= float(cfg.get("min_eldorado_rating_pct") or 97.0)
        )
    if src == "funpay":
        if bool(cfg.get("funpay_auto_only")) and not offer.get("instant"):
            return False
        return (
            int(offer.get("seller_reviews") or 0) >= int(cfg.get("min_funpay_reviews") or 50)
            and int(offer.get("seller_stars") or 0) >= int(cfg.get("min_funpay_stars") or 5)
        )
    if src == "g2g":
        min_flag = float(cfg.get("min_g2g_rating") or 1)
        return float(offer.get("seller_g2g_flag") or 0.0) >= min_flag
    return True


def _pick_benchmark_price(safe_el_prices: list[float], mode: str) -> float:
    if not safe_el_prices:
        return 0.0
    ordered = sorted(safe_el_prices)
    if mode == "lowest_safe":
        return ordered[0]
    if mode == "median_safe":
        return float(statistics.median(ordered))
    # Default: p25_safe (conservative 25th percentile capped by 2nd-cheapest safe competitor so
    # mega-sellers like CNLTeam never get ignored when deeper pages pull in higher-priced tiers).
    idx = max(0, min(len(ordered) - 1, int(math.floor((len(ordered) - 1) * 0.25))))
    p25 = ordered[idx]
    if len(ordered) >= 2:
        return min(p25, ordered[1])
    return p25


def build_market_search_queries(sku: dict[str, Any]) -> list[str]:
    """Build Eldorado/G2G query variants so '50k' titles are not missed by a '50000' search."""
    queries: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        q = str(raw or "").strip()
        key = q.lower()
        if q and key not in seen:
            seen.add(key)
            queries.append(q)

    _add(sku.get("eldorado_search"))
    res_min = int(sku.get("resource_min") or 0)
    if res_min > 0:
        _add(str(res_min))
        if res_min >= 1000 and res_min % 1000 == 0:
            _add(f"{res_min // 1000}k")
            _add(f"{res_min // 1000}K")
        elif res_min >= 1000:
            compact = f"{res_min / 1000:.1f}".rstrip("0").rstrip(".")
            _add(f"{compact}k")
    return queries[:4]


def merge_offer_rows(chunks: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for rows in chunks:
        for item in rows:
            oid = str(item.get("offer_id") or "")
            if oid and oid in seen:
                continue
            if oid:
                seen.add(oid)
            out.append(item)
    out.sort(key=lambda x: float(x.get("price_usd") or 0.0))
    return out


def pick_tier_benchmark(
    bench_pool: list[dict[str, Any]],
    cand: dict[str, Any],
    fallback_price: float,
    mode: str,
) -> tuple[float, list[dict[str, Any]]]:
    """Reprice against Eldorado comps in a nearby resource band when enough samples exist."""
    val = int((cand.get("specs") or {}).get("resource_val") or 0)
    cand_id = str(cand.get("offer_id") or "")
    pool = [x for x in bench_pool if str(x.get("offer_id") or "") != cand_id]
    if val <= 0 or len(pool) < 3:
        prices = [float(x["price_usd"]) for x in pool] or [fallback_price]
        return (_pick_benchmark_price(prices, mode) if pool else fallback_price), (pool or bench_pool)
    lo = int(val * 0.85)
    hi = int(val * 1.45)
    tier = [
        x for x in pool
        if lo <= int((x.get("specs") or {}).get("resource_val") or 0) <= hi
    ]
    if len(tier) >= 3:
        return _pick_benchmark_price([float(x["price_usd"]) for x in tier], mode), tier
    prices = [float(x["price_usd"]) for x in pool]
    return (_pick_benchmark_price(prices, mode) if prices else fallback_price), pool


def score_deal_opportunity(
    cand: dict[str, Any],
    econ: dict[str, Any],
    bench_pool: list[dict[str, Any]],
    src_matches: list[dict[str, Any]],
) -> dict[str, Any]:
    """Rank a verified deal by expected net profit, liquidity, seller quality and source discount."""
    net = float(econ.get("net_profit_usd") or 0.0)
    roi = float(econ.get("roi_pct") or 0.0)
    instant = bool(cand.get("instant"))
    reviews = int(cand.get("seller_reviews") or 0)
    rating = float(cand.get("seller_rating_pct") or 0.0)
    liq_n = len(bench_pool)
    liquidity = min(1.0, liq_n / 6.0)
    src = str(cand.get("source") or "")
    src_prices = [float(x["price_usd"]) for x in src_matches if str(x.get("source") or "") == src]
    src_med = float(statistics.median(src_prices)) if src_prices else float(cand.get("price_usd") or 0.0)
    src_disc = max(0.0, (src_med - float(cand.get("price_usd") or 0.0)) / src_med) if src_med > 0 else 0.0
    conf = 1.0 if (liq_n >= 4 and not cand.get("is_bundle")) else (0.82 if liq_n >= 2 else 0.60)
    if cand.get("is_bundle"):
        conf *= 0.70
    seller_mult = 1.0 if (reviews >= 100 and rating >= 98.0) else 0.90
    speed_mult = 1.08 if instant else 0.90
    expected = round(max(0.0, net) * liquidity * conf * seller_mult * speed_mult, 2)
    score = int(min(100, max(0, (
        min(40, max(0.0, net) * 4.0)
        + min(20.0, max(0.0, roi) / 2.0)
        + (12 if instant else 4)
        + min(12.0, src_disc * 40.0)
        + min(10, liq_n)
        + (6 if reviews >= 80 else 2)
    ))))
    reasons: list[str] = []
    if net >= 4:
        reasons.append("marge nette solide")
    if src_disc >= 0.18:
        reasons.append("sous la médiane source")
    if instant:
        reasons.append("livraison instantanée")
    if liq_n >= 4:
        reasons.append("revente liquide")
    if cand.get("is_bundle"):
        reasons.append("combo à vérifier")
    return {
        "opportunity_score": score,
        "expected_profit_usd": expected,
        "liquidity": round(liquidity, 2),
        "source_discount_pct": round(src_disc * 100.0, 1),
        "score_reasons": reasons[:4],
    }


class ArbitrageManager:
    """Orchestrates live scanning, background polling, alerts, margin calculator, and safe Eldorado repricing."""

    def __init__(
        self,
        api_client: Any,
        store: Optional[ArbitrageStore] = None,
        log_fn: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.api = api_client
        self.store = store or ArbitrageStore()
        self._external_log = log_fn
        self._logs: deque[dict[str, str]] = deque(maxlen=100)
        self._scan_lock = threading.Lock()
        self._scanning = False
        self._scan_phase = ""
        self._scan_progress_pct = 0
        self._next_scan_at = 0.0
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _log(self, msg: str, level: str = "info") -> None:
        entry = {"ts": datetime.now().strftime("%H:%M:%S"), "level": level, "msg": msg}
        self._logs.appendleft(entry)
        if self._external_log:
            try:
                self._external_log(f"[Arbitrage] {msg}", level)
            except Exception:
                pass

    def refresh_fx_rate(self) -> dict[str, Any]:
        try:
            r = requests.get(FX_API_URL, timeout=6.0)
            if r.status_code == 200:
                usd = float(((r.json().get("rates") or {}).get("USD")) or 0.0)
                if 0.8 <= usd <= 1.5:
                    ts = _now_iso()
                    self.store.update_config({"eur_to_usd": round(usd, 4), "fx_updated_at": ts})
                    self._log(f"Taux EUR→USD mis à jour : {usd:.4f}", "ok")
                    return {"ok": True, "eur_to_usd": round(usd, 4), "fx_updated_at": ts}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": "Taux FX indisponible"}

    def start_scanner(self) -> dict[str, Any]:
        if self._thread and self._thread.is_alive():
            return {"ok": True, "running": True}
        self._stop_event.clear()

        def _loop() -> None:
            self._log("Scanner automatique démarré.", "ok")
            while not self._stop_event.is_set():
                try:
                    self.run_scan_cycle()
                    if bool(self.store.snapshot()["config"].get("reprice_auto_enabled")):
                        self.run_reprice_cycle(dry_run=False)
                except Exception as exc:
                    self._log(f"Erreur cycle scanner : {exc}", "error")
                interval = max(60, int(self.store.snapshot()["config"].get("scan_interval_sec") or 180))
                self._next_scan_at = time.time() + interval
                self._stop_event.wait(interval)
            self._next_scan_at = 0.0
            self._log("Scanner automatique arrêté.", "info")

        self._thread = threading.Thread(target=_loop, name="EldoradoArbitrageScanner", daemon=True)
        self._thread.start()
        return {"ok": True, "running": True}

    def stop_scanner(self) -> dict[str, Any]:
        self._stop_event.set()
        self._next_scan_at = 0.0
        return {"ok": True, "running": False}

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop_event.is_set())

    def _set_progress(self, phase: str, pct: int) -> None:
        self._scan_phase = phase
        self._scan_progress_pct = max(0, min(100, int(pct)))

    def run_chess_intel_scan(self) -> dict[str, Any]:
        """Deep live analysis of Eldorado Chess.com market (up to 600 offers across all ELO brackets)."""
        cfg = self.store.snapshot()["config"]
        own_name = str(cfg.get("own_seller_name") or "KeenHero-EuFk").strip().lower()
        t0 = time.monotonic()
        self._log("Analyse intelligente Chess.com (Eldorado gameId=547, jusqu'à 800 offres)…", "info")
        raw_offers, meta = _fetch_chess_market_offers(max_pages=16, timeout=9.0)
        if not meta.get("ok"):
            self._log(f"Échec analyse Chess.com : {meta.get('errors')} erreur(s).", "error")
            return {"ok": False, "error": "Impossible de lire les offres Chess.com sur Eldorado."}

        by_bracket: dict[str, list[dict[str, Any]]] = {b: [] for b in CHESS_BRACKET_ORDER}
        sellers_map: dict[str, dict[str, Any]] = {}
        parsed_all: list[dict[str, Any]] = []
        services_skipped = 0

        for o in raw_offers:
            intel = parse_chess_offer_intel(o)
            if intel["kind"] == "service":
                services_skipped += 1
                continue
            is_own = o["seller"].strip().lower() == own_name if own_name else False
            enriched = {**o, "intel": intel, "is_own": is_own}
            parsed_all.append(enriched)
            b = intel["bracket"]
            if b in by_bracket:
                by_bracket[b].append(enriched)
            sn = o["seller"]
            srec = sellers_map.setdefault(sn, {
                "seller": sn,
                "is_own": is_own,
                "offers": 0,
                "instant_offers": 0,
                "reviews": o["seller_reviews"],
                "rating_pct": o["seller_rating_pct"],
                "prices": [],
                "brackets": set(),
            })
            srec["offers"] += 1
            if o["instant"]:
                srec["instant_offers"] += 1
            srec["prices"].append(o["price_usd"])
            if b in by_bracket:
                srec["brackets"].add(b)

        brackets_out: list[dict[str, Any]] = []
        deals_out: list[dict[str, Any]] = []
        for b in CHESS_BRACKET_ORDER:
            rows = by_bracket[b]
            if not rows:
                continue
            comps = [x for x in rows if not x["is_own"] and not x["intel"]["is_range_bait"]]
            own_rows = [x for x in rows if x["is_own"]]
            safe_comps = [x for x in comps if x["seller_reviews"] >= 10 and x["seller_rating_pct"] >= 95.0]
            ref_rows = safe_comps if len(safe_comps) >= 2 else comps
            ref_prices = sorted([x["price_usd"] for x in ref_rows])
            p_min = ref_prices[0] if ref_prices else 0.0
            p_p25 = _pick_benchmark_price(ref_prices, "p25_safe") if ref_prices else 0.0
            p_med = float(statistics.median(ref_prices)) if ref_prices else 0.0
            p_max = ref_prices[-1] if ref_prices else 0.0
            own_min = min([x["price_usd"] for x in own_rows]) if own_rows else 0.0
            rec_price = round(max(0.05, p_p25 - 0.05), 2) if p_p25 > 0 else 0.0
            if not own_rows:
                verdict = "À créer"
                verdict_cls = "blue"
            elif p_p25 <= 0:
                verdict = "Seul vendeur"
                verdict_cls = "ok"
            elif own_min > p_med * 1.15:
                verdict = "Trop cher"
                verdict_cls = "warn"
            elif own_min < p_p25 * 0.72 and p_p25 >= 1.5:
                verdict = "Sous-coté (monte !)"
                verdict_cls = "ok"
            else:
                verdict = "Bien placé"
                verdict_cls = "ok"

            top_sellers = sorted(comps, key=lambda x: x["price_usd"])[:3]
            raw_min = min([x["price_usd"] for x in comps]) if comps else 0.0
            brackets_out.append({
                "bracket": b,
                "count": len(rows),
                "comp_count": len(comps),
                "seller_count": len({x["seller"] for x in comps}),
                "min_usd": round(p_min, 2),
                "min_raw_usd": round(raw_min, 2),
                "p25_usd": round(p_p25, 2),
                "median_usd": round(p_med, 2),
                "max_usd": round(p_max, 2),
                "own_min_usd": round(own_min, 2),
                "own_count": len(own_rows),
                "recommended_usd": rec_price,
                "verdict": verdict,
                "verdict_cls": verdict_cls,
                "top_sellers": [
                    {
                        "seller": s["seller"],
                        "price_usd": s["price_usd"],
                        "reviews": s["seller_reviews"],
                        "rating_pct": s["seller_rating_pct"],
                        "instant": s["instant"],
                        "safe": bool(s["seller_reviews"] >= 10 and s["seller_rating_pct"] >= 95.0),
                        "title": s["title"][:90],
                        "url": s["url"],
                    }
                    for s in top_sellers
                ],
            })

            # Score real underpriced Chess deals inside rated brackets (mode-aware Blitz vs Blitz / Rapid vs Rapid!)
            if b not in ("Fresh 800", "Fresh 1500", "Diamond / Premium", "OG / Ancien") and len(safe_comps) >= 3:
                by_mode_prices: dict[str, list[float]] = {}
                for sc in safe_comps:
                    mk = str(sc["intel"].get("mode") or "Elo")
                    by_mode_prices.setdefault(mk, []).append(sc["price_usd"])
                for cand in safe_comps:
                    if not cand["instant"]:
                        continue
                    if cand["intel"].get("is_range_bait") or cand.get("is_own"):
                        continue
                    cmode = str(cand["intel"].get("mode") or "Elo")
                    same_mode_ps = sorted(by_mode_prices.get(cmode) or [])
                    if len(same_mode_ps) >= 3:
                        eff_p25 = _pick_benchmark_price(same_mode_ps, "p25_safe")
                        eff_med = float(statistics.median(same_mode_ps))
                        eff_rec = round(max(0.05, eff_p25 - 0.05), 2)
                        bench_scope = cmode
                    else:
                        eff_p25, eff_med, eff_rec, bench_scope = p_p25, p_med, rec_price, "mix"
                    econ = compute_economics(cand["price_usd"], eff_rec if eff_rec > 0 else eff_p25, "eldorado", cfg, min_profit_usd=1.0, min_roi_pct=20.0)
                    disc_pct = round(((eff_med - cand["price_usd"]) / eff_med * 100.0), 1) if eff_med > 0 else 0.0
                    # Keep only flips that stay profitable after Eldorado buy + sell + withdrawal fees.
                    if econ["net_profit_usd"] < 0.75 or econ["roi_pct"] < 12.0:
                        continue
                    ranked = score_deal_opportunity(
                        {**cand, "is_bundle": False},
                        econ,
                        safe_comps,
                        safe_comps,
                    )
                    score = int(ranked["opportunity_score"])
                    score += 8 if cand["intel"]["has_email"] else 0
                    score += 6 if cmode == "Blitz" else 0
                    score = min(100, score)
                    tag = "Pépite" if (econ["net_profit_usd"] >= 1.5 and score >= 65) else "Intéressant"
                    elo_num = int(cand["intel"]["canonical_elo"] or 0)
                    deals_out.append({
                            "expected_profit_usd": ranked["expected_profit_usd"],
                            "score_reasons": ranked["score_reasons"],
                            "bracket": b,
                            "score": score,
                            "tag": tag,
                            "discount_pct": disc_pct,
                            "bench_scope": bench_scope,
                            "seller": cand["seller"],
                            "reviews": cand["seller_reviews"],
                            "rating_pct": cand["seller_rating_pct"],
                            "mode": cmode,
                            "canonical_elo": elo_num,
                            "title": cand["title"][:120],
                            "url": cand["url"],
                            "eldorado_game_id": "547",
                            "ask_usd": cand["price_usd"],
                            "bracket_p25_usd": round(eff_p25, 2),
                            "bracket_med_usd": round(eff_med, 2),
                            "target_sell_usd": round(eff_rec if eff_rec > 0 else eff_p25, 2),
                            "net_profit_usd": econ["net_profit_usd"],
                            "roi_pct": econ["roi_pct"],
                            "floor_price_usd": econ["floor_price_usd"],
                            "seo_title": f"Chess.com {elo_num}+ {cmode} Account | Full Email Access | Instant Delivery"[:140] if elo_num else cand["title"][:140],
                        })

        deals_out.sort(key=lambda d: (d.get("expected_profit_usd") or d["net_profit_usd"], d["score"]), reverse=True)
        leaderboard = []
        for srec in sellers_map.values():
            ps = srec["prices"]
            leaderboard.append({
                "seller": srec["seller"],
                "is_own": srec["is_own"],
                "offers": srec["offers"],
                "instant_pct": round(srec["instant_offers"] / srec["offers"] * 100.0) if srec["offers"] else 0,
                "reviews": srec["reviews"],
                "rating_pct": srec["rating_pct"],
                "min_usd": round(min(ps), 2) if ps else 0.0,
                "avg_usd": round(sum(ps) / len(ps), 2) if ps else 0.0,
                "brackets": sorted(srec["brackets"]),
            })
        leaderboard.sort(key=lambda s: (s["offers"], s["reviews"]), reverse=True)

        duration_ms = int((time.monotonic() - t0) * 1000)
        intel_payload = {
            "ok": True,
            "scanned_at": _now_iso(),
            "duration_ms": duration_ms,
            "fetched_offers": len(raw_offers),
            "total_market_offers": meta.get("total_records", len(raw_offers)),
            "services_skipped": services_skipped,
            "own_seller_name": str(cfg.get("own_seller_name") or "KeenHero-EuFk"),
            "brackets": brackets_out,
            "deals": deals_out[:25],
            "leaderboard": leaderboard[:15],
        }
        self.store.save_chess_intel(intel_payload)
        self._log(
            f"Marché Chess analysé en {duration_ms/1000:.1f}s : {len(raw_offers)} offres ({services_skipped} services exclus), {len(deals_out)} opportunité(s).",
            "ok",
        )
        return intel_payload

    def run_scan_cycle(self) -> dict[str, Any]:
        if not self._scan_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "error": "Un scan est déjà en cours."}
        self._scanning = True
        self._set_progress("Préparation des requêtes…", 5)
        t0 = time.monotonic()
        try:
            snap = self.store.snapshot()
            cfg = snap["config"]
            watchlist = [s for s in snap["watchlist"] if s.get("enabled")]
            src_enabled = cfg.get("sources_enabled") or {}
            eur_to_usd = float(cfg.get("eur_to_usd") or 1.08)
            pure_only = bool(cfg.get("benchmark_pure_only", True))

            el_queries: dict[str, list[str]] = {}
            fp_lots: set[str] = set()
            g2g_keys: dict[tuple[str, str], tuple[str, str]] = {}
            for sku in watchlist:
                gid = str(sku.get("eldorado_game_id") or "").strip()
                if gid:
                    bucket = el_queries.setdefault(gid, [])
                    for q in build_market_search_queries(sku):
                        if q not in bucket:
                            bucket.append(q)
                    if not bucket:
                        bucket.append("")
                lid = str(sku.get("funpay_lot_id") or "").strip()
                if lid and src_enabled.get("funpay", True):
                    fp_lots.add(lid)
                gt = str(sku.get("g2g_seo_term") or "").strip()
                if gt and src_enabled.get("g2g", True):
                    gq = str(sku.get("resource_min") or "")
                    g2g_keys[(gt, gq)] = (gt, gq)

            el_jobs = [(gid, q) for gid, qs in el_queries.items() for q in qs]
            total_jobs = max(1, len(el_jobs) + len(fp_lots) + len(g2g_keys))
            done_jobs = 0
            self._log(f"Scan démarré ({len(el_jobs)} Eldorado · {len(fp_lots)} FunPay · {len(g2g_keys)} G2G)…", "info")

            el_cache: dict[str, list[dict[str, Any]]] = {}
            fp_cache: dict[str, list[dict[str, Any]]] = {}
            g2g_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
            health: dict[str, Any] = {
                "eldorado": {"ok": True, "fetched": 0, "errors": 0, "last_error": ""},
                "funpay": {"ok": True, "fetched": 0, "errors": 0, "last_error": ""},
                "g2g": {"ok": True, "fetched": 0, "errors": 0, "last_error": ""},
                "z2u": {"ok": False, "mode": "manual", "note": "Vérification manuelle (catalogue JS)"},
            }

            def _fetch_funpay_sequential(lot_ids: list[str]) -> list[tuple[str, list[dict[str, Any]], dict[str, Any]]]:
                out_fp: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
                for idx_fp, lid_one in enumerate(sorted(lot_ids)):
                    if idx_fp > 0:
                        time.sleep(0.55)
                    try:
                        r_fp, m_fp = _fetch_funpay_lot(lid_one, eur_to_usd, 10.0)
                    except Exception as exc_fp:
                        r_fp, m_fp = [], {"ok": False, "error": str(exc_fp)[:100]}
                    out_fp.append((lid_one, r_fp, m_fp))
                return out_fp

            with ThreadPoolExecutor(max_workers=6) as ex:
                fut_map = {}
                for gid, sq in el_jobs:
                    fut_map[ex.submit(_fetch_eldorado_offers, gid, sq, 50, 10.0, 3)] = ("el", gid)
                for k, (gt, gq) in g2g_keys.items():
                    fut_map[ex.submit(_fetch_g2g_offers, gt, gq, 9.0)] = ("g2g", k)
                fp_future = ex.submit(_fetch_funpay_sequential, list(fp_lots)) if fp_lots else None
                for fut in as_completed(fut_map):
                    kind, key = fut_map[fut]
                    done_jobs += 1
                    lbl_map = {"el": "Eldorado", "fp": "FunPay", "g2g": "G2G"}
                    self._set_progress(
                        f"{lbl_map[kind]} ({done_jobs}/{total_jobs})…",
                        10 + int(done_jobs / total_jobs * 62),
                    )
                    try:
                        rows, meta = fut.result()
                    except Exception as exc:
                        rows, meta = [], {"ok": False, "error": str(exc)[:100]}
                    if kind == "el":
                        el_cache[key] = merge_offer_rows([el_cache.get(key) or [], rows])
                        health["eldorado"]["fetched"] += len(rows)
                        if not meta.get("ok"):
                            health["eldorado"]["errors"] += 1
                            health["eldorado"]["last_error"] = str(meta.get("error") or "")
                    else:
                        g2g_cache[key] = rows
                        health["g2g"]["fetched"] += len(rows)
                        if not meta.get("ok"):
                            health["g2g"]["errors"] += 1
                            health["g2g"]["last_error"] = str(meta.get("error") or "")
                if fp_future is not None:
                    for lid_one, rows_fp, meta_fp in fp_future.result():
                        done_jobs += 1
                        self._set_progress(
                            f"FunPay ({done_jobs}/{total_jobs})…",
                            10 + int(done_jobs / total_jobs * 62),
                        )
                        fp_cache[lid_one] = rows_fp
                        health["funpay"]["fetched"] += len(rows_fp)
                        if not meta_fp.get("ok"):
                            health["funpay"]["errors"] += 1
                            health["funpay"]["last_error"] = str(meta_fp.get("error") or "")

            for hkey in ("eldorado", "funpay", "g2g"):
                if health[hkey]["fetched"] == 0 and health[hkey]["errors"] > 0:
                    health[hkey]["ok"] = False

            self._set_progress("Matching strict & calcul des marges…", 78)
            undercut = max(0.01, float(cfg.get("undercut_usd") or 0.05))
            bench_mode = str(cfg.get("benchmark_mode") or "p25_safe")
            include_el_snipes = bool(cfg.get("include_eldorado_self_snipes", True))
            snapshots: dict[str, Any] = {}
            new_alerts: list[dict[str, Any]] = []

            own_name = str(cfg.get("own_seller_name") or "").strip().lower()
            for sku in watchlist:
                sid = sku["id"]
                el_rows = el_cache.get(str(sku.get("eldorado_game_id") or ""), [])
                el_matched: list[dict[str, Any]] = []
                for o in el_rows:
                    ok, _, specs = match_offer_to_sku(o, sku)
                    if ok and _is_safe_seller(o, cfg):
                        is_bundle = _is_combo_bundle_offer(o.get("title") or "")
                        el_matched.append({**o, "specs": specs, "is_bundle": is_bundle})
                el_matched.sort(key=lambda x: x["price_usd"])
                el_pure = [x for x in el_matched if not x.get("is_bundle")]
                base_pool = el_pure if (pure_only and len(el_pure) >= 2) else el_matched
                # Tight resource-tier cap: prevent 90k-120k whale listings from inflating 50k+ SKU benchmarks
                res_min_val = int(sku.get("resource_min") or 0)
                tight_pool = (
                    [x for x in base_pool if int((x.get("specs") or {}).get("resource_val") or 0) <= int(res_min_val * 1.55)]
                    if res_min_val > 0 else base_pool
                )
                bench_pool = tight_pool if len(tight_pool) >= 2 else base_pool
                el_prices = [x["price_usd"] for x in bench_pool]
                bench_price = _pick_benchmark_price(el_prices, bench_mode)
                target_sell = round(max(0.05, bench_price - undercut), 2) if bench_price > 0 else 0.0
                used_pure_bench = bool(pure_only and len(el_pure) >= 2)

                src_matches: list[dict[str, Any]] = []
                lid = str(sku.get("funpay_lot_id") or "").strip()
                if lid and src_enabled.get("funpay", True):
                    for o in fp_cache.get(lid, []):
                        ok, _, specs = match_offer_to_sku(o, sku)
                        if ok and _is_safe_seller(o, cfg):
                            src_matches.append({**o, "specs": specs, "is_bundle": _is_combo_bundle_offer(o.get("title") or "")})
                gt = str(sku.get("g2g_seo_term") or "").strip()
                if gt and src_enabled.get("g2g", True):
                    for o in g2g_cache.get((gt, str(sku.get("resource_min") or "")), []):
                        ok, _, specs = match_offer_to_sku(o, sku)
                        if ok and _is_safe_seller(o, cfg):
                            src_matches.append({**o, "specs": specs, "is_bundle": _is_combo_bundle_offer(o.get("title") or "")})
                if include_el_snipes and len(bench_pool) >= 3:
                    for o in bench_pool:
                        seller_low = str(o.get("seller") or "").strip().lower()
                        if own_name and seller_low == own_name:
                            continue
                        src_matches.append(o)

                best_deal: Optional[dict[str, Any]] = None
                deals_eval: list[dict[str, Any]] = []
                seen_cands: set[str] = set()
                for cand in src_matches:
                    cand_key = f"{cand.get('source')}:{cand.get('offer_id')}"
                    if cand_key in seen_cands:
                        continue
                    seen_cands.add(cand_key)
                    if target_sell <= 0:
                        continue
                    tier_bench, tier_pool = pick_tier_benchmark(bench_pool, cand, bench_price, bench_mode)
                    cand_target = round(max(0.05, (tier_bench or bench_price) - undercut), 2)
                    if cand_target <= 0:
                        continue
                    econ = compute_economics(
                        cand["price_usd"],
                        cand_target,
                        cand["source"],
                        cfg,
                        min_profit_usd=sku.get("min_profit_usd"),
                        min_roi_pct=sku.get("min_roi_pct"),
                    )
                    ranked = score_deal_opportunity(cand, econ, tier_pool or bench_pool, src_matches)
                    deal = {
                        **cand,
                        "economics": econ,
                        "benchmark_sell_usd": round(tier_bench or bench_price, 2),
                        "suggested_sell_usd": cand_target,
                        "opportunity_score": ranked["opportunity_score"],
                        "expected_profit_usd": ranked["expected_profit_usd"],
                        "meets_threshold": bool(
                            econ["net_profit_usd"] >= float(sku.get("min_profit_usd") or 0.0)
                            and econ["roi_pct"] >= float(sku.get("min_roi_pct") or 0.0)
                            and ranked["expected_profit_usd"] > 0
                        ),
                    }
                    deals_eval.append(deal)
                    bench_ref = next(
                        (x for x in (tier_pool or bench_pool) if x["price_usd"] >= (tier_bench or bench_price) * 0.95 and x.get("offer_id") != cand.get("offer_id")),
                        (tier_pool or bench_pool)[0] if (tier_pool or bench_pool) else None,
                    )
                    if deal["meets_threshold"]:
                        purity = "bundle" if (cand.get("is_bundle") or (bench_ref and bench_ref.get("is_bundle"))) else "pure"
                        confidence = "Haute" if (purity == "pure" and len(bench_pool) >= 4) else ("Moyenne" if purity == "pure" else "À vérifier")
                        new_alerts.append({
                            "id": f"al_{uuid.uuid4().hex[:8]}",
                            "dedup_key": f"{sid}:{cand['source']}:{cand['offer_id']}:{cand['price_usd']:.2f}",
                            "ts": _now_iso(),
                            "sku_id": sid,
                            "sku_label": sku["label"],
                            "game_name": sku["game_name"],
                            "eldorado_game_id": sku["eldorado_game_id"],
                            "region": sku["region"],
                            "platform": sku["platform"],
                            "resource_name": sku["resource_name"],
                            "resource_val": (cand.get("specs") or {}).get("resource_val") or sku["resource_min"],
                            "secondary_name": sku.get("secondary_name") or "",
                            "secondary_val": (cand.get("specs") or {}).get("secondary_val") or sku.get("secondary_min") or 0,
                            "source": cand["source"],
                            "source_title": cand["title"][:160],
                            "source_seller": cand["seller"],
                            "source_reviews": cand["seller_reviews"],
                            "source_rating_pct": cand["seller_rating_pct"],
                            "source_instant": bool(cand.get("instant")),
                            "source_price_native": cand.get("price_native") or f"${cand['price_usd']:.2f}",
                            "source_url": cand["url"],
                            "ref_eldorado_title": bench_ref["title"][:140] if bench_ref else "",
                            "ref_eldorado_url": bench_ref["url"] if bench_ref else sku.get("eldorado_url", ""),
                            "ref_eldorado_price_usd": bench_ref["price_usd"] if bench_ref else round(bench_price, 2),
                            "purity": purity,
                            "match_confidence": confidence,
                            "bench_sample_count": len(tier_pool or bench_pool),
                            "opportunity_score": ranked["opportunity_score"],
                            "expected_profit_usd": ranked["expected_profit_usd"],
                            "liquidity": ranked["liquidity"],
                            "source_discount_pct": ranked["source_discount_pct"],
                            "score_reasons": ranked["score_reasons"],
                            "economics": econ,
                            "seo_title": build_seo_title(
                                sku,
                                extracted_val=(cand.get("specs") or {}).get("resource_val") or sku["resource_min"],
                                secondary_val=(cand.get("specs") or {}).get("secondary_val") or sku.get("secondary_min") or 0,
                            ),
                            "seo_description": build_seo_description(
                                sku,
                                extracted_val=(cand.get("specs") or {}).get("resource_val") or sku["resource_min"],
                                secondary_val=(cand.get("specs") or {}).get("secondary_val") or sku.get("secondary_min") or 0,
                            ),
                        })

                deals_eval.sort(key=lambda d: (d.get("expected_profit_usd") or 0.0, d["economics"]["net_profit_usd"]), reverse=True)
                best_deal = deals_eval[0] if deals_eval else None
                snapshots[sid] = {
                    "sku_id": sid,
                    "el_count": len(bench_pool),
                    "el_total_count": len(el_matched),
                    "used_pure_bench": used_pure_bench,
                    "el_min_usd": el_prices[0] if el_prices else 0.0,
                    "el_p25_usd": round(_pick_benchmark_price(el_prices, "p25_safe"), 2) if el_prices else 0.0,
                    "el_median_usd": round(float(statistics.median(el_prices)), 2) if el_prices else 0.0,
                    "el_max_usd": el_prices[-1] if el_prices else 0.0,
                    "target_sell_usd": target_sell,
                    "el_top3": bench_pool[:3],
                    "src_count": len(deals_eval),
                    "best_deal": best_deal,
                    "deals": deals_eval[:6],
                }

            self._set_progress("Analyse marché Chess.com…", 88)
            try:
                self.run_chess_intel_scan()
            except Exception as exc:
                self._log(f"Analyse Chess ignorée : {exc}", "warn")

            duration_ms = int((time.monotonic() - t0) * 1000)
            added = self.store.save_scan_results(snapshots, new_alerts, health, duration_ms)
            live_cnt = len(new_alerts)
            self._log(
                f"Scan terminé en {duration_ms/1000:.1f}s · {len(watchlist)} produits · {live_cnt} alerte(s) en ligne ({added} nouvelle(s)).",
                "ok" if live_cnt else "info",
            )
            return {
                "ok": True,
                "duration_ms": duration_ms,
                "new_alerts": added,
                "live_alerts": live_cnt,
                "sku_count": len(watchlist),
                "source_health": health,
            }
        finally:
            self._scanning = False
            self._set_progress("", 0)
            self._scan_lock.release()

    def run_reprice_cycle(self, dry_run: Optional[bool] = None) -> dict[str, Any]:
        """Reprice active Eldorado arbitrage offers against matching safe competitors, strictly >= floor_price."""
        snap = self.store.snapshot()
        cfg = snap["config"]
        is_dry = bool(cfg.get("reprice_dry_run", True) if dry_run is None else dry_run)
        undercut = max(0.01, float(cfg.get("undercut_usd") or 0.05))
        wl_map = {s["id"]: s for s in snap["watchlist"]}
        results: list[dict[str, Any]] = []

        for item in snap["inventory"]:
            if str(item.get("status") or "").lower() != "listed":
                continue
            if not item.get("auto_reprice", True):
                continue
            oid = str(item.get("offer_id") or "").strip()
            if not oid:
                continue
            sku = wl_map.get(item.get("sku_id"))
            gid = str(item.get("eldorado_game_id") or (sku or {}).get("eldorado_game_id") or "").strip()
            if not gid:
                continue
            el_rows, meta = _fetch_eldorado_offers(gid, str((sku or {}).get("eldorado_search") or ""), page_size=50, timeout=10.0, max_pages=3)
            if not meta.get("ok"):
                results.append({"id": item["id"], "offer_id": oid, "ok": False, "error": meta.get("error")})
                continue
            pure_only = bool(cfg.get("benchmark_pure_only", True))
            item_is_bundle = _is_combo_bundle_offer(str(item.get("title") or ""))
            competitors = []
            for o in el_rows:
                if o.get("offer_id") == oid:
                    continue
                if sku:
                    ok, _, _ = match_offer_to_sku(o, sku)
                    if not ok:
                        continue
                if pure_only and not item_is_bundle and _is_combo_bundle_offer(o.get("title") or ""):
                    continue
                if _is_safe_seller(o, cfg):
                    competitors.append(o["price_usd"])
            if not competitors:
                results.append({"id": item["id"], "offer_id": oid, "ok": True, "action": "hold_no_competitor"})
                continue
            lowest_comp = min(competitors)
            floor_p = float(item.get("floor_price_usd") or 0.0)
            cur_p = float(item.get("sell_price_usd") or 0.0)
            proposed = round(max(floor_p, lowest_comp - undercut), 2)
            clamped = (lowest_comp - undercut) < floor_p
            direction = "floor" if clamped else ("up" if proposed > cur_p else "down")
            if abs(proposed - cur_p) < 0.01:
                results.append({
                    "id": item["id"], "offer_id": oid, "ok": True, "action": "unchanged",
                    "current": cur_p, "proposed": proposed, "lowest_competitor": lowest_comp,
                    "floor_price": floor_p, "clamped_at_floor": clamped, "direction": direction,
                })
                continue
            entry: dict[str, Any] = {
                "ts": _now_iso(),
                "item_id": item["id"],
                "title": item.get("title") or item.get("game_name"),
                "offer_id": oid,
                "old_price": cur_p,
                "new_price": proposed,
                "lowest_competitor": lowest_comp,
                "floor_price": floor_p,
                "clamped_at_floor": clamped,
                "direction": direction,
                "dry_run": is_dry,
                "ok": True,
            }
            if not is_dry:
                api_res = self.api.update_account_offer_price(oid, proposed)
                entry["ok"] = bool(api_res.get("ok"))
                if api_res.get("ok"):
                    self.store.upsert_inventory_item({**item, "sell_price_usd": proposed})
                else:
                    entry["error"] = str(api_res.get("error") or "Échec API prix")
            self.store.record_reprice_log(entry)
            results.append(entry)

        mode_lbl = "simulation" if is_dry else "en direct"
        self._log(f"Repricer ({mode_lbl}) : {len(results)} annonce(s) évaluée(s).", "info")
        return {"ok": True, "dry_run": is_dry, "results": results}

    def publish_inventory_item(self, item_id: str) -> dict[str, Any]:
        snap = self.store.snapshot()
        item = next((x for x in snap["inventory"] if x.get("id") == item_id), None)
        if not item:
            return {"ok": False, "error": "Article introuvable."}
        if str(item.get("status") or "").lower() == "listed" and item.get("offer_id"):
            return {"ok": False, "error": f"Déjà en vente sur Eldorado ({item['offer_id']})."}
        sell_p = float(item.get("sell_price_usd") or 0.0)
        floor_p = float(item.get("floor_price_usd") or 0.0)
        if sell_p < floor_p:
            return {
                "ok": False,
                "blocked_floor": True,
                "error": f"Bloqué par le prix plancher : ${sell_p:.2f} < ${floor_p:.2f}.",
            }
        res = self.api.create_arbitrage_account_offer(
            game_id=str(item.get("eldorado_game_id") or ""),
            title=str(item.get("title") or ""),
            description=str(item.get("description") or ""),
            price_usd=sell_p,
            login=str(item.get("login") or ""),
            password=str(item.get("password") or ""),
            email=str(item.get("email") or ""),
            email_password=str(item.get("email_password") or ""),
            additional_note=str(item.get("additional_note") or ""),
            has_original_email=bool(item.get("email")),
            instant_delivery=True,
            floor_price_usd=floor_p,
        )
        if res.get("ok"):
            data = res.get("data") or {}
            oid = str(data.get("id") or data.get("offerId") or "")
            updated = self.store.upsert_inventory_item({
                **item,
                "status": "listed",
                "offer_id": oid,
            })
            self._log(f"Publié sur Eldorado (Instant Delivery) : {item['title'][:50]} (${sell_p:.2f})", "ok")
            return {"ok": True, "offer_id": oid, "item": updated}
        self._log(f"Échec publication Eldorado : {res.get('error')}", "error")
        return res

    def build_state_payload(self) -> dict[str, Any]:
        snap = self.store.snapshot()
        return {
            "ok": True,
            "running": self.is_running(),
            "scanning": self._scanning,
            "scan_phase": self._scan_phase,
            "scan_progress_pct": self._scan_progress_pct,
            "next_scan_at": self._next_scan_at,
            "server_now": time.time(),
            "eldorado_token_status": self.api.token_status(),
            "config": snap["config"],
            "watchlist": snap["watchlist"],
            "snapshots": snap["snapshots"],
            "alerts": snap["alerts"],
            "inventory": snap["inventory"],
            "chess_intel": snap.get("chess_intel") or {},
            "last_scan_at": snap["last_scan_at"],
            "last_scan_duration_ms": snap["last_scan_duration_ms"],
            "source_health": snap["source_health"],
            "reprice_history": snap["reprice_history"],
            "logs": list(self._logs),
        }
