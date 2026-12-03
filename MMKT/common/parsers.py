"""Parsers for MediaMarkt captured pages.

The listing page embeds a Redux/Apollo snapshot in `window.__PRELOADED_STATE__`
(NOT pure JSON — it contains JS `undefined`, sanitized here) plus a JSON-LD
`ItemList`. All per-product feature entities in `apolloState` are keyed by the
product id (`Media:de:<id>`), so we index them once and join by id.

Listing → Main Page fields (SEG 데이터셋 No.31-36):
  retailer_sku_name, savings, original_sku_price, final_sku_price,
  sku_status, discount_type
Plus position (display rank) and sku_id for joining to PDP.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Any

from common.discount_types import TEXT_TRANSLATIONS, translate_discount_type

MMKT_BASE = "https://www.mediamarkt.de"
MULTI_VALUE_DELIMITER = " ||| "

# Product configs may set this internal marker when the primary spec is
# intentionally NULL by policy. It is persisted only in the step02 detail CSV
# so resume/retry logic can distinguish a valid NULL from a parsing failure.
PRIMARY_SPEC_EXPECTED_NULL = "_primary_spec_expected_null"
IS_BUNDLE = "_is_bundle"


def is_bundle_product(name: Any) -> bool:
    """Use the target product title, never another product on the same page."""
    return bool(re.search(r"\bbundle\b", str(name or ""), re.I))


def text_clean(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = re.sub(r"\s+", " ", str(value)).strip()
    return cleaned or None


def translate_text(value: str | None) -> str | None:
    if not value:
        return None
    return TEXT_TRANSLATIONS.get(value, value)


def format_euro(amount: float | int | None) -> str | None:
    """Render a euro amount in MediaMarkt's native display style (kept as-is per
    user): whole -> '399,– €', with cents -> '116,90 €'."""
    if amount is None:
        return None
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return None
    whole = int(value)
    if abs(value - whole) < 0.005:
        return f"{whole:,}".replace(",", ".") + ",– €"
    text = f"{value:,.2f}".replace(",", "\0").replace(".", ",").replace("\0", ".")
    return text + " €"


def _norm_id(raw: str | None) -> str | None:
    """'Media:de:2988691' or 'Media:de-DE:2988691' -> '2988691'."""
    if not raw:
        return None
    m = re.search(r"(\d+)\s*$", str(raw))
    return m.group(1) if m else None


def extract_preloaded_state(html: str) -> dict[str, Any] | None:
    marker = "window.__PRELOADED_STATE__ = "
    start = html.find(marker)
    if start == -1:
        return None
    start += len(marker)
    end = html.find("</script>", start)
    blob = html[start:end].strip().rstrip(";").strip()
    blob = re.sub(r"\bundefined\b", "null", blob)
    try:
        return json.loads(blob)
    except Exception:
        return None


def extract_jsonld_itemlist(html: str) -> dict[str, dict[str, Any]]:
    """Return {sku_id: {name, price, rating_value, review_count, url}} from JSON-LD."""
    out: dict[str, dict[str, Any]] = {}
    for m in re.finditer(
        r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html, re.S
    ):
        blob = m.group(1).strip()
        if '"ItemList"' not in blob:
            continue
        try:
            data = json.loads(blob)
        except Exception:
            continue
        for el in data.get("itemListElement", []):
            item = el.get("item") or {}
            url = item.get("url") or ""
            sku_id = _norm_id(re.search(r"-(\d+)\.html", url).group(1)) if re.search(r"-(\d+)\.html", url) else None
            if not sku_id:
                continue
            offers = item.get("offers") or {}
            rating = item.get("aggregateRating") or {}
            out[sku_id] = {
                "position": el.get("position"),
                "name": item.get("name"),
                "price": offers.get("price"),
                "rating_value": rating.get("ratingValue"),
                "review_count": rating.get("reviewCount") or rating.get("ratingCount"),
                "url": url,
            }
    return out


def _index_apollo(apollo: dict[str, Any]) -> dict[str, dict[str, dict]]:
    """Group apollo entities by __typename, then by normalized product id."""
    by_type: dict[str, dict[str, dict]] = {}
    order: list[dict] = []
    for key, val in apollo.items():
        if not isinstance(val, dict):
            continue
        tn = val.get("__typename")
        if tn == "ProductListPage":
            order.append(val)
            continue
        pid = _norm_id(val.get("id")) or _norm_id(val.get("productId")) or _norm_id(key)
        if not pid:
            continue
        by_type.setdefault(tn, {})[pid] = val
    by_type["__ORDER__"] = {"pages": order}  # type: ignore[assignment]
    return by_type


def _price_fields(price_feat: dict | None) -> dict[str, Any]:
    if not price_feat:
        return {"final": None, "original": None, "savings": None}
    price = price_feat.get("price") or {}
    amount = price.get("amount")
    discount = price.get("discount") or 0
    pct = price.get("discountPercentage")
    original = (amount + discount) if (amount is not None and discount) else amount
    savings = f"-{int(pct)}%" if pct else None
    return {
        "final": amount,
        "original": original if discount else None,
        "savings": savings,
    }


def _discount_type(badges_feat: dict | None) -> tuple[str | None, str | None]:
    """Return (raw German labels, English translation) joined by delimiter."""
    if not badges_feat:
        return None, None
    names: list[str] = []
    for badge in badges_feat.get("computedBadges") or []:
        name = text_clean(badge.get("name"))
        if name and name not in names:
            names.append(name)
    if not names:
        return None, None
    raw = MULTI_VALUE_DELIMITER.join(names)
    eng, _ = translate_discount_type(raw)
    return raw, eng


def _product_id_from_href(href: str | None) -> str | None:
    match = re.search(r"-(\d+)\.html(?:[?#]|$)", href or "")
    return match.group(1) if match else None


def _parse_dom_euro(text: str | None) -> float | None:
    if not text:
        return None
    match = re.search(r"(\d[\d.]*(?:,\d{2}|,–)?)\s*€", text)
    if not match:
        return None
    raw = match.group(1).replace(".", "").replace(",–", ",00").replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def _data_test_contains(tag, token: str) -> bool:
    value = tag.get("data-test") if getattr(tag, "get", None) else None
    return token in str(value or "").split()


def _has_sponsored_label(tag) -> bool:
    pattern = re.compile(r"^\s*Gesponsert\s*$", re.I)
    return any(
        getattr(node, "parent", None) is not None
        and getattr(node.parent, "name", None) not in {"script", "style", "noscript"}
        for node in tag.find_all(string=pattern)
    )


def _dom_price_fields(card) -> dict[str, Any]:
    price_root = card.find(
        lambda tag: getattr(tag, "name", None)
        and _data_test_contains(tag, "mms-price")
    )
    if price_root is None:
        return {"final": None, "original": None, "savings": None}

    strike = price_root.find(
        lambda tag: getattr(tag, "name", None)
        and "mms-strike-price-type" in str(tag.get("data-test") or "")
    )
    original_quote = strike.get_text(" ", strip=True) if strike else None
    original = _parse_dom_euro(original_quote)

    final = None
    final_quote = None
    for node in price_root.find_all(string=re.compile(r"€")):
        parent = getattr(node, "parent", None)
        if parent is None:
            continue
        def excluded_price_region(tag) -> bool:
            return bool(
                getattr(tag, "name", None)
                and (
                    "mms-strike-price-type" in str(tag.get("data-test") or "")
                    or "additional-info" in str(tag.get("data-test") or "")
                )
            )

        if excluded_price_region(parent) or parent.find_parent(excluded_price_region):
            continue
        value = _parse_dom_euro(str(node))
        if value is not None:
            final = value
            final_quote = str(node).strip()
            break

    price_text = price_root.get_text(" ", strip=True)
    pct = re.search(r"-\s*(\d+)\s*%", price_text)
    return {
        "final": final,
        "original": original,
        "savings": f"-{pct.group(1)}%" if pct else None,
        "final_quote": final_quote,
        "original_quote": original_quote,
    }


def extract_rendered_listing_rows(html: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse the rendered product-list DOM, including lazy sponsored cards.

    Sponsored cards are injected after the SSR ``ProductListPage.products``
    payload.  Only cards inside ``#mms-search-productlist`` are eligible; the
    separate sponsored carousel outside that list is deliberately excluded.
    """
    diagnostics: dict[str, Any] = {
        "raw_gesponsert_occurrences": len(re.findall(r"\bGesponsert\b", html, re.I)),
        "dom_label_occurrences": 0,
        "outside_product_list_label_occurrences": 0,
        "visible_label_occurrences": 0,
        "mapped_label_occurrences": 0,
        "unmapped_label_occurrences": 0,
        "sponsored_product_ids": [],
        "banner_product_ids": [],
        "rendered_listing_rows": 0,
    }
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return [], diagnostics

    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")
    sponsored_pattern = re.compile(r"^\s*Gesponsert\s*$", re.I)
    dom_sponsored_nodes = [
        node for node in soup.find_all(string=sponsored_pattern)
        if getattr(node, "parent", None) is not None
        and getattr(node.parent, "name", None) not in {"script", "style", "noscript"}
    ]
    diagnostics["dom_label_occurrences"] = len(dom_sponsored_nodes)
    root = soup.find(id="mms-search-productlist") or soup.find(
        attrs={"data-test": "mms-search-srp-productlist"}
    )
    product_list = root.find("ul", attrs={"role": "list"}) if root else None
    if product_list is None and root is not None:
        product_list = root.find("ul")
    if product_list is None:
        diagnostics["outside_product_list_label_occurrences"] = len(dom_sponsored_nodes)
        return [], diagnostics

    product_list_label_count = sum(
        1 for node in dom_sponsored_nodes
        if node.parent is product_list
        or node.parent.find_parent("ul", attrs={"role": "list"}) is product_list
    )
    diagnostics["outside_product_list_label_occurrences"] = max(
        0, len(dom_sponsored_nodes) - product_list_label_count
    )

    rows: list[dict[str, Any]] = []
    sponsored_ids: set[str] = set()
    banner_ids: set[str] = set()
    for item in product_list.find_all("li", recursive=False):
        banner = "mms-sba-product-tile" in str(item.get("data-test") or "") or item.find(
            attrs={"data-test": lambda value: "mms-sba-product-tile" in str(value or "")}
        ) is not None
        sponsored = _has_sponsored_label(item) or banner
        if sponsored:
            diagnostics["visible_label_occurrences"] += 1
        product_ids = {
            pid
            for link in item.find_all("a", href=True)
            if (pid := _product_id_from_href(link.get("href")))
        }
        if sponsored:
            sponsored_ids.update(product_ids)
        if banner:
            banner_ids.update(product_ids)
        if len(product_ids) != 1:
            if sponsored:
                diagnostics["unmapped_label_occurrences"] += 1
            continue
        pid = next(iter(product_ids))
        if sponsored:
            diagnostics["mapped_label_occurrences"] += 1
            sponsored_ids.add(pid)

        title_node = item.find(attrs={"data-test": "product-title"}) or item.find(
            attrs={"data-test": "mms-sba-product-title"}
        )
        matching_links = [
            link for link in item.find_all("a", href=True)
            if _product_id_from_href(link.get("href")) == pid
        ]
        title = text_clean(title_node.get_text(" ", strip=True)) if title_node else None
        if not title:
            link_texts = [
                text_clean(link.get_text(" ", strip=True))
                for link in matching_links
            ]
            title = max((value for value in link_texts if value), key=len, default=None)
        href = next((link.get("href") for link in matching_links if link.get("href")), "")
        url = href if str(href).startswith("http") else MMKT_BASE + str(href)

        price = _dom_price_fields(item)
        badge_names: list[str] = []
        for badge in item.find_all(attrs={"data-test": "mms-badge"}):
            name = text_clean(badge.get_text(" ", strip=True))
            if name and name not in badge_names:
                badge_names.append(name)
        raw_dt = MULTI_VALUE_DELIMITER.join(badge_names) or None
        eng_dt, _ = translate_discount_type(raw_dt)

        rating_node = item.find(attrs={"data-test": "mms-customer-rating"})
        rating_match = re.search(
            r"([0-9]+(?:[.,][0-9]+)?)\s+von\s+5",
            str(rating_node.get("aria-label") or "") if rating_node else "",
            re.I,
        )
        count_node = item.find(attrs={"data-test": "mms-customer-rating-count"})
        count_text = count_node.get_text(" ", strip=True) if count_node else ""
        count_match = re.search(r"[\d.]+", count_text)
        card_type = "sponsored-ad" if banner else "standard"

        rows.append({
            "sku_id": pid,
            "retailer_sku_name": title,
            "manufacturer": None,
            "final_sku_price": format_euro(price["final"]),
            "original_sku_price": format_euro(price["original"]),
            "savings": price["savings"],
            "sku_status": "Sponsored" if sponsored else None,
            "discount_type": raw_dt,
            "discount_type_en": eng_dt,
            "star_rating": (
                float(rating_match.group(1).replace(",", "."))
                if rating_match else None
            ),
            "count_of_reviews": (
                int(count_match.group(0).replace(".", ""))
                if count_match else None
            ),
            "product_url": url,
            "is_available": None,
            "listing_card_type": card_type,
        })
        if os.getenv("DX_COLUMN_EVIDENCE_DIR") and not banner:
            observed_at = datetime.now().astimezone().isoformat(timespec="seconds")
            prices = [dict(field=f"{kind}_sku_price", quote=price[f"{kind}_quote"],
                           value=format_euro(price[kind]), observed_at=observed_at)
                      for kind in ("final", "original") if price[kind] is not None]
            if prices:
                rows[-1]["_column_price_source"] = {"url": url, "prices": prices}

    diagnostics["sponsored_product_ids"] = sorted(sponsored_ids)
    diagnostics["banner_product_ids"] = sorted(banner_ids)
    diagnostics["rendered_listing_rows"] = len(rows)
    return rows, diagnostics


