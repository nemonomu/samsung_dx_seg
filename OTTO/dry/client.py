"""Bounded HTTP and lazy, same-option PDP supplementation."""
import io
import json
import os
import re
import time
from collections import Counter
from copy import deepcopy
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup

from common import column_evidence, compare, datasheet, listing, review_rating
from dry.config import CAPACITY_LABELS, CATEGORY_LABELS, COMPARE_LABELS, SEARCH_TERM, SEARCH_URL, DryError, PDF_PARSE_TIMEOUT, PDF_MAX_ATTEMPTS
from dry.fields import capacity, capacity_candidate, capacity_label, public_product_url, text, loading, savings, DRYER, valid_sku, sku_rejection, dimension_sku
from dry.pdf_process import pdf_attempt

MAX_PDF_BYTES = 20_000_000  # Existing download bound; at most one cached document.
COMPARISON_FIELD_LABELS = {"sku": ("Modellbezeichnung",), "capacity": CAPACITY_LABELS,
                           "loading_type": ("Beladung", "Bauart")}


class RequestFailure(DryError):
    def __init__(self, code, status=None):
        super().__init__(code)
        self.status = status


class Client:
    def __init__(self, events, timeout=30, attempts=3, pause=0.25, pdf_timeout=PDF_PARSE_TIMEOUT):
        self.events, self.timeout, self.attempts, self.pause = events, timeout, attempts, pause
        self.compare_cache = {}
        self.compare_supplemented = set()  # One bounded supplement per option/field/run.
        self.tile_cache = {}
        self.rating_cache = {}
        self.rating_failures = {}
        self._pdf_uri, self._pdf_body = None, None
        self.last_page_meta = {}
        self.pdf_timeout = pdf_timeout
        self.tile_http_400_failures = 0  # Run total for diagnostics, never the abort counter.
        self.tile_unexpected_ids = []
        self.tile_unidentified_rows = 0
        self._pdp_session = None
        self._pdp_error = None

    def pdp(self, target, needed, *, comparison_name=None):
        """Read missing fields only from a verified product and option's PDP."""
        product = text(target.get("product_id"))
        variation = text(target.get("variation_id"))
        try:
            url = public_product_url(target.get("product_url"), variation) if variation else None
        except ValueError:
            url = None
        if not product or not variation or not url:
            return {"_error": "pdp_identity_missing", "_error_kind": "extraction"}
        if self._pdp_session is None:
            session = None
            try:
                from common.browser import BrowserSession
                session = BrowserSession(mode="zenrows", proxy_country="de", warmup_listing_url=SEARCH_URL,
                                         nav_timeout_ms=90000, detail_wait_ms=20000, settle_ms=3000,
                                         max_attempts=2, retry_backoff_ms=4000)
                try:
                    session.open()
                except BaseException:
                    try:
                        session.close()
                    except Exception:
                        pass
                    raise
                self._pdp_session = session
                self._pdp_error = None
            except Exception as exc:
                self._pdp_error = "pdp_connect_failed:" + type(exc).__name__
                return {"_error": self._pdp_error, "_error_kind": "request"}
        self.events.emit("request_start", endpoint="product_pdp", attempt=1)
        outcome = "failed"
        try:
            with self.events.activity("request:product_pdp"):
                response = self._pdp_session.fetch_pdp(url)
            if response.get("status") != 200 or not response.get("detail_present"):
                return {"_error": "pdp_request_failed", "_error_kind": "request"}
            final_url = response.get("final_url")
            if final_url and urlsplit(final_url).hostname != "www.otto.de":
                return {"_error": "pdp_unexpected_host", "_error_kind": "extraction"}
            soup = BeautifulSoup(response.get("body") or b"", "lxml")
            frames = soup.select(".pdp-frame")
            if len(frames) != 1:
                return {"_error": "pdp_frame_unverified", "_error_kind": "extraction"}
            frame = frames[0]
            frame_product = text(frame.get("data-product-id"))
            frame_variation = text(frame.get("data-variation-id"))
            canonicals = soup.select('link[rel="canonical"][href]')
            canonical_url = urlsplit(canonicals[0].get("href", "")) if len(canonicals) == 1 else None
            group_matches = (re.fullmatch(r"C\d+", product) and frame_product == product[1:]
                             and canonical_url is not None and canonical_url.hostname == "www.otto.de"
                             and canonical_url.path.rstrip("/").endswith("-" + product))
            if frame_variation != variation or (frame_product != product and not group_matches):
                return {"_error": "pdp_product_or_option_mismatch", "_error_kind": "extraction"}
            detail = frame.select_one(".pdp_details__characteristics-html")
            tables = detail.select(".dv_characteristicsTable") if detail else []
            if not tables:
                return {"_error": "pdp_table_unverified", "_error_kind": "extraction"}
            values = {}
            for table in tables:
                for row in table.select("tr"):
                    cells = row.find_all("td")
                    if len(cells) >= 2:
                        label, value = (text(cell.get_text(" ", strip=True)) for cell in cells[:2])
                        if label and value:
                            values.setdefault(label, set()).add(value)
            heading = frame.select_one("h1")
            descriptions = [target.get("retailer_sku_name"), target.get("selection_name"), comparison_name,
                            heading.get_text(" ", strip=True) if heading else ""]
            for key in ("Produkttyp", "Produktart", "Gerätetyp"):
                descriptions.extend(values.get(key, ()))
            combined = any(re.search(r"\bwasch[- ]?trockner\b", text(value), re.I) for value in descriptions)
            dry_capacity_labels = tuple(label for label in CAPACITY_LABELS if "trock" in label.casefold())
            labels = {"sku": ("Modellbezeichnung",), "capacity": dry_capacity_labels if combined else CAPACITY_LABELS,
                      "loading_type": ("Beladung", "Bauart")}
            parsers = {"sku": valid_sku, "capacity": lambda v: capacity(v, labelled=True),
                       "loading_type": loading}
            result = {}
            for field in needed:
                matches = []
                for label in labels[field]:
                    found = [(raw, parsers[field](raw)) for raw in sorted(values.get(label, set()))]
                    found = [(raw, normalized) for raw, normalized in found if normalized]
                    if len({normalized for _, normalized in found}) > 1:
                        result.update(_error="pdp_ambiguous_characteristic", _error_kind="extraction")
                        continue
                    if found:
                        raw, normalized = found[0]
                        matches.append({"label": label, "raw": raw, "normalized": normalized})
                        if field != "loading_type":
                            break
                if matches:
                    result[field] = matches[0]["raw"]
                if field == "loading_type" and len({match["normalized"] for match in matches}) > 1:
                    result.setdefault("_conflicts", {})[field] = matches
            outcome = "success" if "_error" not in result else "failed"
            return result
        except Exception as exc:
            return {"_error": "pdp_request_failed:" + type(exc).__name__, "_error_kind": "request"}
        finally:
            self.events.emit("request_end", endpoint="product_pdp", attempt=1, outcome=outcome)

    def close(self):
        if self._pdp_session is not None:
            session, self._pdp_session = self._pdp_session, None
            session.close()

    def fetch(self, url, endpoint, *, kind="html", headers=None, attempts=None):
        attempts = attempts or self.attempts
        for attempt in range(1, attempts + 1):
            started, status = time.monotonic(), None
            self.events.emit("request_start", endpoint=endpoint, attempt=attempt, max_attempts=attempts)
            try:
                with self.events.activity("request:" + endpoint, attempt=attempt):
                    request = Request(url, headers={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0.0.0 Safari/537.36",
                        "Accept-Language": "de-DE,de;q=0.9", "Referer": SEARCH_URL,
                        "Accept": "application/json" if kind == "json" else "*/*", **(headers or {})})
                    with urlopen(request, timeout=self.timeout) as response:
                        status = response.status
                        final_url = response.geturl()
                        if status != 200:
                            raise RequestFailure("unexpected_http_status", status)
                        body = bytearray()
                        max_bytes = MAX_PDF_BYTES if kind == "pdf" else 8_000_000
                        while True:
                            if time.monotonic() - started > self.timeout:
                                raise RequestFailure("response_deadline", status)
                            chunk = response.read1(65536)
                            if not chunk:
                                break
                            body.extend(chunk)
                            if len(body) > max_bytes:
                                raise RequestFailure("response_too_large", status)
                        body = bytes(body)
                payload = json.loads(body.decode("utf-8")) if kind == "json" else body
                self.events.emit("request_end", endpoint=endpoint, status=status, attempt=attempt,
                                 seconds=round(time.monotonic() - started, 2), outcome="success")
                if self.pause:
                    time.sleep(self.pause)
                return payload, {"status": status, "final_url": final_url}
            except (HTTPError, URLError, OSError, ValueError, RequestFailure) as exc:
                status = getattr(exc, "code", None) if isinstance(exc, HTTPError) else getattr(exc, "status", status)
                reason = str(exc) if isinstance(exc, RequestFailure) else type(exc).__name__
                self.events.emit("request_end", endpoint=endpoint, status=status, attempt=attempt,
                                 seconds=round(time.monotonic() - started, 2), outcome="failed", reason=reason)
                retryable = status is None or status in (200, 408, 425, 429) or status >= 500
                if not retryable or attempt == attempts:
                    raise RequestFailure("request_failed:" + endpoint + ":" + reason, status) from None
                time.sleep(min(attempt, 3))
        raise RequestFailure("request_failed:" + endpoint)

    def page(self, page, offset):
        data, _ = self.fetch(listing.build_everglades_url(SEARCH_TERM, offset), "listing", kind="json")
        intents = data.get("intents") if isinstance(data, dict) else None
        ranked = [it for it in intents or [] if isinstance(it, dict) and it.get("intent") == "ranked"]
        if len(ranked) != 1 or not isinstance(ranked[0].get("products"), list):
            raise RequestFailure("listing_ranked_contract_changed")
        products = ranked[0]["products"]
        if any(not isinstance(p, dict) or not p.get("id") for p in products):
            raise RequestFailure("listing_product_contract_changed")
        count = ranked[0].get("count")
        if count is not None and (isinstance(count, bool) or not isinstance(count, int) or count < 0):
            raise RequestFailure("listing_count_invalid")
        if not products and count is not None and offset < count:
            raise RequestFailure("listing_empty_before_reported_end")
        sponsored_intents = [it for it in intents if isinstance(it, dict) and it.get("intent") == "sponsored"]
        if (len(sponsored_intents) > 1 or sponsored_intents
                and not isinstance(sponsored_intents[0].get("products"), list)):
            raise RequestFailure("listing_sponsored_contract_changed")
        sponsored = sponsored_intents[0]["products"] if sponsored_intents else []
        if any(not isinstance(p, dict) or not p.get("id") for p in sponsored):
            raise RequestFailure("listing_product_contract_changed")
        # DRY candidates include every received occurrence. Slots order ads but
        # never cap the combined response or defer its ordinary tail to a later GET.
        rows, organic_index, sponsored_index = [], 0, 0
        slots = set(listing.SPONSORED_SLOT_POSITIONS)
        while organic_index < len(products) or sponsored_index < len(sponsored):
            if sponsored_index < len(sponsored) and (len(rows) + 1 in slots or organic_index == len(products)):
                product = sponsored[sponsored_index]
                sponsored_index += 1
            else:
                product = products[organic_index]
                organic_index += 1
            row = dict(product_id=text(product.get("id")),
                       variation_id=text(product.get("bestVariationId") or product.get("id")),
                       retailer_sku_name=text(product.get("name")) or None)
            if any(not re.fullmatch(r"[A-Za-z0-9_-]+", str(row.get(k) or "")) for k in ("product_id", "variation_id")):
                raise RequestFailure("listing_identifier_missing_or_invalid")
            row["product_url"] = public_product_url(product.get("variationPath"), row["variation_id"])
            rows.append(row)
        if len(rows) != len(products) + len(sponsored):
            raise RequestFailure("listing_candidate_accounting_mismatch")
        # Keep the established overlapping API step separate from candidate count.
        consumed = min(len(products), listing.LISTING_POSITIONS_PER_PAGE - min(len(sponsored), len(listing.SPONSORED_SLOT_POSITIONS)))
        end = not products or (count is not None and offset + consumed >= count)
        display_count = ranked[0].get("displayCount")
        self.last_page_meta = dict(count=count,
            display_count=display_count if type(display_count) is int and display_count >= 0 else None,
            organic_occurrences=len(products), sponsored_occurrences=len(sponsored))
        fingerprint = tuple(str(p["id"]) + ":" + str(p.get("bestVariationId")) for p in products)
        return rows, consumed, end, fingerprint

    def tiles(self, ids, _state=None):
        if not ids:
            return {}
        ids = list(dict.fromkeys(ids))
        needed = [vid for vid in ids if vid not in self.tile_cache]
        if len(needed) < len(ids):
            self.events.emit("cache_hit", endpoint="tiles", count=len(ids)-len(needed), status="confirmed")
        if not needed:
            return {vid: deepcopy(self.tile_cache[vid]) for vid in ids}
        # LDY scope: a new top-level batch starts fresh; recursive splits share state.
        state = _state if _state is not None else {"bad_ids": 0}
        self.events.emit("tile_targets", variation_ids=needed)
        url = listing.CROCOTILE_URL + "?variationIds=" + ",".join(quote(v, safe="") for v in needed)
        try:
            data, response = self.fetch(url, "tiles", kind="json", headers=listing.CROCOTILE_HEADERS)
        except RequestFailure as exc:
            if exc.status != 400:
                raise
            if len(needed) > 1:
                mid = len(needed) // 2
                fresh = {**self.tiles(needed[:mid], state), **self.tiles(needed[mid:], state)}
                return {**{vid: deepcopy(self.tile_cache[vid]) for vid in ids if vid not in needed}, **fresh}
            state["bad_ids"] += 1
            self.tile_http_400_failures += 1
            limit = listing.CROCOTILE_SINGLETON_FAILURE_LIMIT
            abort = state["bad_ids"] >= limit
            self.events.emit("failure", stage="listing", variation_id=needed[0], reason="tile_id_rejected",
                             status=400, batch_failures=state["bad_ids"], total_failures=self.tile_http_400_failures,
                             failure_limit=limit, outcome="aborted_systemic_400" if abort else "skipped_id")
            if abort:
                raise RequestFailure("systemic_tile_rejection", 400) from None
            return {vid: deepcopy(self.tile_cache[vid]) for vid in ids if vid not in needed}
        if not isinstance(data, list) or any(not isinstance(t, dict) for t in data):
            raise RequestFailure("tile_contract_changed")
        counts = Counter(str(tile.get("variationId") or "") for tile in data)
        if counts[""]:
            self.tile_unidentified_rows += counts[""]
            self.events.emit("failure", stage="listing", reason="tile_option_id_missing",
                             count=counts[""], row_saved=False)
        for vid in counts:
            if vid and vid not in needed:
                if vid not in self.tile_unexpected_ids:
                    self.tile_unexpected_ids.append(vid)
                self.events.emit("failure", stage="listing", variation_id=vid,
                                 reason="unexpected_tile_option", row_saved=False)
        for vid in needed:
            if counts[vid] > 1:
                self.events.emit("failure", stage="listing", variation_id=vid,
                                 reason="duplicate_tile_option", row_saved=True)
        for tile in data:
            vid = str(tile.get("variationId") or "")
            if vid in needed:
                self.tile_cache[vid] = minimal_tile(tile)
                if (os.getenv("DX_COLUMN_EVIDENCE_DIR") and counts[vid] == 1
                        and response.get("status") == 200 and response.get("final_url") == url):
                    self.tile_cache[vid]["_column_price_source"] = [
                        dict(observation, comparison="presence") for observation in column_evidence.capture_prices(tile)
                    ]
                self.events.emit("parsed", endpoint="tiles", count=1)
        return {vid: deepcopy(self.tile_cache[vid]) for vid in ids if vid in self.tile_cache}

    def _comparison_response(self, ids, *, labels=COMPARE_LABELS, include_names=True):
        self.events.emit("comparison_targets", variation_ids=ids)
        url = compare.VERGLEICH_URL + "?" + urlencode({"variationIds": ",".join(ids)})
        body, response = self.fetch(url, "comparison")
        if review_rating.response_problem(response, url):
            raise RequestFailure("comparison_redirect")
        soup = BeautifulSoup(body, "lxml")
        self.events.emit("parsed", endpoint="comparison", count=1)
        names = comparison_names(soup, set(ids)) if include_names else {}
        values = {label: compare._row_values(soup, label) for label in labels}
        result = {}
        for vid in ids:
            chars = {label: vals[vid] for label, vals in values.items() if vals.get(vid)}
            if names.get(vid):
                chars["_name"] = names[vid]
            if not chars:
                chars["_unavailable"] = "comparison_option_missing"
            if include_names and not names.get(vid):
                chars["_title_reason"] = "comparison_product_title_unavailable"
            # Empty cells and '-' are present; absent rows/cells are different.
            chars["_present_labels"] = [label for label, vals in values.items() if vid in vals]
            result[vid] = chars
        return result

    def comparison(self, ids, *, supplement=None):
        ids = list(dict.fromkeys(ids))
        if supplement:
            return self._supplement_comparison(ids, supplement)
        needed = [v for v in dict.fromkeys(ids) if v not in self.compare_cache]
        hits = [v for v in ids if v not in needed]
        for failed in (False, True):
            count = sum(bool(self.compare_cache[v].get("_error")) == failed for v in hits)
            if count:
                self.events.emit("failure_reused" if failed else "cache_hit", endpoint="comparison", count=count,
                                 status="failed" if failed else "confirmed_response")
        if needed:
            try:
                self.compare_cache.update(self._comparison_response(needed))
            except RequestFailure as exc:
                for vid in needed:
                    self.compare_cache[vid] = {"_error": str(exc), "_error_kind": "request"}
        return {v: deepcopy(self.compare_cache[v]) for v in ids}

    def _supplement_comparison(self, ids, requested):
        pending = {vid: [field for field in fields if field in COMPARISON_FIELD_LABELS
                        and (vid, field) not in self.compare_supplemented]
                   for vid, fields in requested.items() if vid in ids and vid != ids[0]}
        pending = {vid: fields for vid, fields in pending.items() if fields}
        if not pending:
            self.events.emit("comparison_supplement_skipped", reason="already_attempted", count=len(requested))
            return {vid: deepcopy(self.compare_cache.get(vid, {})) for vid in ids}
        sent = [ids[0], *pending]  # Include cached reference in the actual HTTP request.
        normalizers = {"sku": valid_sku, "capacity": lambda value: capacity(value, labelled=True),
                       "loading_type": loading}
        recovery_labels = {**COMPARISON_FIELD_LABELS,
                           "loading_type": (*COMPARISON_FIELD_LABELS["loading_type"], *CATEGORY_LABELS)}
        def normalized(field, label, value):
            if label in CATEGORY_LABELS and not DRYER.search(text(value)):
                return None
            return normalizers[field](value)
        # A response fetched for one omitted row may also contain another needed
        # field. Read it now, before considering another group or the own PDF.
        recovery = {vid: list(dict.fromkeys([*fields, *(
            field for field, labels in recovery_labels.items()
            if not any(normalized(field, label, self.compare_cache.get(vid, {}).get(label)) for label in labels)
        )])) for vid, fields in pending.items()}
        self.compare_supplemented.update((vid, field) for vid, fields in pending.items() for field in fields)
        self.events.emit("comparison_supplement_start", reference=ids[0], targets=pending,
                         reason="missing_characteristic_rows", max_attempts=self.attempts)
        needed_labels = tuple(dict.fromkeys(label for fields in recovery.values()
                              for field in fields for label in recovery_labels[field]))
        need_names = any(not self.compare_cache.get(vid, {}).get("_name") for vid in pending)
        try:
            fresh = self._comparison_response(sent, labels=needed_labels, include_names=need_names)
        except RequestFailure as exc:
            for vid in pending:
                self.compare_cache.setdefault(vid, {}).update(_error=str(exc), _error_kind="request")
            self.events.emit("comparison_supplement_end", status="failed", reason=str(exc), count=len(pending))
        else:
            for vid, fields in recovery.items():
                old = self.compare_cache.setdefault(vid, {})
                own = fresh.get(vid, {})
                labels = {label for field in fields for label in recovery_labels[field]}
                added = []
                for field in fields:
                    for label in recovery_labels[field]:
                        if (compare._present(own.get(label)) and
                                (not compare._present(old.get(label)) or
                                 (not normalized(field, label, old.get(label)) and normalized(field, label, own[label])))):
                            old[label] = own[label]
                            added.append(label)
                name_added = not old.get("_name") and bool(own.get("_name"))
                if name_added:
                    old["_name"] = own["_name"]
                    old.pop("_title_reason", None)
                old["_present_labels"] = list(dict.fromkeys(old.get("_present_labels", []) +
                    [label for label in own.get("_present_labels", []) if label in labels]))
                if added or name_added:
                    old.pop("_unavailable", None)
                confirmed = []
                for field in COMPARISON_FIELD_LABELS:
                    sources = [("comparison_model" if field == "sku" else "comparison_spec:" + label
                                if field == "capacity" else "dryer_category:" + label if label in CATEGORY_LABELS else label)
                               for label in recovery_labels[field]
                               if label in added and normalized(field, label, old.get(label))]
                    if name_added and field != "sku" and normalizers[field](old["_name"]):
                        sources.append("comparison_title")
                    if sources:
                        confirmed.append(field)
                        old.setdefault("_supplemented_sources", {}).setdefault(field, []).extend(sources)
                # Opportunistic reads replace another planned request only when
                # they actually confirmed that field. Missing data may still
                # need its own proven reference; never suppress that request.
                self.compare_supplemented.update((vid, field) for field in confirmed)
                present = any(label in old["_present_labels"] for field in pending[vid]
                              for label in COMPARISON_FIELD_LABELS[field])
                self.events.emit("comparison_supplement_result", variation_id=vid, fields=fields,
                                 added_labels=added, title_recovered=bool(name_added), confirmed_fields=confirmed,
                                 status="confirmed" if confirmed else "field_present_without_new_valid_value"
                                 if present else "field_rows_unavailable",
                                 reason=own.get("_unavailable"))
            self.events.emit("comparison_supplement_end", status="read", count=len(pending))
        return {vid: deepcopy(self.compare_cache.get(vid, {})) for vid in ids}

    def pdf(self, uri, *, need_sku, need_capacity, need_loading=False):
        needed = dict(sku=need_sku, capacity=need_capacity, loading_type=need_loading)
        if not any(needed.values()):
            return {}
        if not uri:
            return {"_unavailable": "own_pdf_link_missing"}
        try:
            parsed = urlsplit(uri)
        except ValueError:
            return {"_error": "own_pdf_link_invalid", "_error_kind": "extraction"}
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            return {"_error": "own_pdf_link_invalid", "_error_kind": "extraction"}
        if uri != self._pdf_uri:
            self._pdf_uri, self._pdf_body = None, None
        body = self._pdf_body
        if body is not None:
            self.events.emit("cache_hit", endpoint="product_pdf", count=1, status="document_bytes")
        retained, last, opened = {}, {}, False
        attempts = min(PDF_MAX_ATTEMPTS, max(1, self.attempts))
        for attempt in range(1, attempts + 1):
            remaining = {k: v and not retained.get(k) for k, v in needed.items()}
            self.events.emit("pdf_attempt", attempt=attempt, max_attempts=attempts,
                             needed=[k for k, v in remaining.items() if v], cached_document=body is not None,
                             request_timeout=self.timeout, parse_timeout=self.pdf_timeout)
            def progress(event, **values):
                nonlocal opened
                if event == "pdf_opened":
                    opened = True
                self.events.emit(event, **{**values, "attempt": attempt, "max_attempts": attempts})
            with self.events.activity("pdf", attempt=attempt):
                last, body = pdf_attempt(uri, body, remaining, self.timeout, self.pdf_timeout, progress)
            for field in needed:
                if last.get(field) and not retained.get(field):
                    retained[field] = last[field]
                    if last.get(field + "_raw"):
                        retained[field + "_raw"] = last[field + "_raw"]
            self.events.emit("pdf_attempt_end", attempt=attempt, confirmed=list(k for k in needed if retained.get(k)),
                             outcome="failed" if last.get("_error") else "read",
                             reason=last.get("_error") or last.get("_unavailable"))
            if (not last.get("_error") or not last.get("_retryable", False)
                    or all(not v or retained.get(k) for k, v in needed.items())):
                break
            if attempt < attempts:
                time.sleep(min(attempt, 3))
        result = {**retained, **{k: last[k] for k in ("_error", "_error_kind", "_unavailable") if k in last}}
        missing = [k for k, v in needed.items() if v and not retained.get(k)]
        if missing:
            result["_missing"] = missing
        # Reuse only bounded, opened bytes. Parse requested fields again: a shared
        # PDF URI alone never proves another option has the same model/capacity.
        if opened and body is not None and len(body) <= MAX_PDF_BYTES:
            self._pdf_uri, self._pdf_body = uri, body
        elif body is None:
            self._pdf_uri, self._pdf_body = None, None
        return result

    def rating(self, product_id):
        if product_id in self.rating_cache:
            self.events.emit("cache_hit", endpoint="rating", count=1, status="confirmed")
            result = deepcopy(self.rating_cache[product_id])
            self.events.emit("rating", item=product_id, reused=True, **result)
            return result
        if product_id in self.rating_failures:
            # An exhausted retry budget stays failed, including partial values.
            result = deepcopy(self.rating_failures[product_id])
            self.events.emit("failure_reused", endpoint="rating", count=1, status="failed")
            self.events.emit("rating", item=product_id, reused=True, **result)
            return result
        url = f"https://www.otto.de/kundenbewertungen/{quote(product_id, safe='')}/"
        retained = {"average_rating": None, "rating_count": None, "rating_state": "failed"}
        for attempt in range(1, self.attempts + 1):
            try:
                body, response = self.fetch(url, "rating", attempts=1)
                problem = review_rating.response_problem(response, url)
                if not problem:
                    soup = BeautifulSoup(body, "lxml")
                    self.events.emit("parsed", endpoint="rating", count=1)
                    problem = review_rating.product_problem({"review_product_ids": review_rating.review_product_ids(soup)}, url)
                if problem:
                    raise RequestFailure(problem)
                parsed = review_rating.parse_rating(soup)
                for field in ("average_rating", "rating_count"):
                    if parsed[field] is not None:
                        retained[field] = parsed[field]
                retained["rating_state"] = parsed["rating_state"]
                retained["rating_reason"] = parsed.get("rating_reason")
                if parsed["rating_state"] != "failed":
                    retained = parsed
                elif retained["average_rating"] is not None and retained["rating_count"] == 0:
                    # Match LDY's post-merge guard; partial responses remain failed.
                    retained["rating_count"] = None
                    retained["rating_reason"] = "merged_positive_average_without_ratings"
            except RequestFailure as exc:
                retained["rating_reason"] = str(exc)
            self.events.emit("rating", item=product_id, attempt=attempt, **retained)
            if retained["rating_state"] != "failed":
                break
            if attempt < self.attempts:
                time.sleep(min(attempt, 3))
        (self.rating_failures if retained["rating_state"] == "failed" else self.rating_cache)[product_id] = deepcopy(retained)
        return deepcopy(retained)


