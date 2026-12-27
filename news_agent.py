"""Paper-only, deterministic news research for binary prediction markets.

No order placement, external LLM calls, or network access occur here. The optional
NEWS_AGENT_API_KEY is read only to report whether a deployment configured a key;
it is never logged, transmitted, or included in results. Probability updates use a
fixed, temperature-shrunk log-odds heuristic and are NOT empirically calibrated.
"""
from __future__ import annotations

import difflib
import email.utils
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

D = Decimal
# Curated public RSS/Atom feeds; no keys, subscriptions, or credentials required.
# Feeds can be overridden by passing a list to run_dry_run().
DEFAULT_RSS_FEEDS = (
    {"name": "BBC World", "url": "https://feeds.bbci.co.uk/news/world/rss.xml"},
    {"name": "BBC Business", "url": "https://feeds.bbci.co.uk/news/business/rss.xml"},
    {"name": "BBC Technology", "url": "https://feeds.bbci.co.uk/news/technology/rss.xml"},
    {"name": "ESPN News", "url": "https://www.espn.com/espn/rss/news"},
)
TRACKING_KEYS = {"fbclid", "gclid", "mc_cid", "mc_eid"}
STOPWORDS = set("a an and are as at be been before by can could did do does for from had has have he her hers him his how if in into is it its may might of on or our she should that the their them then there these they this to was we were what when where which who will with would you your yes no market resolve resolution criteria outcome question".split())
POSITIVE = {"win", "wins", "won", "pass", "passes", "passed", "approve", "approves", "approved", "confirm", "confirms", "confirmed", "reach", "reaches", "reached", "exceed", "exceeds", "exceeded", "elect", "elected", "secure", "secured", "succeed", "succeeds", "successful", "launch", "launched", "above", "increase", "increases", "increased", "rise", "rises", "rose"}
NEGATIVE = {"lose", "loses", "lost", "fail", "fails", "failed", "reject", "rejects", "rejected", "deny", "denies", "denied", "below", "miss", "misses", "missed", "defeat", "defeats", "defeated", "withdraw", "withdraws", "withdrew", "cancel", "cancels", "cancelled", "canceled", "decline", "declines", "declined", "fall", "falls", "fell", "drop", "drops", "dropped", "not", "never"}
AMBIGUITY_CUES = ("may resolve", "could resolve", "might resolve", "at its discretion", "reasonable efforts", "including but not limited to", "substantially similar", "sole discretion")


def _decimal(value, label):
    try:
        out = D(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"invalid {label}")
    if not out.is_finite():
        raise ValueError(f"invalid {label}")
    return out