def extract_sponsored_diagnostics(html: str) -> dict[str, Any]:
    """Return sponsored signals limited to the rendered listing itself."""
    return extract_rendered_listing_rows(html)[1]


def extract_sponsored_product_ids(html: str) -> set[str]:
    """Return product ids whose rendered listing card shows ``Gesponsert``."""
    return set(extract_sponsored_diagnostics(html)["sponsored_product_ids"])


def parse_listing_html(
    html: str,
    *,
    page: int = 1,
    diagnostics: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Parse one MediaMarkt listing page into ordered per-SKU Main-field rows."""
    rendered_rows, sponsored_diagnostics = extract_rendered_listing_rows(html)
    sponsored_ids = set(sponsored_diagnostics["sponsored_product_ids"])
    banner_ids = set(sponsored_diagnostics["banner_product_ids"])
    if diagnostics is not None:
        diagnostics.update(sponsored_diagnostics)

    state = extract_preloaded_state(html)
    if not state:
        if diagnostics is not None:
            diagnostics.update({
                "state_listing_rows": 0,
                "legacy_ad_data_rows": 0,
                "parsed_sponsored_rows": 0,
                "unmatched_sponsored_ids": sorted(sponsored_ids),
            })
        return []
    apollo = state.get("apolloState") or {}
    by_type = _index_apollo(apollo)
    jsonld = extract_jsonld_itemlist(html)

    products = by_type.get("GraphqlProduct", {})
    prices = by_type.get("CofrPriceFeature", {})
    badges = by_type.get("CofrBadgesFeature", {})
    online = by_type.get("CofrOnlineStatusFeature", {})
    # Display order + sponsored flag from ProductListPage.products[].
    ordered: list[tuple[str, dict]] = []
    for pagestate in by_type.get("__ORDER__", {}).get("pages", []):  # type: ignore[union-attr]
        for entry in pagestate.get("products") or []:
            pid = _norm_id(entry.get("productId"))
            if pid:
                ordered.append((pid, entry))
    if not ordered:  # fallback: JSON-LD order
        ordered = [(pid, {}) for pid in sorted(jsonld, key=lambda k: jsonld[k].get("position") or 0)]

    legacy_sponsored_ids = {pid for pid, entry in ordered if entry.get("adData")}

    if diagnostics is not None:
        diagnostics["state_listing_rows"] = len(ordered)
        diagnostics["legacy_ad_data_rows"] = sum(
            1 for _, entry in ordered if bool(entry.get("adData"))
        )

    base_rank = (page - 1) * 1000
    state_rows: list[dict[str, Any]] = []
    for idx, (pid, entry) in enumerate(ordered, start=1):
        prod = products.get(pid) or {}
        ld = jsonld.get(pid) or {}
        pf = _price_fields(prices.get(pid))
        raw_dt, eng_dt = _discount_type(badges.get(pid))
        # Keep the legacy payload signal, but prefer the rendered label when
        # MediaMarkt leaves adData null for a visibly sponsored product card.
        is_sponsored = bool(entry.get("adData")) or pid in sponsored_ids
        url = prod.get("url") or ld.get("url") or ""
        if url and not url.startswith("http"):
            url = MMKT_BASE + url
        state_rows.append(
            {
                "position": base_rank + idx,
                "sku_id": pid,
                "retailer_sku_name": text_clean(prod.get("title")) or text_clean(ld.get("name")),
                "product_type": _resolve_features(apollo, prod).get("Produkttyp"),
                "manufacturer": text_clean(prod.get("manufacturer")),
                "final_sku_price": format_euro(pf["final"] if pf["final"] is not None else ld.get("price")),
                "original_sku_price": format_euro(pf["original"]),
                "savings": pf["savings"],
                "sku_status": "Sponsored" if is_sponsored else None,
                "listing_card_type": "sponsored-ad" if pid in banner_ids else "standard",
                "discount_type": raw_dt,
                "discount_type_en": eng_dt,
                "star_rating": round(ld["rating_value"], 1) if ld.get("rating_value") is not None else None,
                "count_of_reviews": ld.get("review_count"),
                "product_url": url,
                "is_available": (online.get(pid) or {}).get("isAvailableAndBuyable"),
            }
        )

    state_by_id = {row["sku_id"]: row for row in state_rows}
    rows: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for rendered in rendered_rows:
        pid = rendered["sku_id"]
        state_row = state_by_id.get(pid)
        row = dict(state_row or rendered)
        # Retain the rendered badge when the structured listing omits it.
        if rendered.get("discount_type") and not row.get("discount_type"):
            row["discount_type"] = rendered["discount_type"]
            row["discount_type_en"] = rendered["discount_type_en"]
        # DOM labels belong to this occurrence, not every appearance of its SKU.
        row["sku_status"] = rendered.get("sku_status") or (
            "Sponsored" if pid in legacy_sponsored_ids else None
        )
        row["listing_card_type"] = rendered.get("listing_card_type")
        if captured := rendered.get("_column_price_source"):
            # A preloaded offer can differ from the on-screen offer. Only bind
            # price roles supported by both representations when both exist.
            prices = [obs for obs in captured["prices"]
                      if state_row is None or state_row.get(obs["field"]) == obs["value"]]
            if prices:
                row["_column_price_source"] = {**captured, "prices": prices}
        row["position"] = base_rank + len(rows) + 1
        rows.append(row)
        used_ids.add(pid)
    for state_row in state_rows:
        if state_row["sku_id"] in used_ids:
            continue
        state_row["position"] = base_rank + len(rows) + 1
        rows.append(state_row)

    if diagnostics is not None:
        parsed_ids = {row["sku_id"] for row in rows}
        diagnostics["unmatched_sponsored_ids"] = sorted(sponsored_ids - parsed_ids)
        diagnostics["parsed_sponsored_rows"] = sum(
            1 for row in rows if row.get("sku_status") == "Sponsored"
        )
    return rows


def extract_listing_pagination(html: str) -> dict[str, Any]:
    """Read MediaMarkt's listing counter (e.g. '12 von 590'), not review counts."""
    from bs4 import BeautifulSoup

    state = extract_preloaded_state(html)
    soup = BeautifulSoup(html, "html.parser")
    root = soup.find(id="mms-search-productlist") or soup.find(
        attrs={"data-test": "mms-search-srp-productlist"}
    )
    result = {"listing_valid": bool(state and root is not None),
              "has_next": None, "shown": None, "total": None, "last_page": False}
    if root is None or not state:
        return result
    for node in root.find_all(["div", "span", "p"]):
        if node.find_parent("li") or node.find_parent(["script", "style"]):
            continue
        match = re.fullmatch(r"\s*([\d.]+)\s+von\s+([\d.]+)\s*", node.get_text(" ", strip=True))
        if match:
            shown, total = (int(value.replace(".", "")) for value in match.groups())
            result.update(shown=shown, total=total, has_next=shown < total,
                          last_page=shown >= total)
            break
    for control in root.find_all(["button", "a"]):
        label = control.get_text(" ", strip=True)
        if re.search(r"weitere\s+Produkte\s+anzeigen", label, re.I):
            enabled = not control.has_attr("disabled") and control.get("aria-disabled") != "true"
            if enabled:
                result.update(has_next=True, last_page=False)
            break
    return result


# ---------------------------------------------------------------------------
# Product Page (PDP) — SEG 데이터셋 No.37-48
# ---------------------------------------------------------------------------

# CofrDeliveryFeature / CofrPickupFeature displayStatus enums → (DE, EN).
DELIVERY_STATUS_LABELS = {
    "AVAILABLE": ("Lieferbar", "Available for delivery"),
    "PARTIALLY_AVAILABLE": ("Eingeschränkt lieferbar", "Partially available for delivery"),
    "NOT_AVAILABLE": ("Nicht lieferbar", "Not available for delivery"),
    "UNAVAILABLE": ("Nicht lieferbar", "Not available for delivery"),
}
# pick_up_availability (Option B): pickup-ability status, no store-specific time.
PICKUP_AVAILABLE_EN = "Available for store pickup"
PICKUP_UNAVAILABLE_EN = "Not available for store pickup"

# Phrase-level DE->EN for the real delivery text scraped from the PDP. Longest
# phrases first; dates/prices pass through unchanged.
DELIVERY_PHRASE_TRANSLATIONS = [
    ("Leider keine Lieferung möglich", "Unfortunately no delivery possible"),
    ("Nur in einigen Regionen verfügbar", "Only available in some regions"),
    ("Bitte gib deine Postleitzahl ein", "Please enter your zip code"),
    ("PLZ eingeben", "Enter zip code"),
    ("Lieferung nach Hause", "Home delivery"),
    ("Kostenlose Standard-Lieferung", "Free standard delivery"),
    ("Standard-Lieferung", "Standard delivery"),
    ("Sofort-Lieferung", "Express delivery"),
    ("Sofort lieferbar", "Immediately available"),
    ("Lieferung ab", "Delivery from"),
    ("Lieferung", "Delivery"),
    ("Abholung im Markt", "Store pickup"),
    ("Marktabholung", "Store pickup"),
    ("Nicht lieferbar", "Not available for delivery"),
    ("lieferbar", "available"),
]


def translate_delivery(text: str | None) -> str | None:
    if not text:
        return None
    out = text
    for de, en in DELIVERY_PHRASE_TRANSLATIONS:
        out = out.replace(de, en)
    return text_clean(out)


def extract_delivery_text(html: str) -> tuple[str | None, str | None]:
    """Real displayed delivery text from the PDP DOM (German, English). The
    primary `[data-test^="mms-cofr-delivery"]` block, e.g.
    'Lieferung nach Hause Lieferung ab 01.07.2026 + 39,90 €'."""
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return None, None
    soup = BeautifulSoup(html, "lxml")
    blocks = soup.select('[data-test^="mms-cofr-delivery"]')
    if not blocks:
        return None, None
    de = text_clean(blocks[0].get_text(" ", strip=True))
    return de, translate_delivery(de)

# Technical-spec feature names (GraphqlProductFeature.name) we map to SEG fields.
SPEC_SCREEN_SIZE = "Bildschirmdiagonale (Zoll)"
SPEC_SCREEN_SIZE_ALT = "Bildschirmdiagonale (cm/Zoll)"
SPEC_MODEL_YEAR = "Modelljahr"
SPEC_POWER_HDR = "Leistungsaufnahme in Ein-Zustand (HDR)"
SPEC_POWER_SDR = "Leistungsaufnahme in Ein-Zustand (SDR)"
# SKU target per the dev spec = "Modelkennung" (model identifier, e.g. "32HV02V",
# "MF110W90B-14A10"). NOT "Hersteller Artikelnummer" (a manufacturer/internal id
# like 10002386) and NOT the EAN barcode. If Modelkennung is absent, fall back
# only to an explicit model-like token in the product title.
SPEC_SKU = "Modelkennung"

_MODEL_STOP_WORDS = {
    "tv", "qled", "oled", "led", "lcd", "uhd", "full", "hd", "ready",
    "smart", "fire", "fernseher", "zoll", "cm", "kuhl", "kuehl",
    "gefrierkombinationen", "gefrierkombination", "waschmaschine", "waschvollautomat",
    "waschtrockner", "kg", "mm", "hoch", "weiss", "schwarz", "edelstahl",
    "inox", "frontlader", "toplader",
}
_MODEL_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9/_.+\-]*")