def comparison_names(soup, wanted):
    result = {}
    for link in soup.select('a[href]'):
        try:
            parts = urlsplit(link.get("href", ""))
        except ValueError:
            continue
        if parts.hostname not in (None, "www.otto.de") or not parts.path.startswith("/p/"):
            continue
        owner = link if link.get("data-variation-id") else link.find_parent(attrs={"data-variation-id": True})
        owner_id = str(owner.get("data-variation-id")) if owner else None
        linked = list(dict.fromkeys(parse_qs(parts.query).get("variationId", [])
                                        + parse_qs(parts.fragment).get("variationId", [])))
        if owner_id and linked and linked != [owner_id]:
            continue
        vid = owner_id or (linked[0] if len(linked) == 1 else None)
        if vid not in wanted:
            continue
        title_nodes = link.select('[itemprop="name"], h1, h2, h3, h4, [class*="title"], [class*="product-name"]')
        # Nested title spans must not duplicate the heading text.
        title_nodes = [n for n in title_nodes if not any(p in title_nodes for p in n.parents)]
        pieces = list(dict.fromkeys(text(n.get_text(" ", strip=True)) for n in title_nodes))
        if not pieces and link.find(["p", "ul", "table"]):
            continue
        title = text(" ".join(pieces)) if pieces else text(link.get_text(" ", strip=True))
        if title and not re.fullmatch(r"(?:zum|ansehen|details|produkt|merken|entfernen)(?:\s+produkt)?", title, re.I):
            # All pieces belong to this product link, never surrounding feature paragraphs.
            if vid not in result or len(title) > len(result[vid]):
                result[vid] = title
    return result