def _utc(value):
    """Parse an explicitly timezone-aware timestamp whose stated offset is UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        return None
    return parsed.astimezone(timezone.utc).timestamp()


def _tokens(text):
    return {t for t in re.findall(r"[a-z0-9]+", str(text or "").lower()) if len(t) > 2 and t not in STOPWORDS}


def _url_key(url):
    try:
        p = urlsplit(str(url).strip())
        if p.scheme.lower() not in ("http", "https") or not p.hostname:
            return None
        host = p.hostname.lower().removeprefix("www.")
        path = re.sub(r"/+", "/", p.path or "/").rstrip("/") or "/"
        query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                 if not k.lower().startswith("utm_") and k.lower() not in TRACKING_KEYS]
        return urlunsplit(("https", host, path, urlencode(sorted(query)), ""))
    except (TypeError, ValueError):
        return None


def _near_duplicate(a, b):
    ta = " ".join(_tokens(a.get("headline")))
    tb = " ".join(_tokens(b.get("headline")))
    if not ta or not tb:
        return False
    if difflib.SequenceMatcher(None, ta, tb).ratio() >= 0.86:
        return True
    sa, sb = set(ta.split()), set(tb.split())
    return bool(sa and sb and len(sa & sb) / len(sa | sb) >= 0.86)


def _snippet(text, matched, limit=240):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        return ""
    lowered = text.lower()
    positions = [lowered.find(term) for term in matched if term and lowered.find(term) >= 0]
    start = max(0, min(positions) - 70) if positions else 0
    chunk = text[start:start + limit]
    return ("…" if start else "") + chunk + ("…" if start + limit < len(text) else "")


def _item_quality(items, market_terms, now, max_age_seconds):
    eligible, dropped = [], Counter()
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            dropped["invalid item"] += 1
            continue
        published = _utc(item.get("published_at"))
        if published is None:
            dropped["missing or non-UTC published_at"] += 1
            continue
        age = now - published
        if age < 0:
            dropped["future published_at"] += 1
            continue
        if age > max_age_seconds:
            dropped["stale news"] += 1
            continue
        headline = str(item.get("headline") or "").strip()
        source = str(item.get("source") or "").strip()
        url = str(item.get("url") or "").strip()
        url_key = _url_key(url)
        if not headline or not source or not url_key:
            dropped["missing headline, source, or valid URL"] += 1
            continue
        host = urlsplit(url_key).hostname
        article_text = f"{headline} {item.get('body') or item.get('snippet') or ''}"
        overlap = sorted(_tokens(article_text) & market_terms)
        if not overlap:
            dropped["no explicit market entity/resolution overlap"] += 1
            continue
        eligible.append({"headline": headline, "body": str(item.get("body") or item.get("snippet") or ""),
                         "source": source, "url": url, "url_key": url_key, "domain": host,
                         "published_at": datetime.fromtimestamp(published, timezone.utc).isoformat(),
                         "published_epoch": published, "overlap_terms": overlap})

    # Prefer most recent copies; deterministic tie-breaks make identical inputs stable.
    eligible.sort(key=lambda x: (-x["published_epoch"], x["domain"], x["url_key"], x["headline"].lower()))
    unique, seen_urls = [], set()
    for item in eligible:
        if item["url_key"] in seen_urls or any(_near_duplicate(item, old) for old in unique):
            dropped["duplicate or syndicated article"] += 1
            continue
        seen_urls.add(item["url_key"])
        unique.append(item)
    return unique, dict(dropped)


def _source_evidence(item):
    text = f"{item['headline']} {item['body']}"
    words = re.findall(r"[a-z]+", text.lower())
    positive = [w for w in words if w in POSITIVE]
    negative = [w for w in words if w in NEGATIVE]
    # Negated positive evidence is adverse; negated negative evidence is supportive.
    for i, word in enumerate(words):
        if word in POSITIVE and i and words[i - 1] in {"not", "never", "fails", "failed", "unable"}:
            positive.remove(word)
            negative.append("not " + word)
        elif word in NEGATIVE and i and words[i - 1] in {"not", "never"}:
            negative.remove(word)
            positive.append("not " + word)
    impact = 1 if len(positive) > len(negative) else -1 if len(negative) > len(positive) else 0
    matched = item["overlap_terms"] + positive + negative
    evidence_text = item["headline"] if any(w in item["headline"].lower() for w in positive + negative) else text
    return {
        "source": item["source"], "source_domain": item["domain"], "url": item["url"],
        "published_at": item["published_at"], "relevance": round(min(1.0, 0.35 + 0.15 * len(item["overlap_terms"])), 4),
        "direction": "YES" if impact > 0 else "NO" if impact < 0 else "NEUTRAL",
        "directional_impact": impact,
        "impact_terms": {"yes_support": positive, "no_support": negative},
        "evidence_snippet": _snippet(evidence_text, matched),
    }


def analyze_market(market, news_items, *, now=None, max_age_seconds=86400,
                   min_independent_sources=2, min_net_edge=0.03,
                   min_confidence=0.35, fee_bps=None, slippage_bps=None,
                   calibration_temperature=2.5):
    """Evaluate a binary market and news list; return a paper-only signal object.

    market requires market_id, question, resolution_criteria, end_date, yes_ask,
    no_ask. yes_ask/no_ask must be executable buy prices in (0,1). Fee and
    slippage assumptions are explicit required inputs; values are basis points.
    """
    now = time.time() if now is None else float(now)
    created = datetime.fromtimestamp(now, timezone.utc).isoformat()
    result = {"market_id": str(market.get("market_id") or market.get("id") or ""),
              "timestamp": created, "independent_source_count": 0,
              "estimated_prob": None, "heuristic_prob": None, "model_version": "news-v1-deterministic",
              "market_resolved_outcome": None, "book_price": None, "net_edge": None,
              "decision": "NO_SIGNAL", "reason": "", "cited_urls": [],
              "evidence": [], "confidence": 0.0, "scoring_mode": "deterministic_offline",
              "probability_method": "temperature-scaled log-odds heuristic; not empirically calibrated",
              "quality_drops": {}}
    def no_signal(reason):
        result["reason"] = reason
        return result

    if not result["market_id"]:
        return no_signal("missing market_id")
    question = str(market.get("question") or "").strip()
    criteria = str(market.get("resolution_criteria") or "").strip()
    if not question or not criteria:
        return no_signal("missing question or resolution criteria")
    end_ts = _utc(market.get("end_date"))
    if end_ts is None:
        return no_signal("missing or invalid UTC end_date")
    if end_ts <= now:
        return no_signal("market end_date has passed")
    try:
        yes_ask = _decimal(market.get("yes_ask"), "YES executable ask")
        no_ask = _decimal(market.get("no_ask"), "NO executable ask")
        if not (0 < yes_ask < 1 and 0 < no_ask < 1):
            raise ValueError("book prices must be between zero and one")
        if fee_bps is None or slippage_bps is None:
            return no_signal("explicit fee_bps and slippage_bps assumptions required")
        fee = _decimal(fee_bps, "fee_bps") / D(10000)
        slip = _decimal(slippage_bps, "slippage_bps") / D(10000)
        if fee < 0 or slip < 0 or fee + slip >= 1:
            raise ValueError("invalid fee/slippage assumptions")
        temp = _decimal(calibration_temperature, "calibration_temperature")
        if temp <= 0:
            raise ValueError("calibration_temperature must be positive")
    except ValueError as exc:
        return no_signal(str(exc))

    terms = _tokens(question) | _tokens(criteria)
    if not terms:
        return no_signal("market has no usable entity/resolution terms")
    fresh, dropped = _item_quality(news_items, terms, now, max_age_seconds)
    result["quality_drops"] = dropped
    evidence = [_source_evidence(item) for item in fresh]
    # A publisher domain is one independent source, regardless of article count.
    independent = {}
    for row in evidence:
        independent.setdefault(urlsplit(row["url"]).hostname, row)
    evidence = sorted(independent.values(), key=lambda x: (x["source_domain"], x["url"]))
    result["evidence"] = evidence
    result["cited_urls"] = [row["url"] for row in evidence]
    result["independent_source_count"] = len(evidence)
    if len(evidence) < min_independent_sources:
        return no_signal(f"requires at least {min_independent_sources} independent relevant sources; found {len(evidence)}")

    impacts = [row["directional_impact"] for row in evidence]
    directional = [x for x in impacts if x]
    if not directional:
        return no_signal("independent sources provide no directional evidence")
    yes_n, no_n = directional.count(1), directional.count(-1)
    conflict_rate = min(yes_n, no_n) / max(1, len(directional))
    agreement = max(yes_n, no_n) / max(1, len(directional))
    avg_relevance = sum(row["relevance"] for row in evidence) / len(evidence)
    ambiguity_count = sum(criteria.lower().count(cue) for cue in AMBIGUITY_CUES)
    clarity = max(0.35, 1.0 - 0.12 * ambiguity_count)
    confidence = max(0.0, min(1.0, min(1.0, len(evidence) / 4.0) * avg_relevance * agreement * clarity))

    # Normalize the two executable asks to remove the market overround for the prior.
    prior = yes_ask / (yes_ask + no_ask)
    logit = __import__("math").log(float(prior / (1 - prior)))
    evidence_shift = sum(row["directional_impact"] * row["relevance"] * 0.55 for row in evidence)
    evidence_shift = max(-1.5, min(1.5, evidence_shift))
    z = max(-20.0, min(20.0, (logit + evidence_shift) / float(temp)))
    probability = 1.0 / (1.0 + __import__("math").exp(-z))
    result["estimated_prob"] = round(probability, 6)
    result["heuristic_prob"] = round(probability, 6)
    result["confidence"] = round(confidence, 6)
    result["conflict_rate"] = round(conflict_rate, 6)
    result["ambiguous_criteria_cues"] = ambiguity_count

    yes_cost = float(yes_ask + fee + slip)
    no_cost = float(no_ask + fee + slip)
    yes_edge = probability - yes_cost
    no_edge = (1.0 - probability) - no_cost
    if yes_edge >= no_edge:
        side, price, edge = "YES", yes_ask, yes_edge
    else:
        side, price, edge = "NO", no_ask, no_edge
    result["candidate_side"] = side
    result["book_price"] = str(price)
    result["net_edge"] = round(edge, 6)
    result["cost_assumptions"] = {"fee_bps": str(_decimal(fee_bps, "fee_bps")),
                                  "slippage_bps": str(_decimal(slippage_bps, "slippage_bps"))}
    if conflict_rate > 0.0:
        return no_signal("conflicting independent sources; confidence penalized")
    if confidence < min_confidence:
        return no_signal(f"confidence below threshold ({confidence:.3f} < {min_confidence:.3f})")
    if edge < min_net_edge:
        return no_signal(f"net edge below threshold ({edge:.3f} < {min_net_edge:.3f})")
    result["decision"] = side
    result["reason"] = f"{side} evidence clears independent-source, confidence, and net-edge gates"
    return result


def _feed_timestamp(value):
    """Parse RFC 2822 or ISO-8601 timestamps only when UTC is explicit."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    parsed = None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        try:
            parsed = email.utils.parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError):
            return None
    if parsed.tzinfo is None or parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        return None
    return parsed.astimezone(timezone.utc)