def _model_token_from_name(name: str | None) -> str | None:
    """Fallback SKU from title when PDP has no Modelkennung.

    The dev-spec source remains Modelkennung. This only recovers titles where the
    model itself is explicit, e.g. CNCQ2T518EW, JTCSQ32H39330G, WA56110-021A, or
    a short spaced model such as WWG760 WPS TDOS 9KG.
    """
    tokens = _MODEL_TOKEN_RE.findall(text_clean(name) or "")
    for idx, token in enumerate(tokens):
        folded = token.casefold()
        if folded in _MODEL_STOP_WORDS:
            continue
        if len(token) < 5 or not (any(c.isdigit() for c in token) and any(c.isalpha() for c in token)):
            continue
        picked = [token]
        for tail in tokens[idx + 1:idx + 4]:
            tail_folded = tail.casefold()
            if tail_folded in _MODEL_STOP_WORDS:
                break
            if len(tail) < 2:
                break
            if any(c.isdigit() for c in tail) or tail.isupper():
                picked.append(tail)
                continue
            break
        return " ".join(picked)
    return None


def _sku_from_features_or_name(features: dict[str, str], name: str | None) -> str | None:
    return text_clean(features.get(SPEC_SKU)) or _model_token_from_name(name)


def _find_main_product(apollo: dict[str, Any], sku_id: str) -> dict[str, Any]:
    """The GraphqlProduct entity for sku_id that carries its own featureGroups."""
    best: dict[str, Any] = {}
    for val in apollo.values():
        if not isinstance(val, dict) or val.get("__typename") != "GraphqlProduct":
            continue
        if _norm_id(val.get("id")) != str(sku_id):
            continue
        if val.get("featureGroups"):
            return val
        best = best or val
    return best