def minimal_tile(tile):
    price, sale, title = tile.get("price") or {}, tile.get("saleTags") or {}, tile.get("title") or {}
    name = text(title.get("shortened")) or text(tile.get("name"))
    brand = text(tile.get("brand"))
    if name and brand and not name.casefold().startswith(brand.casefold()):
        name = brand + " " + name
    infos = {i["label"]: i.get("value") for i in tile.get("topInfos") or []
             if isinstance(i, dict) and i.get("label") and
             (capacity_label(i["label"]) or i["label"] in CATEGORY_LABELS)}
    energies = tile.get("energyLabels") or []
    pdf_uri = energies[0].get("datasheetUri") if energies and isinstance(energies[0], dict) else None
    euro = lambda value: (text(value) if "€" in text(value) or "EUR" in text(value) else text(value) + " €") if text(value) else None
    return dict(retailer_sku_name=name or None, top_infos=infos, pdf_uri=pdf_uri,
                final_sku_price=euro(price.get("retailPrice")),
                original_sku_price=euro(price.get("suggestedRetailPrice") or price.get("comparativePrice")),
                savings=savings(sale.get("discount")))


_PDF_LOADING_TOKEN = r"(?:Frontlader|Toplader|Frontbeladung|Topbeladung|front[- ]loading|top[- ]loading)"
_PDF_LOADING_LABEL = re.compile(
    r"\s*(?:Bauart|Beladung|Beladungsart|Gerätetyp|Produkttyp|Typ|Form)\s*[:=]?\s*"
    + _PDF_LOADING_TOKEN + r"\b(?:\s+(?:und|oder)\s*" + _PDF_LOADING_TOKEN + r"\b)?", re.I)