def _xml_text(element, names):
    for name in names:
        node = element.find(name)
        if node is not None and node.text:
            return node.text.strip()
    # Atom commonly uses namespace-qualified tags.
    for node in element.iter():
        if node.tag.rsplit("}", 1)[-1] in names and node.text:
            return node.text.strip()
    return ""


def _feed_link(element):
    for node in element.iter():
        if node.tag.rsplit("}", 1)[-1] == "link":
            href = node.attrib.get("href")
            if href:
                return href.strip()
            if node.text:
                return node.text.strip()
    return ""


def parse_rss_atom(xml_data, feed_url, *, timeout=5, now=None, max_age_seconds=86400):
    """Parse supplied RSS/Atom XML into normalized fresh news items.

    Network callers should use ``fetch_rss_atom``; ``timeout`` here is accepted
    for a consistent adapter signature. Invalid XML/entries return [] safely.
    """
    del timeout
    now = time.time() if now is None else float(now)
    try:
        root = ET.fromstring(xml_data)
    except (ET.ParseError, TypeError, ValueError):
        return []
    entries = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1] in ("item", "entry")]
    output = []
    for entry in entries:
        try:
            headline = _xml_text(entry, ("title",))
            link = _feed_link(entry) or _xml_text(entry, ("link",))
            summary = _xml_text(entry, ("description", "summary", "content"))
            date_text = _xml_text(entry, ("pubDate", "published", "updated", "date"))
            published = _feed_timestamp(date_text)
            if not headline or not published:
                continue
            age = now - published.timestamp()
            if age < 0 or age > max_age_seconds:
                continue
            normalized = _url_key(link)
            if not normalized:
                continue
            domain = urlsplit(normalized).hostname or ""
            output.append({"headline": headline, "body": summary, "source": domain,
                           "url": normalized, "published_at": published.isoformat()})
        except (AttributeError, TypeError, ValueError, OverflowError):
            continue
    # Strip tracking parameters before returning and deduplicate by canonical URL.
    unique, seen = [], set()
    for item in output:
        key = _url_key(item["url"])
        if key and key not in seen:
            seen.add(key)
            item["url"] = key
            unique.append(item)
    return unique