def _resolve_features(apollo: dict[str, Any], product: dict[str, Any]) -> dict[str, str]:
    """name -> value map of the main product's technical features only."""
    features: dict[str, str] = {}
    for group in product.get("featureGroups") or []:
        for ref in group.get("features") or []:
            ent = apollo.get(ref.get("__ref")) if isinstance(ref, dict) else None
            if isinstance(ent, dict) and ent.get("name") is not None:
                name = ent["name"]
                value = ent.get("value")
                if name not in features or features[name] in (None, ""):
                    features[name] = value
    return features


def _entity_by_id(apollo: dict[str, Any], typename: str, sku_id: str) -> dict[str, Any]:
    target = f"Media:de:{sku_id}"
    for val in apollo.values():
        if isinstance(val, dict) and val.get("__typename") == typename and val.get("id") == target:
            return val
    return {}


def _screen_size(features: dict[str, str]) -> str | None:
    """Screen diagonal in English 'inches' unit (per user), e.g. '43 inches'."""
    zoll = features.get(SPEC_SCREEN_SIZE)
    if zoll:
        num = text_clean(str(zoll)).replace(",", ".")
        return f"{num} inches" if num else None
    alt = features.get(SPEC_SCREEN_SIZE_ALT)  # e.g. "108 cm / 43 Zoll"
    if alt:
        m = re.search(r"([\d.,]+)\s*Zoll", alt)
        if m:
            return f"{m.group(1).replace(',', '.')} inches"
        return text_clean(alt)
    return None


