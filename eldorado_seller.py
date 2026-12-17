# Chess Assistant Pro - eldorado_seller.py
"""Compatibility facade re-exporting modular Eldorado API, browser automation, and sale server components."""
from __future__ import annotations

import requests

from eldorado_api import (
    DEFAULT_OFFER_LOGO,
    ELDORADO_BASE_URL,
    ELDORADO_SELLER_API_URL,
    ELDORADO_SELL_URL,
    ELDORADO_SWAGGER_URL,
    ELDORADO_TOKEN_URL,
    EldoradoApiClient,
    SellerVault,
    _default_vault,
    _infer_mail_provider_url,
    generate_offer_draft,
)
from eldorado_browser import (
    ELDORADO_CDP_PORT,
    EldoradoBrowserAutomator,
    _extract_verification_code,
    fetch_imap_verification_code,
)
from sale_server import LocalSaleServer

__all__ = [
    "DEFAULT_OFFER_LOGO",
    "ELDORADO_BASE_URL",
    "ELDORADO_CDP_PORT",
    "ELDORADO_SELLER_API_URL",
    "ELDORADO_SELL_URL",
    "ELDORADO_SWAGGER_URL",
    "ELDORADO_TOKEN_URL",
    "EldoradoApiClient",
    "EldoradoBrowserAutomator",
    "LocalSaleServer",
    "SellerVault",
    "_default_vault",
    "_extract_verification_code",
    "_infer_mail_provider_url",
    "fetch_imap_verification_code",
    "generate_offer_draft",
    "requests",
]