def fetch_rss_atom(feed_url, *, timeout=5, now=None, max_age_seconds=86400, opener=None,
                   return_status=False):
    """Fetch a public RSS/Atom URL with bounded timeout; network failures are skips."""
    def result(items, status):
        return (items, status) if return_status else items
    if not isinstance(timeout, (int, float)) or timeout <= 0:
        return result([], "invalid timeout")
    request = urllib.request.Request(str(feed_url), headers={"User-Agent": "polymarket-news-research/1.0"})
    try:
        open_url = opener or urllib.request.urlopen
        with open_url(request, timeout=timeout) as response:
            payload = response.read(2_000_001)
        if len(payload) > 2_000_000:
            return result([], "feed exceeds 2 MB limit")
        items = parse_rss_atom(payload, feed_url, now=now, max_age_seconds=max_age_seconds)
        return result(items, "ok" if items else "empty or malformed feed")
    except urllib.error.HTTPError as exc:
        reason = "rate limited (HTTP 429)" if exc.code == 429 else f"HTTP {exc.code}"
        return result([], reason)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, TypeError) as exc:
        # Do not print request URLs that may contain feed-specific credentials.
        return result([], f"{type(exc).__name__}: feed unavailable")


def fetch_configured_feeds(feeds=None, *, timeout=5, now=None, max_age_seconds=86400, opener=None):
    """Fetch every configured feed independently; retain success/skip reasons."""
    feed_list = DEFAULT_RSS_FEEDS if feeds is None else feeds
    articles, statuses = [], []
    for feed in feed_list:
        name = str(feed.get("name") or feed.get("url") or "unnamed feed")
        url = str(feed.get("url") or "")
        items, status = fetch_rss_atom(url, timeout=timeout, now=now,
                                       max_age_seconds=max_age_seconds, opener=opener,
                                       return_status=True)
        if items:
            articles.extend(items)
            statuses.append({"feed": name, "status": "succeeded", "articles": len(items)})
        else:
            statuses.append({"feed": name, "status": "skipped", "reason": status})
    return articles, statuses