def _screen_size_from_name(name: str | None) -> str | None:
    """Parse an explicit Zoll/inch diagonal from the product name."""
    m = re.search(r"(\d{2,3}(?:[.,]\d+)?)\s*(?:Zoll|inches?|\")", name or "", re.I)
    if not m:
        return None
    value = m.group(1).replace(",", ".")
    try:
        return f"{value} inches" if 10 <= float(value) <= 150 else None
    except ValueError:
        return None


def _power_use(features: dict[str, str]) -> str | None:
    """HDR on-mode power only — NO SDR fallback (per user)."""
    val = features.get(SPEC_POWER_HDR)
    if val in (None, ""):
        return None
    return f"{text_clean(str(val))} W"


def _review_stats(apollo: dict[str, Any], sku_id: str) -> dict[str, Any]:
    """Bazaarvoice stats from CofrCoreFeature.reviewStatistics for this product."""
    core = _entity_by_id(apollo, "CofrCoreFeature", sku_id)
    stats = core.get("reviewStatistics") if isinstance(core, dict) else None
    if isinstance(stats, dict):
        return {
            "average": stats.get("averageOverallRating"),
            "total": stats.get("totalReviewCount"),
        }
    return {"average": None, "total": None}


def _jsonld_rating(html: str) -> tuple[float | None, int | None]:
    m = re.search(
        r'"aggregateRating":\{"@type":"AggregateRating","ratingValue":"([\d.]+)","ratingCount":"(\d+)"\}',
        html,
    )
    if not m:
        return None, None
    return float(m.group(1)), int(m.group(2))


