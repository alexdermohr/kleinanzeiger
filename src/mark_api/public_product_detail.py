"""Verify a public product detail in a later shared-budget slot, not a second request.

The search history remains authoritative. Never notify from a search card alone.
Classic detail markup: #viewad-title, #viewad-price and the two explicit
.pvap-reserved-title flags. Other layouts are unknown, not available.
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from .bargain_hunter import DealInputError, _observation_instant, normalize_offer
from .bargain_radar import APPLICATION_ID, atomic_report, render_report
from .public_sacd import AD_PATH, MAX_PAGE_BYTES, NUMERIC_PRICE, USER_AGENT, _trusted_https_context


def _listing_id(url):
    if not isinstance(url, str):
        raise DealInputError('Keine eindeutige öffentliche Einzelanzeige')
    parsed = urlsplit(url)
    match = AD_PATH.fullmatch(parsed.path)
    if (parsed.scheme != "https" or parsed.netloc != "www.kleinanzeigen.de"
            or parsed.query or parsed.fragment or not match):
        raise DealInputError("Keine eindeutige öffentliche Einzelanzeige")
    return match[1]


def fetch_detail(url):
    uid = _listing_id(url)

    class SameListing(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if _listing_id(newurl) != uid:
                raise DealInputError("Einzelanzeige leitet auf eine andere ID um")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=_trusted_https_context()), SameListing)
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
    try:
        with opener.open(request, timeout=20) as response:
            if (_listing_id(response.url) != uid or response.status != 200
                    or response.headers.get_content_type() != "text/html"):
                raise DealInputError("Keine eindeutige Einzelanzeige HTML 200")
            raw = response.read(MAX_PAGE_BYTES + 1)
    except HTTPError as exc:
        if exc.code in (404, 410):
            return None
        raise DealInputError(f"Einzelanzeige HTTP {exc.code}; keine Umgehung oder Wiederholung") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise DealInputError("Einzelanzeige derzeit nicht erreichbar") from exc
    if not raw or len(raw) > MAX_PAGE_BYTES:
        raise DealInputError("Einzelanzeige leer oder zu groß")
    try:
        return raw.decode("utf-8")
    except UnicodeError as exc:
        raise DealInputError("Einzelanzeige ist kein lesbares UTF-8") from exc


class _Detail(HTMLParser):
    void = {"area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.counts = {"title": 0, "price": 0}
        self.closed = set()
        self.title = []
        self.price = []
        self.flags = []
        self.invalid = False

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        classes = set((attrs.get("class") or "").split())
        inherited = bool(self.stack and self.stack[-1][2])
        hidden = (inherited or tag in {"script", "style", "template", "noscript"}
                  or "hidden" in attrs or "inert" in attrs or "is-hidden" in classes
                  or attrs.get("aria-hidden") == "true"
                  or bool(re.search(r"(?:display:\s*none|visibility:\s*hidden)\b",
                                    attrs.get("style") or "", re.I)))
        roles = {entry[1] for entry in self.stack}
        role = {"viewad-title": "title", "viewad-price": "price"}.get(attrs.get("id"))
        flag = None
        if role:
            self.counts[role] += 1
            if hidden or role == "title" and tag != "h1":
                self.invalid = True
        if "pvap-reserved-title" in classes and "title" in roles:
            if tag != "span" or inherited or "flag" in roles:
                self.invalid = True
            role = "flag"
            # Positive evidence requires the provider's explicit hidden class.
            flag = [[], hidden, "is-hidden" in classes]
            self.flags.append(flag)
        if tag not in self.void:
            self.stack.append((tag, role, hidden, flag))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            t, role, _, _ = self.stack[i]
            if t == tag:
                if any(entry[1] for entry in self.stack[i + 1:]):
                    self.invalid = True
                if role:
                    self.closed.add(role)
                del self.stack[i:]
                return

    def handle_data(self, value):
        if not self.stack:
            return
        for _, role, _, flag in reversed(self.stack):
            if role == "flag":
                flag[0].append(value)
                return
        if self.stack[-1][2]:
            return
        roles = {entry[1] for entry in self.stack}
        if "title" in roles:
            self.title.append(value)
        if "price" in roles:
            self.price.append(value)


def parse_detail(page, event):
    """Fail closed on ambiguous, hidden, mismatched or unrecognized detail pages."""
    if page is None:
        return "unavailable"
    if not isinstance(page, str) or len(page) > MAX_PAGE_BYTES:
        return "unknown"
    parser = _Detail()
    try:
        parser.feed(page)
        parser.close()
    except (ValueError, AssertionError):
        return "unknown"
    if parser.invalid or parser.counts != {"title": 1, "price": 1} or not {"title", "price", "flag"} <= parser.closed:
        return "unknown"
    labels = []
    visible = []
    for parts, hidden, explicit in parser.flags:
        label = " ".join("".join(parts).split()).casefold().strip(" •·:")
        labels.append(label)
        if not hidden:
            visible.append(label)
        elif not explicit:
            return "unknown"
    if visible:
        if len(visible) != 1 or len(labels) != len(set(labels)):
            return "unknown"
        return {"reserviert": "reserved", "gelöscht": "deleted", "verkauft": "sold"}.get(visible[0], "unknown")
    if sorted(labels) != ["gelöscht", "reserviert"]:
        return "unknown"
    title = " ".join("".join(parser.title).split())
    price = NUMERIC_PRICE.fullmatch(" ".join("".join(parser.price).split()))
    if not price or not title or re.search(r"^(reserviert|gelöscht|verkauft)\b", title, re.I):
        return "unknown"
    amount = Decimal(price[1].replace(".", "") + ("." + price[2] if price[2] else ""))
    if title.casefold() != " ".join(event["title"].split()).casefold() or amount != Decimal(event["price_eur"]):
        return "changed"
    return "available"


def pending_detail(profile, config, targets):
    """Use only the last committed result from the existing per-profile database."""
    history = profile.parent / "history.sqlite"
    if not history.exists():
        return None
    with closing(sqlite3.connect(history.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        if db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
            raise DealInputError("Fremde Radar-Historie")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='radar_runs'").fetchone() is None:
            return None
        identity = db.execute('SELECT profile FROM radar_profile').fetchone()
        expected = json.dumps(['public-product', config['public_match'], config['model']])
        if identity != (expected,):
            raise DealInputError('Radar-Historie gehört nicht zum aktuellen Produktprofil')
        latest = db.execute("SELECT id,payload FROM radar_runs ORDER BY id DESC LIMIT 1").fetchone()
    if not latest or len(latest[1]) > 2_000_000:
        return None
    result = json.loads(latest[1])
    if not isinstance(result, dict) or result.get('model') != config['model']:
        raise DealInputError('Ungültiger Produkt-Radar-Lauf')
    queue = result.get("detail_pending", [])
    if not isinstance(queue, list) or len(queue) > 200:
        raise DealInputError("Ungültige Detailwarteschlange")
    now = datetime.now(timezone.utc)
    from .bargain_hunter import catalog_match, catalog_order
    catalog = config.get('public_match') == 'query' and any(k.startswith('model:') for k in targets)
    fresh = []
    candidates = {row['id']: row for row in result['known_candidates']}
    seen = set()
    for event in queue:
        if not isinstance(event, dict) or _listing_id(event.get("url", "")) != event.get("id"):
            raise DealInputError("Ungültige Einzelanzeigenbindung")
        offer = normalize_offer(event)
        candidate = candidates.get(offer.uid)
        if offer.uid in seen or not candidate or any(candidate.get(k) != event.get(k)
                for k in ('id', 'title', 'url', 'price_eur', 'observed_at')):
            raise DealInputError('Detailereignis passt nicht zur letzten Suchbeobachtung')
        seen.add(offer.uid)
        observed = _observation_instant(event.get('observed_at'))
        if catalog:
            key = catalog_match(offer.title, targets)
            if key is None or offer.price_eur > Decimal(targets[key]):
                continue
            event = dict(event, catalog_model=key)
            target = targets[key]
        else:
            if event.get('catalog_model'):
                continue
            target = targets.get('profile:MAX')
        if (target is not None and offer.price_eur > Decimal(target)
                and event['classification'] != 'auffällig günstig'):
            continue
        if observed and timedelta(0) <= now - observed <= timedelta(hours=6):
            fresh.append(dict(event, personal_price_target_eur=target,
                              personal_price_met=target is not None and offer.price_eur <= Decimal(target)))
    if not fresh:
        return None
    return latest, result, sorted(fresh, key=catalog_order) if catalog else fresh


def complete_detail(profile, pending, page, *, fetch_error=None):
    """Commit one checked candidate before any alert; no delivery retry."""
    latest, result, queue = pending
    event = queue[0]
    state = "unknown" if fetch_error else parse_detail(page, event)
    stamp = datetime.now(timezone.utc).isoformat()
    detail = {"id": event["id"], "status": state, "checked_at": stamp}
    if fetch_error:
        detail["error"] = fetch_error[:300]
    confirmed = state == "available"
    row = dict(event, availability=state, detail_checked_at=stamp)
    candidates = []
    for item in result["known_candidates"]:
        if item["id"] == event["id"]:
            if state in ("reserved", "deleted", "sold", "unavailable"):
                continue
            item = dict(item, availability=state, detail_checked_at=stamp,
                        notes=[*item["notes"], f"Einzelanzeige: {state}; geprüft {stamp}."])
        candidates.append(item)
    result.update(generated_at=stamp, detail_pending=queue[1:], detail_checked=detail,
                  verified_detail_events=int(confirmed), candidate_events=int(confirmed),
                  new=0, price_changes=0, hits=int(confirmed and event["classification"] == "auffällig günstig"),
                  personal_price_hits=int(confirmed and bool(event.get("personal_price_met"))),
                  offers=[row] if confirmed else [], known_candidates=candidates,
                  known_candidate_count=len(candidates),
                  public_search=dict(result["public_search"], phase="detail"))
    report = profile.parent / "bericht.html"
    body = render_report(result["model"], candidates, generated_at=stamp)
    summary = ("<p>Einzelanzeige geprüft: " + state + ". Nur bestätigte Verfügbarkeit löst einen Alarm aus. "
               "Alle anderen Einträge sind Suchbeobachtungen, keine Verfügbarkeitsgarantie.</p>")
    body = body.replace('<section class="info">', '<section class="info">' + summary, 1)
    history = profile.parent / "history.sqlite"
    with closing(sqlite3.connect(history, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT id,payload FROM radar_runs ORDER BY id DESC LIMIT 1").fetchone() != latest:
            raise DealInputError("Radar-Historie während Detailprüfung verändert")
        db.execute("INSERT INTO radar_runs(payload) VALUES (?)", (json.dumps(result, ensure_ascii=False),))
        atomic_report(profile.parent / "bericht.json", json.dumps(result, ensure_ascii=False, indent=2))
        atomic_report(report, body)
    if confirmed:
        executable = shutil.which("notify-send")
        if executable:
            try:
                subprocess.run([executable, "--", "Kleinanzeiger",
                    f"{event['title']} · {event['price_eur']} EUR · Einzelanzeige geprüft {stamp}. {event['url']}"],
                    check=True, timeout=10, capture_output=True)
            except (OSError, subprocess.SubprocessError):
                pass
    return result