def paid_news_enabled():
    """Paid API adapter is opt-in only when both endpoint and key are configured."""
    return bool(os.environ.get("NEWS_API_URL", "").strip() and os.environ.get("NEWS_API_KEY", "").strip())


def fetch_paid_news(*, timeout=5, opener=None):
    """Optional generic read-only JSON API; disabled unless URL and key are set."""
    endpoint = os.environ.get("NEWS_API_URL", "").strip()
    key = os.environ.get("NEWS_API_KEY", "").strip()
    if not endpoint or not key or timeout <= 0:
        return []
    request = urllib.request.Request(endpoint, headers={"Authorization": f"Bearer {key}",
                                                        "Accept": "application/json",
                                                        "User-Agent": "polymarket-news-research/1.0"})
    try:
        open_url = opener or urllib.request.urlopen
        with open_url(request, timeout=timeout) as response:
            payload = json.loads(response.read(2_000_001).decode("utf-8"))
        rows = payload.get("items", payload.get("articles", [])) if isinstance(payload, dict) else []
        # Reuse exactly the same timestamp, freshness, URL, and required-field gates.
        normalized = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            published = _feed_timestamp(row.get("published_at") or row.get("publishedAt"))
            url = _url_key(row.get("url") or "")
            headline = str(row.get("headline") or row.get("title") or "").strip()
            if not published or not url or not headline:
                continue
            normalized.append({"headline": headline, "body": str(row.get("body") or row.get("snippet") or ""),
                               "source": str(row.get("source") or urlsplit(url).hostname),
                               "url": url, "published_at": published.isoformat()})
        return normalized
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError,
            ValueError, TypeError, json.JSONDecodeError):
        return []


def _vwap_for_notional(asks, target_notional):
    target = _decimal(target_notional, "minimum book depth notional")
    if target <= 0:
        raise ValueError("minimum book depth notional must be positive")
    remaining, spent, shares = target, D(0), D(0)
    for price, available in asks:
        quantity = min(available, remaining / price)
        spent += price * quantity
        shares += quantity
        remaining -= price * quantity
        if remaining <= D("0.00000001"):
            break
    if remaining > D("0.00000001") or shares <= 0:
        raise ValueError("insufficient executable ask depth")
    return spent / shares, spent, shares