def _embedded_reviews(apollo: dict[str, Any], limit: int = 20) -> list[dict[str, Any]]:
    """Server-embedded GraphqlReview entities (only ~10; full top-20 needs the reviews API)."""
    reviews: list[dict[str, Any]] = []
    for val in apollo.values():
        if not isinstance(val, dict) or val.get("__typename") != "GraphqlReview":
            continue
        reviews.append(
            {
                "rating": val.get("rating"),
                "title": text_clean(val.get("title")),
                "text": review_content(val),
                "date": (val.get("date") or "")[:10],
                "verified": val.get("isVerifiedPurchaser"),
                "ratings_only": val.get("isRatingsOnly"),
            }
        )
    # written reviews first (those with text), then by date desc
    reviews.sort(key=lambda r: (bool(r["text"]), r["date"] or ""), reverse=True)
    return reviews[:limit]


def _format_reviews(reviews: list[dict[str, Any]], limit: int = 20) -> str | None:
    """OTTO format: 'review1 - <text> ||| review2 - <text> ...' (text only)."""
    texts = [text_clean(r.get("text")) for r in reviews]
    texts = [t for t in texts if t]
    if not texts:
        return None
    return MULTI_VALUE_DELIMITER.join(
        f"review{idx} - {text}" for idx, text in enumerate(texts[:limit], start=1)
    )


def review_content(review: dict[str, Any]) -> str | None:
    """Return the user-authored review content shown by MediaMarkt.

    Bazaarvoice reviews may contain only Vorteile/Nachteile and no
    ``feedback.full`` value.  Those entries are still meaningful written
    reviews.  UI metadata (variant attribution, author, verified badge,
    helpful count, media, and so on) is deliberately not included.
    """
    feedback = review.get("feedback") or {}
    if not isinstance(feedback, dict):
        feedback = {}

    def feedback_text(value: Any) -> str | None:
        # Pros/cons arrive as arrays in the API, but older responses use
        # strings. Never stringify containers: [] is not authored content.
        if isinstance(value, str):
            return text_clean(value)
        if isinstance(value, list):
            items = [text_clean(item) for item in value if isinstance(item, str)]
            return ", ".join(item for item in items if item) or None
        return None

    def first_feedback_text(*keys: str) -> str | None:
        for key in keys:
            value = feedback_text(feedback.get(key))
            if value:
                return value
        return None

    values = [
        # Current MediaMarkt GetProductReviews schema (captured 2026-09-05)
        # uses advantages/disadvantages. Keep the older aliases as fallbacks
        # so a PWA schema transition does not silently drop authored text.
        ("Vorteile", first_feedback_text("advantages", "positive", "pros")),
        ("Nachteile", first_feedback_text("disadvantages", "negative", "cons")),
    ]
    parts: list[str] = []
    for label, value in values:
        if value:
            parts.append(f"{label}: {value}")
    body = feedback_text(feedback.get("full"))
    if body:
        parts.append(body)
    if not parts:
        return None
    # Preserve the source punctuation; a single pipe separates fields inside
    # one review, while the existing triple-pipe separates different reviews.
    return " | ".join(parts)


def tv_extract_pdp_spec(features: dict[str, str], name: str | None = None) -> dict[str, Any]:
    """TV product-specific PDP spec fields (No.40-43)."""
    return {
        "screen_size": _screen_size_from_name(name) or _screen_size(features),
        "estimated_annual_electricity_use": _power_use(features),
        "model_year": text_clean(features.get(SPEC_MODEL_YEAR)),
    }