_PDF_CAPACITY = re.compile(
    r"\b(?:Nennkapazit[äa]t|Rated capacity|Trockenkapazit[äa]t)"
    r"(?:\s+Baumwoll(?:w(?:ä|ae)sche|e))?(?:\s*\([a-z]\))?"
    r"\s*(?:(?:in\s+)?\(?kg\)?)?\s*[:=]?\s*"
    r"(?P<number>\d[\d.,]*(?:[ \t]+[\d.,]+|(?:[ \t]*kg\b)?[ \t]*"
    r"(?:[-–—~/]|\bbis\b|\bto\b)[ \t]*[\d.,]+)*)"
    r"(?:[ \t]*kg\b)?", re.I)


def explicit_pdf_loading_line(line):
    token = _PDF_LOADING_TOKEN
    heading = re.fullmatch(r"\s*(?:front|top)[- ]loaded\s+(?:TD|tumble dryer)\s*", line, re.I)
    if not heading and not re.search(r"\b" + token + r"\b", line, re.I):
        return False
    if re.search(r"\b(?:nicht|kein\w*|not|no|waschmaschine\w*|waschvollautomat\w*)\b|geeignet für|kompatibel|compatible", line, re.I):
        return False
    return bool(heading or DRYER.search(line)
                or _PDF_LOADING_LABEL.match(line)
                or re.fullmatch(r"\s*" + token + r"(?:\s+(?:und|oder)\s*" + token + r")?\s*", line, re.I))