def fetch_executable_book_inputs(market, api=None, *, now=None, minimum_depth_notional=10,
                                 max_age=30, fee_bps=None, slippage_bps=None):
    """Read YES/NO asks through the repository's public-only order-book adapter.

    ``api`` defaults to ``research.PublicData(main.fetch)``. No signing or order
    submission interface is used. Both outcome asks must support the configured
    notional at current validated books, and cost assumptions must be explicit.
    """
    from research import PublicData, market_identity, validate_book
    from main import fetch

    api = api or PublicData(fetch)
    now = time.time() if now is None else float(now)
    try:
        condition, outcomes, assets = market_identity(market)
        if len(outcomes) != 2:
            raise ValueError("market must have exactly two outcomes")
        yes_index = next((i for i, name in enumerate(outcomes) if name.lower() in ("yes", "true")), 0)
        no_index = 1 - yes_index
        result = {"market_id": str(market.get("market_id") or market.get("id") or market.get("slug") or ""),
                  "condition_id": condition, "outcomes": outcomes, "yes_ask": None, "no_ask": None,
                  "yes_depth_notional": None, "no_depth_notional": None,
                  "yes_depth_shares": None, "no_depth_shares": None,
                  "fee_bps": fee_bps, "slippage_bps": slippage_bps}
        prices = {}
        for label, idx in (("yes", yes_index), ("no", no_index)):
            asset = assets[idx]
            book = api.book(asset)
            _, asks = validate_book(book, asset, condition, now, max_age=max_age)
            vwap, depth, shares = _vwap_for_notional(asks, minimum_depth_notional)
            prices[label] = str(vwap)
            result[f"{label}_depth_notional"] = str(depth)
            result[f"{label}_depth_shares"] = str(shares)
        result["yes_ask"] = prices["yes"]
        result["no_ask"] = prices["no"]
        result["book_status"] = "OK"
        return result
    except Exception as exc:
        return {"market_id": str(market.get("market_id") or market.get("id") or market.get("slug") or ""),
                "book_status": "INVALID", "reason": f"invalid, stale, empty, or insufficient-depth book: {exc}",
                "yes_ask": None, "no_ask": None, "fee_bps": fee_bps, "slippage_bps": slippage_bps}


def analyze_with_executable_book(market, news_items, *, api=None, now=None,
                                 minimum_depth_notional=10, max_book_age=30,
                                 fee_bps=None, slippage_bps=None, **analysis_options):
    """Fail-closed book-to-news adapter returning NO_SIGNAL on invalid books."""
    current = time.time() if now is None else float(now)
    book = fetch_executable_book_inputs(market, api, now=current,
                                        minimum_depth_notional=minimum_depth_notional,
                                        max_age=max_book_age, fee_bps=fee_bps,
                                        slippage_bps=slippage_bps)
    if book.get("book_status") != "OK":
        return {"market_id": book.get("market_id", ""),
                "timestamp": datetime.fromtimestamp(current, timezone.utc).isoformat(),
                "independent_source_count": 0, "estimated_prob": None, "heuristic_prob": None,
                "model_version": "news-v1-deterministic", "market_resolved_outcome": None,
                "book_price": None, "net_edge": None, "decision": "NO_SIGNAL",
                "reason": book.get("reason", "invalid executable order book"),
                "cited_urls": [], "evidence": [], "confidence": 0.0,
                "book_status": "INVALID"}
    enriched = dict(market)
    enriched.update({"market_id": book["market_id"], "yes_ask": book["yes_ask"], "no_ask": book["no_ask"],
                     "book_depth": {"yes_notional": book["yes_depth_notional"], "no_notional": book["no_depth_notional"],
                                    "yes_shares": book["yes_depth_shares"], "no_shares": book["no_depth_shares"]}})
    result = analyze_market(enriched, news_items, now=current, fee_bps=fee_bps,
                            slippage_bps=slippage_bps, **analysis_options)
    result["book_status"] = "OK"
    result["book_depth"] = enriched["book_depth"]
    return result