def parse_pdp_html(html: str, sku_id: str, cfg: Any = None) -> dict[str, Any] | None:
    """Parse a MediaMarkt PDP into the SEG detail fields. Common fields
    (delivery, pickup, sku, ratings, reviews) are product-agnostic; the
    product-specific spec fields come from cfg.extract_pdp_spec(features) — TV:
    screen_size/model_year/electricity, REF: ref_refrigerator_type/ref_capacity,
    LDY: ldy_loading_type/ldy_capacity. cfg=None falls back to the TV extractor.
    """
    sku_id = str(sku_id)
    state = extract_preloaded_state(html)
    if not state:
        return None
    apollo = (state or {}).get("apolloState") or {}

    product = _find_main_product(apollo, sku_id)
    if not product:
        return None
    features = _resolve_features(apollo, product)
    pickup = _entity_by_id(apollo, "CofrPickupFeature", sku_id)

    spec_extractor = getattr(cfg, "extract_pdp_spec", None) or tv_extract_pdp_spec
    product_name = text_clean(product.get("title") or product.get("name"))
    spec = spec_extractor(features, product_name)
    bundle = is_bundle_product(product_name)

    # delivery_availability = the REAL displayed text (DOM), German + English.
    d_de, d_en = extract_delivery_text(html)
    # pick_up_availability (Option B) = pickup-ability status, no store time.
    pickable = pickup.get("isProductPickable") if pickup else None
    p_de = "Im Markt abholbar" if pickable else "Nicht im Markt abholbar"
    p_en = PICKUP_AVAILABLE_EN if pickable else PICKUP_UNAVAILABLE_EN

    stats = _review_stats(apollo, sku_id)
    ld_rating, ld_count = _jsonld_rating(html)
    avg = stats["average"] if stats["average"] is not None else ld_rating
    total = stats["total"] if stats["total"] is not None else ld_count
    reviews = _embedded_reviews(apollo)
    if bundle:
        # A bundle page also embeds its components. Only its own reviews query
        # can supply ratings/reviews; page-wide JSON-LD/entities are not scoped.
        avg, total, reviews = None, None, []

    return {
        "sku_id": sku_id,
        IS_BUNDLE: bundle,
        # No.37-38 delivery / pickup
        "delivery_availability": d_de,
        "delivery_availability_en": d_en,
        "pick_up_availability": p_de,
        "pick_up_availability_en": p_en,
        # No.39 similar — needs Alternativen/reco source
        "retailer_sku_name_similar": None,
        # sku is common; product-specific specs come from cfg.extract_pdp_spec
        "sku": _sku_from_features_or_name(features, product_name),
        **spec,
        # No.44-46 ratings
        "star_rating": round(avg, 1) if avg is not None else None,
        "count_of_star_ratings": total,
        "count_of_reviews": None,  # written-review count needs reviews API
        # No.47-48 reviews
        "summarized_review_content": None,  # KI summary not server-rendered
        "detailed_review_content": _format_reviews(reviews),
        "_embedded_review_count": len(reviews),
        "_needs_review_api": True,
    }


# ---------------------------------------------------------------------------
# Lazy GraphQL responses (captured in-browser) — fill the 3 PDP fields that are
# NOT in the PDP SSR. See MMKT/step00_capture_pdp_har.py for how they are fetched.
# ---------------------------------------------------------------------------

def _unwrap_data(resp: Any) -> dict[str, Any]:
    """Accept a full GraphQL response ({data:{...}}) or the inner data dict."""
    if isinstance(resp, dict):
        data = resp.get("data", resp)
        return data if isinstance(data, dict) else {}
    return {}


def parse_reviews_summary(resp: Any) -> str | None:
    """GetReviewsSummary → summarized_review_content (KI German paragraph). No.47."""
    data = _unwrap_data(resp)
    return text_clean(data.get("reviewsSummary"))


def _rating_distribution_stats(distribution: Any) -> tuple[int | None, float | None]:
    """Return (rating count, weighted average) for a complete 1..5 distribution.

    A missing or malformed distribution is unknown (None, None). An explicitly
    present all-zero distribution is a known unrated product (0, None).
    """
    if not isinstance(distribution, list) or not distribution:
        return None, None
    pairs: list[tuple[float, int]] = []
    for item in distribution:
        if not isinstance(item, dict):
            return None, None
        try:
            value = float(item.get("value"))
            count = int(item.get("count"))
        except (TypeError, ValueError):
            return None, None
        if not 1 <= value <= 5 or count < 0:
            return None, None
        pairs.append((value, count))
    if len(pairs) != 5 or {value for value, _ in pairs} != {1, 2, 3, 4, 5}:
        return None, None
    total = sum(count for _, count in pairs)
    if total == 0:
        return 0, None
    average = sum(value * count for value, count in pairs) / total
    return total, round(average, 1)


def parse_product_reviews(resp_pages: Any, *, top: int = 20) -> dict[str, Any]:
    """GetProductReviews (one or more reviewPage responses) → review fields.

    Returns star_rating + count_of_star_ratings from the rating distribution,
    count_of_reviews from totalResults (including ratings-only entries), and
    detailed_review_content (top-N reviews with full/pro/con text). No.44-48.
    """
    pages = resp_pages if isinstance(resp_pages, list) else [resp_pages]
    total_results: int | None = None
    distribution_sum: int | None = None
    distribution_average: float | None = None
    empty_result = False
    merged: dict[str, dict[str, Any]] = {}  # review id -> review
    for page_index, page in enumerate(pages):
        if isinstance(page, dict) and page.get("errors"):
            continue
        data = _unwrap_data(page)
        reviews_obj = data.get("reviews") or {}
        if not isinstance(reviews_obj, dict):
            continue
        if total_results is None and reviews_obj.get("totalResults") is not None:
            total_results = reviews_obj.get("totalResults")
        rating = reviews_obj.get("rating")
        dist = rating.get("distribution") if isinstance(rating, dict) else None
        if page_index == 0:
            # Explicit successful empty result, not a missing/failed response.
            # A positive or malformed distribution must never become zero just
            # because totalResults is zero (ratings-only products exist).
            empty_result = (
                reviews_obj.get("totalResults") == 0
                and reviews_obj.get("reviews") == []
                and "rating" in reviews_obj
                and (
                    rating is None
                    or rating == {}
                    or (isinstance(rating, dict) and dist in (None, []))
                    or _rating_distribution_stats(dist)[0] == 0
                )
            )
        if dist and distribution_sum is None:
            distribution_sum, distribution_average = _rating_distribution_stats(dist)
        for rv in reviews_obj.get("reviews") or []:
            rid = rv.get("id") or rv.get("cid")
            if rid and rid not in merged:
                merged[rid] = rv

    ordered = sorted(
        merged.values(),
        key=lambda r: (bool(review_content(r)), r.get("date") or ""),
        reverse=True,
    )
    written = [
        {
            "rating": r.get("rating"),
            "title": text_clean(r.get("title")),
            "text": review_content(r),
        }
        for r in ordered
        if review_content(r)
    ]
    return {
        "star_rating": distribution_average,
        # totalResults may include ratings-only entries. Keep rating count
        # unknown when no valid distribution was returned so
        # merge_detail can preserve comparison's count and step09 can use the
        # listing AggregateRating fallback.
        "count_of_star_ratings": distribution_sum,
        "count_of_reviews": total_results,
        "detailed_review_content": _format_reviews(written[:top]),
        "_written_review_count": len(written),
        "_empty_review_result": (
            empty_result and not merged and distribution_sum in (None, 0)
        ),
    }