def pdf_model_candidates(content):
    """Yield distinct labelled candidates in page order, including rejected ones."""
    labels = list(datasheet._MODEL_LABEL_RE.finditer(content))
    for index, label in enumerate(labels):
        end = labels[index + 1].start() if index + 1 < len(labels) else len(content)
        tail = content[label.end():end].lstrip(" :\t\r\n")
        raw = tail.splitlines()[0] if tail else ""
        raw = datasheet._MODEL_NEXT_FIELD_RE.split(raw, maxsplit=1)[0].strip(" :;,.|\t")
        raw = re.split(r"\b(?:Gewicht|Weight|Beladung|Trockenkapazit[äa]t|Farbe|Colou?r|"
                       r"Nennkapazit[äa]t|Füllmenge|Fassungsvermögen|Beladungsmenge|Ladevolumen|"
                       r"Drying capacity|Höhe|Height|Breite|Width|Tiefe|Depth|Energieverbrauch|Energy consumption)\b", raw,
                       maxsplit=1, flags=re.I)[0].strip()
        if raw:
            # Keep the whole labelled field, including mixed-case suffixes and
            # '&'. The shared tokenizer validates a model seed, not its suffix.
            value = re.sub(r"^\([a-z]\)\s*[:;]?\s*", "", raw)
            model = valid_sku(value) if not dimension_sku(raw) and datasheet._valid_model(value) else None
            yield raw, model, None if model else sku_rejection(raw)