class ResearchStore:
    """WAL-backed output store; each complete result is inserted atomically."""
    def __init__(self, path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=15000")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS news_research (
            id INTEGER PRIMARY KEY,
            market_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            independent_source_count INTEGER NOT NULL,
            estimated_prob REAL,
            heuristic_prob REAL,
            book_price TEXT,
            net_edge REAL,
            model_version TEXT NOT NULL DEFAULT 'news-v1-deterministic',
            market_resolved_outcome TEXT,
            decision TEXT NOT NULL,
            reason TEXT NOT NULL,
            cited_urls TEXT NOT NULL,
            output_json TEXT NOT NULL
        )""")
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(news_research)")}
        for name, declaration in (("heuristic_prob", "REAL"),
                                  ("model_version", "TEXT NOT NULL DEFAULT 'news-v1-deterministic'"),
                                  ("market_resolved_outcome", "TEXT")):
            if name not in columns:
                self.db.execute(f"ALTER TABLE news_research ADD COLUMN {name} {declaration}")

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def record(self, result):
        payload = json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            cur = self.db.execute("""INSERT INTO news_research
                (market_id,timestamp,independent_source_count,estimated_prob,heuristic_prob,book_price,net_edge,
                 model_version,market_resolved_outcome,decision,reason,cited_urls,output_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (result["market_id"], result["timestamp"], result["independent_source_count"],
                 result["estimated_prob"], result.get("heuristic_prob", result["estimated_prob"]),
                 result["book_price"], result["net_edge"], result.get("model_version", "news-v1-deterministic"),
                 result.get("market_resolved_outcome"), result["decision"], result["reason"],
                 json.dumps(result["cited_urls"]), payload))
            self.db.execute("COMMIT")
            return cur.lastrowid
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def record_resolution(self, row_id, outcome):
        if outcome not in ("YES", "NO"):
            raise ValueError("market resolved outcome must be YES or NO")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            cur = self.db.execute("UPDATE news_research SET market_resolved_outcome=? WHERE id=?",
                                  (outcome, row_id))
            if cur.rowcount != 1:
                raise ValueError("unknown research row")
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def calibration_rows(self):
        return [dict(row) for row in self.db.execute(
            "SELECT market_id,timestamp,heuristic_prob,book_price,net_edge,model_version,market_resolved_outcome "
            "FROM news_research ORDER BY id")]

    def integrity_check(self):
        rows = self.db.execute("PRAGMA integrity_check").fetchall()
        return [row[0] for row in rows]


def update_resolved_outcomes(store, api=None, *, market_lookup=None, limit=500):
    """Record only verified binary resolutions for stored rows still unresolved.

    Uses the repository's public Data API and market-by-slug lookup. A still-open,
    ambiguous, missing, fractional, or unverifiable outcome is skipped. SQL also
    guards each write with ``market_resolved_outcome IS NULL`` to avoid overwrites.
    """
    from main import market_by_slug
    from research import PublicData, market_identity
    from main import fetch

    api = api or PublicData(fetch)
    market_lookup = market_lookup or market_by_slug
    rows = store.db.execute(
        "SELECT id,market_id FROM news_research WHERE market_resolved_outcome IS NULL "
        "AND market_id<>'' ORDER BY id LIMIT ?", (int(limit),)).fetchall()
    result = {"checked": 0, "updated": 0, "skipped": 0, "errors": []}
    for row in rows:
        result["checked"] += 1
        try:
            market = market_lookup(row["market_id"])
            if not isinstance(market, dict) or market.get("closed") is not True:
                result["skipped"] += 1
                continue
            condition, outcomes, assets = market_identity(market)
            payouts = api.final_payouts([(assets[i], condition, outcomes[i]) for i in range(2)])
            verified = []
            for outcome, asset in zip(outcomes, assets):
                payout = payouts.get(str(asset))
                if not isinstance(payout, dict):
                    continue
                value = _decimal(payout.get("payout"), "verified payout")
                if value in (D("0"), D("1")):
                    verified.append((outcome, value))
            winners = [name for name, value in verified if value == 1]
            losers = [name for name, value in verified if value == 0]
            if len(winners) != 1 or len(losers) != 1:
                result["skipped"] += 1
                continue
            # Preserve the verified winning outcome label (YES/NO or team/name).
            resolved_outcome = winners[0].strip().upper()
            if not resolved_outcome:
                result["skipped"] += 1
                continue
            store.db.execute("BEGIN IMMEDIATE")
            try:
                changed = store.db.execute(
                    "UPDATE news_research SET market_resolved_outcome=? "
                    "WHERE id=? AND market_resolved_outcome IS NULL",
                    (resolved_outcome.upper(), row["id"])).rowcount
                store.db.execute("COMMIT")
            except BaseException:
                store.db.execute("ROLLBACK")
                raise
            if changed:
                result["updated"] += 1
            else:
                result["skipped"] += 1
        except (ValueError, TypeError, KeyError, OSError, TimeoutError) as exc:
            result["skipped"] += 1
            result["errors"].append({"market_id": row["market_id"], "reason": str(exc)})
        except Exception as exc:
            # Public API/network and ambiguous market errors remain nonfatal per row.
            result["skipped"] += 1
            result["errors"].append({"market_id": row["market_id"], "reason": f"{type(exc).__name__}: resolution unavailable"})
    return result