def parse_similar(resp: Any, *, self_sku_id: str | None = None) -> str | None:
    """GetComparisonTableRecommendations → retailer_sku_name_similar. No.39.

    "Alternativen im Vergleich" product titles, excluding the product itself.
    """
    data = _unwrap_data(resp)
    table = ((data.get("comparisonTableRecommendations") or {}).get("tableData") or {})
    titles: list[str] = []
    for prod in table.get("products") or []:
        agg = prod.get("productAggregate") or {}
        pid = _norm_id(agg.get("productId")) or _norm_id(
            (prod.get("cofrProductAggregate") or {}).get("productId")
        )
        if self_sku_id and pid == str(self_sku_id):
            continue
        title = text_clean((agg.get("product") or {}).get("title"))
        if title and title not in titles:
            titles.append(title)
    return MULTI_VALUE_DELIMITER.join(titles) if titles else None


def _reconstruct_delivery(deliv: dict) -> tuple[str | None, str | None]:
    """Delivery text reconstructed from cofrDeliveryFeature (GraphQL-only path):
    displayStatus + earliest fulfillment date — not the store-specific DOM text."""
    status = (deliv or {}).get("displayStatus")
    de, en = DELIVERY_STATUS_LABELS.get(status, (status, None))
    earliest = ((deliv or {}).get("fulfillmentTime") or {}).get("earliest")
    if status in ("AVAILABLE", "PARTIALLY_AVAILABLE") and earliest:
        ymd = earliest[:10].split("-")
        if len(ymd) == 3:
            date = f"{ymd[2]}.{ymd[1]}.{ymd[0]}"
            return f"Lieferung nach Hause ab {date}", f"Home delivery from {date}"
    return de, en


def _comparison_main(resp: Any, sku_id: str) -> tuple[dict | None, list[dict]]:
    data = _unwrap_data(resp)
    prods = (((data.get("comparisonTableRecommendations") or {}).get("tableData") or {}).get("products") or [])
    if not prods:
        return None, []
    main = None
    for p in prods:
        aggregate = p.get("productAggregate") or {}
        cofr = p.get("cofrProductAggregate") or {}
        candidate_ids = {
            _norm_id(aggregate.get("productId")),
            _norm_id(cofr.get("productId")),
            _norm_id(cofr.get("id")),
        }
        if str(sku_id) in candidate_ids:
            main = p
            break
    if main is None:
        return None, []
    others = [p for p in prods if p is not main]
    return main, others


def parse_comparison_detail(resp: Any, sku_id: str, cfg: Any = None) -> dict[str, Any] | None:
    """GraphQL-only PDP detail from GetComparisonTableRecommendations — NO page
    navigation. The main product (matched by sku_id) carries specs
    (featureGroupsWithProductId), delivery, pickup, ratings; the rest are the
    similar items. Returns None if the response has no products (caller falls back).
    Reviews/summary are filled separately by merge_detail.
    """
    sku_id = str(sku_id)
    main, others = _comparison_main(resp, sku_id)
    if not main:
        return None
    pa = (main.get("productAggregate") or {}).get("product") or {}
    fg = (pa.get("featureGroupsWithProductId") or {}).get("featureGroups") or []
    feats: dict[str, str] = {}
    for g in fg:
        for f in g.get("features") or []:
            if isinstance(f, dict) and f.get("name") is not None:
                name = f["name"]
                value = f.get("value")
                if name not in feats or feats[name] in (None, ""):
                    feats[name] = value

    spec_extractor = getattr(cfg, "extract_pdp_spec", None) or tv_extract_pdp_spec
    product_name = text_clean(pa.get("title") or pa.get("name"))
    spec = spec_extractor(feats, product_name)
    bundle = is_bundle_product(product_name)

    agg = main.get("cofrProductAggregate") or {}
    deliv = (agg.get("cofrDeliveryFeature") or {}).get("delivery") or {}
    pickable = (agg.get("cofrPickupFeature") or {}).get("isProductPickable")
    stats = (agg.get("cofrCoreFeature") or {}).get("reviewStatistics") or {}

    d_de, d_en = _reconstruct_delivery(deliv)
    p_de = "Im Markt abholbar" if pickable else "Nicht im Markt abholbar"
    p_en = PICKUP_AVAILABLE_EN if pickable else PICKUP_UNAVAILABLE_EN
    avg = stats.get("averageOverallRating")
    total = stats.get("totalReviewCount")
    if bundle:
        avg, total = None, None

    similar_titles: list[str] = []
    for o in others:
        t = text_clean(((o.get("productAggregate") or {}).get("product") or {}).get("title"))
        if t and t not in similar_titles:
            similar_titles.append(t)

    return {
        "sku_id": sku_id,
        IS_BUNDLE: bundle,
        "delivery_availability": d_de, "delivery_availability_en": d_en,
        "pick_up_availability": p_de, "pick_up_availability_en": p_en,
        "sku": _sku_from_features_or_name(feats, product_name),
        **spec,
        "retailer_sku_name_similar": MULTI_VALUE_DELIMITER.join(similar_titles) or None,
        "star_rating": round(avg, 1) if avg is not None else None,
        "count_of_star_ratings": total,
        "count_of_reviews": None,
        "summarized_review_content": None,
        "detailed_review_content": None,
    }