def parse_pdf(body, *, need_sku, need_capacity, need_loading=False, progress=None):
    """Read only text for missing model/capacity/loading; no OCR, energy parsing or disk capture."""
    result = {}
    had_text = False
    needed = dict(sku=need_sku, capacity=need_capacity, loading_type=need_loading)
    if not any(needed.values()):
        return result
    started, stage = time.monotonic(), "open"
    def emit(event, **values):
        if progress:
            progress(event, seconds=round(time.monotonic()-started, 2), **values)
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(body)) as pdf:
            emit("pdf_opened")
            stage = "extract"
            for number, page in enumerate(pdf.pages, 1):
                emit("pdf_page", page=number, needed=[k for k, v in needed.items() if v and not result.get(k)])
                content = page.extract_text() or ""
                had_text = had_text or bool(content.strip())
                if need_sku and not result.get("sku"):
                    for raw, model, reason in pdf_model_candidates(content):
                        emit("pdf_sku_candidate", page=number, raw=raw[:500], normalized=model,
                             reason=reason, selected=model)
                        if model:
                            result.update(sku=model, sku_raw=raw[:500])
                            break
                if need_capacity and not result.get("capacity"):
                    for line in content.splitlines():
                        if re.search(r"wasch|gewicht|weight", line, re.I):
                            continue
                        for match in _PDF_CAPACITY.finditer(line):
                            raw = match["number"].rstrip(".,")
                            normalized, reason = capacity_candidate(raw, labelled=True)
                            if re.match(r"\s*(?:kwh|wh|kw|w|db)\b", line[match.end():], re.I):
                                normalized, reason = None, "non_capacity_unit"
                            emit("pdf_capacity_candidate", page=number, raw=match[0][:500],
                                 normalized=normalized, reason=reason)
                            if normalized:
                                result.update(capacity=normalized, capacity_raw=raw)
                                break
                        if result.get("capacity"):
                            break
                if need_loading and not result.get("loading_type"):
                    # Explicit labels only, never door instructions or generic front/top words.
                    lines = []
                    for line in content.splitlines():
                        if explicit_pdf_loading_line(line):
                            labelled = _PDF_LOADING_LABEL.match(line)
                            if labelled:
                                tail = line[labelled.end():]
                                next_field = re.search(r"(?:\s+|[,;]\s*)(?=[^\W\d_][\w-]*(?:\s*\([^)]{0,40}\))?\s*[:=])", tail)
                                line = line[:labelled.end() + next_field.start()] if next_field else line
                            lines.append(line.strip(" ,;"))
                    raw = text(" ".join(lines))
                    if raw:
                        normalized = loading(raw)
                        emit("pdf_loading_candidate", page=number, raw=raw[:500], normalized=normalized,
                             reason=None if normalized else "conflicting_loading_types")
                        result["loading_type"] = normalized
                        result["loading_type_raw"] = raw[:500]
                emit("pdf_progress", page=number, result=dict(result), confirmed=[k for k in needed if result.get(k)])
                if all(not needed or result.get(field) for field, needed in (
                        ("sku", need_sku), ("capacity", need_capacity), ("loading_type", need_loading))):
                    break
    except Exception as exc:
        # Never expose exception text or discard values from earlier pages.
        result.update(_error="pdf_" + stage + ":" + type(exc).__name__, _error_kind="extraction",
                      _retryable=not isinstance(exc, ImportError))
    missing = [field for field, needed in (("sku", need_sku), ("capacity", need_capacity),
                                          ("loading_type", need_loading)) if needed and not result.get(field)]
    if missing:
        result["_missing"] = missing
        if not result.get("_error"):
            result["_unavailable"] = "pdf_label_unconfirmed" if had_text else "pdf_no_text"
    return result