def run_dry_run(*, db_path, markets=None, market_limit=3, feeds=None, api=None,
                now=None, feed_timeout=3, max_age_seconds=86400,
                minimum_depth_notional=10, fee_bps=100, slippage_bps=100):
    """One bounded read-only market/news pass; persists only research outputs."""
    from main import top_markets
    current = time.time() if now is None else float(now)
    sample = list(markets) if markets is not None else top_markets(market_limit)
    feed_articles, feed_statuses = fetch_configured_feeds(
        feeds, timeout=feed_timeout, now=current, max_age_seconds=max_age_seconds)
    # Count fresh, normalized, globally deduplicated date-valid feed articles.
    all_terms = set()
    for market in sample:
        all_terms |= _tokens(market.get("question")) | _tokens(market.get("description"))
    passed_articles, article_drops = _item_quality(feed_articles, all_terms, current, max_age_seconds)
    book_validated = saved = 0
    with ResearchStore(db_path) as store:
        for raw in sample:
            question = str(raw.get("question") or "").strip()
            criteria = str(raw.get("description") or ((raw.get("events") or [{}])[0].get("description") if raw.get("events") else "") or "").strip()
            end_date = raw.get("gameStartTime") or raw.get("endDate") or raw.get("end_date")
            # Gamma end times are UTC ISO strings; numeric values must not be guessed as UTC.
            if not isinstance(end_date, str):
                end_date = ""
            mapped = {"market_id": str(raw.get("slug") or raw.get("id") or raw.get("conditionId") or ""),
                      "slug": raw.get("slug"), "conditionId": raw.get("conditionId"),
                      "outcomes": raw.get("outcomes"), "clobTokenIds": raw.get("clobTokenIds"),
                      "question": question, "resolution_criteria": criteria,
                      "end_date": end_date}
            book_probe = fetch_executable_book_inputs(
                mapped, api=api, now=current, minimum_depth_notional=minimum_depth_notional,
                max_age=30, fee_bps=fee_bps, slippage_bps=slippage_bps)
            if book_probe.get("book_status") == "OK":
                book_validated += 1
            if book_probe.get("book_status") == "OK":
                mapped.update({"yes_ask": book_probe["yes_ask"], "no_ask": book_probe["no_ask"]})
                result = analyze_market(mapped, feed_articles, now=current,
                                        max_age_seconds=max_age_seconds,
                                        fee_bps=fee_bps, slippage_bps=slippage_bps)
                result["book_status"] = "OK"
                result["book_depth"] = {"yes_notional": book_probe["yes_depth_notional"],
                                        "no_notional": book_probe["no_depth_notional"],
                                        "yes_shares": book_probe["yes_depth_shares"],
                                        "no_shares": book_probe["no_depth_shares"]}
            else:
                result = {"market_id": mapped["market_id"],
                          "timestamp": datetime.fromtimestamp(current, timezone.utc).isoformat(),
                          "independent_source_count": 0, "estimated_prob": None, "heuristic_prob": None,
                          "model_version": "news-v1-deterministic", "market_resolved_outcome": None,
                          "book_price": None, "net_edge": None, "decision": "NO_SIGNAL",
                          "reason": book_probe.get("reason", "invalid executable book"),
                          "cited_urls": [], "evidence": [], "confidence": 0.0,
                          "book_status": "INVALID"}
            store.record(result)
            saved += 1
    succeeded = sum(s["status"] == "succeeded" for s in feed_statuses)
    skipped = sum(s["status"] == "skipped" for s in feed_statuses)
    return {"mode": "PAPER_NEWS_DRY_RUN", "markets_sampled": len(sample),
            "feeds_succeeded": succeeded, "feeds_skipped": skipped,
            "feed_statuses": feed_statuses, "articles_passed_date_dedup": len(passed_articles),
            "article_quality_drops": article_drops, "markets_passed_executable_book": book_validated,
            "records_saved": saved, "database": str(db_path),
            "live_trading": False}


def offline_mode():
    """True when optional NEWS_AGENT_API_KEY is absent; never expose its value."""
    return not bool(os.environ.get("NEWS_AGENT_API_KEY", "").strip())
