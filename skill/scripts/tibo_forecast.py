#!/usr/bin/env python3
"""Aggregate public Codex reset forecasts without third-party dependencies."""

import argparse
import datetime as dt
import email.utils
import fcntl
import json
import math
import os
import queue
import re
import ssl
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo


UTC = dt.timezone.utc
BERLIN = ZoneInfo("Europe/Berlin")
MAX_BYTES = 5 * 1024 * 1024
USER_AGENT = "tibo-forecast/1.0"
KEYWORDS = ("reset", "quota", "limit", "refill", "100%", "banked", "propagat", "every single day")
SOURCES = {
    "codex-reset": ("A", "https://codex-reset.com/api/forecast", "json"),
    "tiboreset": ("A", "https://tiboreset.com/api/forecast", "json"),
    "tibo-feed": ("A", "https://tiboreset.com/feed.xml", "xml"),
    "codex-resets": ("B", "https://codex-resets.com/api/v1/status", "json"),
    "codex-resets-history": ("B", "https://codex-resets.com/api/v1/resets", "json"),
    "quotareset": ("B", "https://quotareset.net/feed.xml", "xml"),
    "whenreset": ("C", "https://whenreset.online/api/dashboard", "json"),
    "whenreset-feed": ("C", "https://whenreset.online/feeds/codex.atom", "xml"),
    "tweets": ("D", "https://raw.githubusercontent.com/zarazhangrui/follow-builders/main/feed-x.json", "json"),
    "openai-status": ("OPENAI_STATUS", "https://status.openai.com/api/v2/summary.json", "json"),
    "openai-news": ("OPENAI_NEWS", "https://openai.com/news/rss.xml", "xml"),
}


def parse_time(value):
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            timestamp = float(value)
            if timestamp > 100000000000:
                timestamp /= 1000
            return dt.datetime.fromtimestamp(timestamp, UTC)
        except (ValueError, OverflowError, OSError):
            return None
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        try:
            return email.utils.parsedate_to_datetime(value).astimezone(UTC)
        except (TypeError, ValueError, OverflowError):
            return None


def iso(value):
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def clean_text(value, limit=280):
    text = re.sub(r"[\r\n\t]+", " ", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.category(ch).startswith("C"))
    return text[:limit]


def valid_link(value):
    return value if isinstance(value, str) and value.startswith(("https://", "http://")) else None


def atomic_json(path, value):
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _tls_context():
    """Default verification; some Python builds (MacPorts) ship no CA list, so use the system one."""
    context = ssl.create_default_context()
    if not context.cert_store_stats().get("x509_ca") and os.path.exists("/etc/ssl/cert.pem"):
        context.load_verify_locations("/etc/ssl/cert.pem")
    return context


def _fetch_one(item):
    key, (_, url, kind) = item
    started = time.monotonic()
    try:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        with urllib.request.urlopen(request, timeout=10, context=_tls_context()) as response:
            body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise ValueError("response exceeds 5 MB")
        if kind == "json":
            data = json.loads(body.decode("utf-8"))
        else:
            data = ET.fromstring(body)
        return key, {"ok": True, "data": data, "url": url,
                     "elapsed_ms": int((time.monotonic() - started) * 1000)}
    except Exception as exc:
        return key, {"ok": False, "error": clean_text(exc, 160), "url": url,
                     "elapsed_ms": int((time.monotonic() - started) * 1000)}


def fetch_all():
    results = {}
    results_queue = queue.Queue()
    deadline = time.monotonic() + 30
    def worker(item):
        results_queue.put(_fetch_one(item))
    for item in SOURCES.items():
        threading.Thread(target=worker, args=(item,), daemon=True).start()
    while len(results) < len(SOURCES):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            key, result = results_queue.get(timeout=remaining)
            results[key] = result
        except queue.Empty:
            break
    for key, (_, url, _) in SOURCES.items():
        if key not in results:
            results[key] = {"ok": False, "error": "overall fetch deadline exceeded",
                            "url": url, "elapsed_ms": 30000}
    return results


def _json_object(data, name):
    if not isinstance(data, dict):
        raise ValueError(name + " payload is not an object")
    return data


def _validate_payload(name, data):
    required = {
        "codex-reset": "probabilities",
        "tiboreset": "data",
        "codex-resets": "data",
        "whenreset": "platforms",
        "tweets": "x",
        "openai-status": "status",
    }.get(name)
    if required and required not in data:
        raise ValueError(name + " payload missing " + required)
    if name == "codex-reset":
        if not isinstance(data["probabilities"], dict):
            raise ValueError("probabilities is not an object")
        signal = data.get("signal_score")
        official = data.get("official_signal")
        if signal is not None and not isinstance(signal, dict):
            raise ValueError("signal_score is not an object")
        if official is not None and not isinstance(official, dict):
            raise ValueError("official_signal is not an object")
        if isinstance(official, dict) and official.get("window") is not None and not isinstance(official["window"], dict):
            raise ValueError("official_signal.window is not an object")
    elif name == "tiboreset":
        if not isinstance(data["data"], dict):
            raise ValueError("data is not an object")
    elif name == "codex-resets":
        if not isinstance(data["data"], dict):
            raise ValueError("data is not an object")
        for key in ("scheduled_reset", "latest_reset"):
            value = data["data"].get(key)
            if value is not None and not isinstance(value, dict):
                raise ValueError(key + " is not an object")
        scheduled = data["data"].get("scheduled_reset")
        if isinstance(scheduled, dict) and scheduled.get("source") is not None and not isinstance(scheduled["source"], dict):
            raise ValueError("scheduled_reset.source is not an object")
    elif name == "codex-resets-history":
        if not isinstance(data.get("data"), list) or not all(isinstance(item, dict) for item in data["data"]):
            raise ValueError("reset history data is malformed")
        for item in data["data"]:
            if item.get("source") is not None and not isinstance(item["source"], dict):
                raise ValueError("reset history source is malformed")
    elif name == "whenreset":
        if not isinstance(data["platforms"], list):
            raise ValueError("platforms is not a list")
        for platform in data["platforms"]:
            if not isinstance(platform, dict):
                raise ValueError("platform item is not an object")
            forecast = platform.get("forecast")
            if forecast is not None and not isinstance(forecast, dict):
                raise ValueError("forecast is not an object")
            if isinstance(forecast, dict) and forecast.get("windows") is not None:
                windows = forecast["windows"]
                if not isinstance(windows, list) or not all(isinstance(item, dict) for item in windows):
                    raise ValueError("forecast windows are malformed")
    elif name == "tweets":
        if not isinstance(data["x"], list):
            raise ValueError("x is not a list")
        for account in data["x"]:
            if not isinstance(account, dict):
                raise ValueError("tweet account is not an object")
            tweets = account.get("tweets", [])
            if not isinstance(tweets, list) or not all(isinstance(tweet, dict) for tweet in tweets):
                raise ValueError("tweets are malformed")
    elif name == "openai-status":
        if not isinstance(data["status"], dict):
            raise ValueError("status is not an object")
        incidents = data.get("incidents", [])
        if not isinstance(incidents, list) or not all(isinstance(item, dict) for item in incidents):
            raise ValueError("incidents are malformed")


def _atom_entries(root):
    if root.tag.rsplit("}", 1)[-1] not in ("feed", "rss"):
        raise ValueError("unexpected XML document")
    entries = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag == "entry" or tag == "item":
            row = {}
            for child in elem:
                childtag = child.tag.rsplit("}", 1)[-1]
                if childtag == "link":
                    row["link"] = child.attrib.get("href") or child.text
                elif childtag in ("title", "summary", "description", "published", "updated", "pubDate", "id", "guid"):
                    row[childtag] = "".join(child.itertext()).strip()
            entries.append(row)
    return entries


def _probability(value, fraction=False):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if not math.isfinite(value):
        return None
    if value < 0:
        return None
    if fraction:
        value *= 100
    return min(100.0, float(value))


def _get_any(mapping, *keys):
    for key in keys:
        if isinstance(mapping, dict) and mapping.get(key) is not None:
            return mapping[key]
    return None


def _is_landed_reset(text):
    normalized = clean_text(text).lower()
    if re.search(r"\b(tomorrow|will reset|will land|should land|landing|lands? before|scheduled)\b", normalized):
        return False
    if "back to 100%" in normalized:
        return True
    return bool(re.search(
        r"\b(reset landed|reset has landed|reset is done|reset done|reset is complete|"
        r"usage limits have been reset|all propagated|done and dusted|"
        r"put the reset in the bag)\b", normalized))


def _incident_is_relevant(incident):
    status = str(incident.get("status") or "").lower()
    impact = str(incident.get("impact") or "").lower()
    if status not in ("investigating", "identified", "monitoring", "in_progress") or impact not in (
            "major", "critical"):
        return False
    text = [incident.get("name", ""), incident.get("shortlink", "")]
    components = incident.get("components") or []
    if isinstance(components, list):
        text.extend(item.get("name", "") for item in components if isinstance(item, dict))
    return bool(re.search(r"\b(codex|chatgpt)\b", clean_text(" ".join(str(item) for item in text)).lower()))


def _is_model_launch(title):
    # OpenAI titles use typographic hyphens, e.g. "GPT\u20116.2".
    normalized = re.sub("[\u2010-\u2015]", "-", title.lower())
    has_model = bool(re.search(r"\bcodex\b|\bgpt[- ]?\d|\bflagship\b", normalized))
    launch_language = bool(re.search(
        r"\b(new|launch(?:ed|es)?|introduc(?:e|es|ed|ing)|release(?:d|s)?|"
        r"announc(?:e|es|ed|ing)|available|unveil(?:ed|s)?|rolls? out)\b", normalized))
    return has_model and launch_language


def normalize_sources(raw, now):
    statuses = {}
    parsed = {
        "families": {}, "targets": [], "resets": {}, "tweets": [],
        "recent_resets": [], "reset_talks": [], "latest_tweet": None,
        "tease": False, "gemini": None, "antigravity": None, "claude": None,
        "signals": [], "links": [], "link_items": [],
    }
    decoded = {}
    for name, (family, _, kind) in SOURCES.items():
        source = raw.get(name, {"ok": False, "error": "missing fetch result"})
        try:
            data = source.get("data")
            if source.get("ok"):
                if kind == "json":
                    data = _json_object(data, name)
                    _validate_payload(name, data)
                else:
                    _atom_entries(data)
                    if name == "quotareset" and data.tag.rsplit("}", 1)[-1] != "rss":
                        raise ValueError("quotareset payload is not RSS")
                decoded[name] = data
                statuses[name] = {"status": "ok", "family": family, "url": valid_link(source.get("url")),
                                  "elapsed_ms": source.get("elapsed_ms", 0)}
            else:
                statuses[name] = {"status": "degraded", "family": family,
                                  "reason": clean_text(source.get("error", "fetch failed"), 160),
                                  "url": valid_link(source.get("url"))}
        except Exception as exc:
            statuses[name] = {"status": "degraded", "family": family,
                              "reason": clean_text(exc, 160), "url": valid_link(source.get("url"))}

    base = decoded.get("codex-reset")
    if base:
        probs = base.get("probabilities") or {}
        signal = base.get("signal_score") or {}
        official = base.get("official_signal") or {}
        families = {
            "p24": _probability(_get_any(probs, "rounded_24h")),
            "p48": _probability(_get_any(probs, "rounded_48h")),
        }
        statuses["codex-reset"]["probabilities"] = families
        parsed["families"]["A"] = families
        parsed["tease"] = bool(_get_any(probs, "tease_tier"))
        reset = parse_time(base.get("last_reset_at"))
        if reset:
            parsed["resets"]["A"] = reset
            parsed["recent_resets"].append({"time": reset, "text": "Last reset reported by Codex Reset",
                                            "link": "https://codex-reset.com/timeline"})
        window = official.get("window") or {}
        target = parse_time(window.get("target_at"))
        score = _get_any(signal, "value")
        if score is None:
            score = _get_any((official.get("score") or {}), "value")
        tweet_id = str(official.get("tweet_id") or "")
        link = valid_link(official.get("url"))
        if target or base.get("mode") == "announced" or (
                isinstance(score, (int, float)) and score >= 70):
            parsed["targets"].append({"target": target, "tweet_id": tweet_id,
                                      "mode": base.get("mode"), "score": score,
                                      "target_kind": clean_text(window.get("target_kind"), 40),
                                      "label": clean_text(window.get("label"), 120),
                                      "link": link, "source": "codex-reset"})
        if tweet_id and link:
            parsed["link_items"].append({"tweet_id": tweet_id, "link": link})
        for key in ("latest_hint", "hint_copy"):
            if base.get(key):
                parsed["signals"].append({"kind": "forecast_hint", "text": clean_text(base[key]),
                                          "link": "https://codex-reset.com/"})

    tibo = decoded.get("tiboreset")
    if tibo:
        data = tibo.get("data") or {}
        tibo_probabilities = {"p24": _probability(data.get("within24h")),
                              "p48": _probability(data.get("within48h"))}
        statuses["tiboreset"]["probabilities"] = tibo_probabilities
        if not parsed["families"].get("A"):
            parsed["families"]["A"] = tibo_probabilities
        reset = parse_time(_get_any(data, "lastResetAt", "last_reset_at"))
        if reset and "A" not in parsed["resets"]:
            parsed["resets"]["A"] = reset

    status = decoded.get("codex-resets") or {}
    status_data = status.get("data") or {}
    scheduled = status_data.get("scheduled_reset") or {}
    scheduled_time = parse_time(_get_any(scheduled, "scheduled_for", "scheduledAt"))
    if str(scheduled.get("status", "")).lower() in ("scheduled", "announced", "active"):
        tweet_id = str(scheduled.get("id") or "")
        source_link = valid_link(((scheduled.get("source") or {}).get("url")))
        parsed["targets"].append({"target": scheduled_time, "tweet_id": tweet_id,
                                  "mode": "announced", "score": None,
                                  "target_kind": clean_text(scheduled.get("target_kind"), 40),
                                  "label": clean_text(scheduled.get("label"), 120),
                                  "link": source_link,
                                  "source": "codex-resets"})
        if tweet_id and source_link:
            parsed["link_items"].append({"tweet_id": tweet_id, "link": source_link})
    watch = status_data.get("active_watch")
    if watch:
        parsed["signals"].append({"kind": "active_watch", "text": clean_text(
            _get_any(watch, "text", "summary") or "Codex reset watch active"), "link": "https://codex-resets.com/"})

    history = decoded.get("codex-resets-history") or {}
    history_rows = history.get("data") or []
    scheduled_id = str(scheduled.get("id") or "")
    for row in history_rows:
        row_id = str(row.get("id") or "")
        text = clean_text(row.get("text"))
        reset_at = parse_time(row.get("announced_at"))
        if row_id and reset_at and _is_landed_reset(text) and row_id != scheduled_id:
            parsed["recent_resets"].append({
                "id": row_id, "time": reset_at, "text": text,
                "link": valid_link((row.get("source") or {}).get("url")),
            })
    landed_rows = [row for row in history_rows if row.get("id") != scheduled_id and
                   parse_time(row.get("announced_at")) and _is_landed_reset(row.get("text"))]
    if landed_rows:
        latest_landed = max(landed_rows, key=lambda row: parse_time(row.get("announced_at")) or dt.datetime.min.replace(tzinfo=UTC))
        parsed["resets"]["B"] = parse_time(latest_landed.get("announced_at"))

    dashboard = decoded.get("whenreset") or {}
    for platform in dashboard.get("platforms", []):
        if not isinstance(platform, dict):
            continue
        platform_id = platform.get("id")
        forecast = platform.get("forecast") or {}
        if platform_id == "codex":
            reset = parse_time(forecast.get("latestResetAt"))
            if reset:
                parsed["resets"]["C"] = reset
            windows = forecast.get("windows") or []
            p24 = p48 = None
            for window in windows:
                hours = window.get("hours")
                days = window.get("days")
                probability = _probability(_get_any(window, "adjusted", "baseline"), fraction=True)
                if hours == 24 or days == 1:
                    p24 = probability
                elif hours == 48 or days == 2:
                    p48 = probability
            if p24 is not None or p48 is not None:
                parsed["families"]["C"] = {"p24": p24, "p48": p48}
            # This site's latestResetAt can be a tease/announcement; never treat it
            # as reset confirmation on its own.
        elif platform_id in ("gemini", "antigravity", "claude"):
            windows = forecast.get("windows") or []
            p24 = p48 = None
            for window in windows:
                days = window.get("days")
                probability = _probability(_get_any(window, "adjusted", "baseline"), fraction=True)
                if days == 1:
                    p24 = probability
                elif days == 2:
                    p48 = probability
            parsed[platform_id] = {"p24": p24, "p48": p48}
        if platform_id in ("codex", "gemini", "antigravity", "claude"):
            status_probs = {}
            for window in forecast.get("windows") or []:
                days = window.get("days")
                probability = _probability(_get_any(window, "adjusted", "baseline"), fraction=True)
                if days == 1:
                    status_probs["p24"] = probability
                elif days == 2:
                    status_probs["p48"] = probability
            statuses["whenreset"].setdefault("probabilities", {})[platform_id] = status_probs

    tweet_data = decoded.get("tweets") or {}
    for account in tweet_data.get("x", []):
        if not isinstance(account, dict) or str(account.get("handle", "")).lower() != "thsottiaux":
            continue
        for tweet in account.get("tweets", []):
            if not isinstance(tweet, dict):
                continue
            text = clean_text(tweet.get("text"))
            created = parse_time(tweet.get("createdAt"))
            tweet_id = str(tweet.get("id") or "")
            if tweet_id and created:
                match = any(word in text.lower() for word in KEYWORDS)
                record = {"id": tweet_id, "created": created, "text": text,
                          "url": valid_link(tweet.get("url")), "keyword": match}
                parsed["tweets"].append(record)
                if parsed["latest_tweet"] is None or created > parsed["latest_tweet"]["created"]:
                    parsed["latest_tweet"] = record
                tweet_link = valid_link(tweet.get("url"))
                parsed["links"].append(tweet_link)
                if tweet_link:
                    parsed["link_items"].append({"tweet_id": tweet_id, "link": tweet_link})
                if match and now - created <= dt.timedelta(hours=24) and created <= now:
                    parsed["signals"].append({"kind": "tweet", "tweet_id": tweet_id, "text": text,
                                              "link": valid_link(tweet.get("url"))})

    for source_name in ("tibo-feed", "whenreset-feed"):
        if source_name not in decoded:
            continue
        entries = _atom_entries(decoded[source_name])
        for item in entries:
            title = item.get("title", "")
            text = clean_text(item.get("summary") or title)
            created = parse_time(_get_any(item, "published", "updated", "pubDate"))
            id_match = re.search(r"(?:/r/|status/)(\d{8,})", item.get("id", "") + " " + item.get("link", ""))
            tweet_id = id_match.group(1) if id_match else ""
            parsed["links"].append(valid_link(item.get("link")))
            if tweet_id and valid_link(item.get("link")):
                parsed["link_items"].append({"tweet_id": tweet_id, "link": valid_link(item.get("link"))})
            if source_name == "tibo-feed" and created:
                category = "reset_talk" if "[Reset talk]" in title else "note" if "[Note]" in title else "reset"
                is_note_keyword = category == "note" and any(word in text.lower() for word in KEYWORDS)
                record = {"id": tweet_id, "time": created, "text": text,
                          "link": valid_link(item.get("link"))}
                if category == "reset":
                    parsed["recent_resets"].append(record)
                elif category == "reset_talk" or is_note_keyword:
                    parsed["reset_talks"].append(record)
                if (category == "reset_talk" or is_note_keyword) and tweet_id:
                    tweet_record = {"id": tweet_id, "created": created, "text": text,
                                    "url": valid_link(item.get("link")), "keyword": True}
                    parsed["tweets"].append(tweet_record)
                    if parsed["latest_tweet"] is None or created > parsed["latest_tweet"]["created"]:
                        parsed["latest_tweet"] = tweet_record
                    if now - created <= dt.timedelta(hours=24) and created <= now:
                        parsed["signals"].append({"kind": "tweet", "tweet_id": tweet_id, "text": text,
                                                  "link": valid_link(item.get("link"))})

    openai_status = decoded.get("openai-status") or {}
    incidents = openai_status.get("incidents") or []
    for incident in incidents[:10]:
        if isinstance(incident, dict) and _incident_is_relevant(incident):
            title = clean_text(incident.get("name", ""))
            if title:
                parsed["signals"].append({"kind": "incident", "text": title,
                                          "link": "https://status.openai.com/"})
    news = decoded.get("openai-news")
    if news is not None:
        for item in _atom_entries(news)[:10]:
            title = clean_text(item.get("title", ""))
            published = parse_time(_get_any(item, "pubDate", "published", "updated"))
            if (title and published and dt.timedelta(0) <= now - published < dt.timedelta(hours=48)
                    and _is_model_launch(title)):
                parsed["signals"].append({"kind": "model_news", "text": title,
                                          "link": valid_link(item.get("link"))})
    parsed["links"] = list(dict.fromkeys(link for link in parsed["links"] if link))
    return parsed, statuses


def read_local_quota(codex_dir=None):
    root = codex_dir or os.path.expanduser("~/.codex/sessions")
    files = []
    try:
        for directory, _, names in os.walk(root):
            for name in names:
                if name.endswith(".jsonl"):
                    path = os.path.join(directory, name)
                    try:
                        files.append((os.path.getmtime(path), path))
                    except OSError:
                        continue
    except OSError:
        return None, "unable to scan local session files"
    if not files:
        return None, "no session files"
    files.sort(reverse=True)
    best = None
    for mtime, path in files[:80]:
        try:
            with open(path, "rb") as stream:
                stream.seek(0, os.SEEK_END)
                end = stream.tell()
                stream.seek(max(0, end - 2 * 1024 * 1024))
                tail = stream.read().decode("utf-8", "replace")
            for line in reversed(tail.splitlines()):
                try:
                    record = json.loads(line)
                except (ValueError, TypeError):
                    continue
                payload = record.get("payload") if isinstance(record, dict) else None
                limits = payload.get("rate_limits") if isinstance(payload, dict) else None
                info = payload.get("info") if isinstance(payload, dict) else None
                if limits is None and isinstance(info, dict):
                    limits = info.get("rate_limits")
                if limits is None and isinstance(record, dict):
                    limits = record.get("rate_limits")
                if not isinstance(limits, dict) or limits.get("limit_id") != "codex":
                    continue
                stamp = parse_time(_get_any(record, "timestamp", "created_at"))
                primary = limits.get("primary")
                secondary = limits.get("secondary")
                if not stamp or not isinstance(primary, dict) or not isinstance(secondary, dict):
                    continue
                used5 = primary.get("used_percent")
                used7 = secondary.get("used_percent")
                if (not isinstance(used5, (int, float)) or not math.isfinite(used5) or
                        not 0 <= used5 <= 100 or not isinstance(used7, (int, float)) or
                        not math.isfinite(used7) or not 0 <= used7 <= 100):
                    continue
                if best is None or stamp > best["observed"]:
                    best = {
                        "observed": stamp,
                        "5h": {"used_percent": float(used5), "resets_at": parse_time(primary.get("resets_at"))},
                        "7d": {"used_percent": float(used7), "resets_at": parse_time(secondary.get("resets_at"))},
                    }
        except OSError:
            continue
    return best, None if best else "no codex quota record"


def default_state():
    return {"version": 1, "resets": {}, "reset_candidates": {}, "tweets": [], "commitments": {},
            "last_a": None, "local": {}, "events": [], "landed": [],
            "last_precheck_decision": None}


def _checked_state(state):
    """Fill missing keys and raise ValueError unless every field has the saved shape."""
    if not isinstance(state, dict) or state.get("version") != 1:
        raise ValueError("unsupported state format")
    for key, default in default_state().items():
        state.setdefault(key, default)
    for key, container, item_type in (
            ("resets", dict, str), ("reset_candidates", dict, dict), ("commitments", dict, dict),
            ("tweets", list, str), ("events", list, dict), ("landed", list, str)):
        value = state[key]
        if not isinstance(value, container):
            raise ValueError("invalid state field " + key)
        if not all(isinstance(item, item_type) for item in (value.values() if container is dict else value)):
            raise ValueError("invalid state item in " + key)
    # "local" is one record: an "observed" string next to the "5h" and "7d" objects.
    local = state["local"]
    if not isinstance(local, dict) or not all(isinstance(local.get(key, {}), dict) for key in ("5h", "7d")):
        raise ValueError("invalid state field local")
    return state


def load_state(path):
    if not os.path.exists(path):
        return default_state(), True
    try:
        with open(path, "r", encoding="utf-8") as stream:
            return _checked_state(json.load(stream)), False
    except (OSError, ValueError, TypeError):
        aside = path + ".corrupt-" + str(int(time.time()))
        os.replace(path, aside)
        return default_state(), True


def read_state_readonly(path):
    try:
        with open(path, "r", encoding="utf-8") as stream:
            return _checked_state(json.load(stream))
    except (OSError, ValueError, TypeError):
        return default_state()


def _commitment_key(target):
    return str(int(target.timestamp()) // 7200)


def _find_commitment(state, target, tweet_id):
    commitments = state["commitments"]
    if tweet_id:
        for key, value in commitments.items():
            if value.get("tweet_id") == tweet_id:
                return key
    for key, value in commitments.items():
        old = parse_time(value.get("target"))
        if old and abs((target - old).total_seconds()) <= 7200:
            return key
    return _commitment_key(target)


def _local_record(value):
    if not isinstance(value, dict):
        return None
    observed = parse_time(value.get("observed"))
    if observed and isinstance(value.get("5h"), dict) and isinstance(value.get("7d"), dict):
        return {
            "observed": observed,
            "5h": {"used_percent": value["5h"].get("used_percent"),
                   "resets_at": parse_time(value["5h"].get("resets_at"))},
            "7d": {"used_percent": value["7d"].get("used_percent"),
                   "resets_at": parse_time(value["7d"].get("resets_at"))},
        }
    # Migrate the previous state layout only when both limits came from one record.
    old5, old7 = value.get("5h"), value.get("7d")
    if isinstance(old5, dict) and isinstance(old7, dict):
        observed5, observed7 = parse_time(old5.get("observed")), parse_time(old7.get("observed"))
        if observed5 and observed5 == observed7:
            return {
                "observed": observed5,
                "5h": {"used_percent": old5.get("used_percent"), "resets_at": parse_time(old5.get("resets_at"))},
                "7d": {"used_percent": old7.get("used_percent"), "resets_at": parse_time(old7.get("resets_at"))},
            }
    return None


def _serialize_local_record(record):
    return {
        "observed": iso(record["observed"]),
        "5h": {"used_percent": record["5h"]["used_percent"], "resets_at": iso(record["5h"]["resets_at"])},
        "7d": {"used_percent": record["7d"]["used_percent"], "resets_at": iso(record["7d"]["resets_at"])},
    }


def _preferred_local_record(quota, state):
    current = _local_record(quota)
    stored = _local_record(state.get("local"))
    if current and (stored is None or current["observed"] > stored["observed"]):
        return current
    return stored


def _local_landing(quota, previous, now=None):
    current = _local_record(quota)
    old = _local_record(previous)
    if not current or not old or current["observed"] <= old["observed"]:
        return None
    for label, threshold in (("5h", 20), ("7d", 5)):
        old_row, new_row = old[label], current[label]
        old_reset = old_row.get("resets_at")
        old_used, used = old_row.get("used_percent"), new_row.get("used_percent")
        if (old_reset and current["observed"] < old_reset and isinstance(old_used, (int, float)) and
                isinstance(used, (int, float)) and old_used - used >= threshold):
            return {"time": current["observed"], "since": old["observed"], "source": "local", "window": label}
    return None


def _landed_spans(state):
    """Fired landings as (earliest, latest); local evidence only bounds the time from both sides."""
    spans = []
    for value in state.get("landed", []):
        stamp = parse_time(value[6:] if value.startswith("reset:") else value)
        if stamp:
            spans.append((stamp, stamp))
    for event in state.get("events", []):
        if event.get("tier") == "C":
            stamp = parse_time(event.get("target"))
            if stamp:
                spans.append((parse_time(event.get("since")) or stamp, stamp))
    return spans


def _same_landing(left, right):
    slack = dt.timedelta(hours=3)
    return left[0] <= right[1] + slack and right[0] <= left[1] + slack


def _candidate_events(parsed, state, now, cold, local_quota):
    events = []
    new_commitments = set()
    scheduled_tweet_ids = set()
    for candidate in parsed["targets"]:
        target = candidate.get("target")
        score = candidate.get("score")
        qualifies = candidate.get("mode") == "announced" or (
            isinstance(score, (int, float)) and score >= 70)
        if qualifies and target and now < target <= now + dt.timedelta(hours=36) and candidate.get("tweet_id"):
            scheduled_tweet_ids.add(str(candidate["tweet_id"]))
    # A commitment that already fired as S must not come back as undated once its window is gone.
    scheduled_tweet_ids.update(str(item["tweet_id"]) for item in state["commitments"].values()
                               if item.get("tweet_id"))
    for candidate in parsed["targets"]:
        target = candidate["target"]
        score = candidate.get("score")
        qualifies = candidate.get("mode") == "announced" or (
            isinstance(score, (int, float)) and score >= 70)
        tweet_id = str(candidate.get("tweet_id") or "")
        if qualifies and target and now < target <= now + dt.timedelta(hours=36):
            key = _find_commitment(state, target, tweet_id)
            commitment = state["commitments"].get(key, {})
            reminder = target - now < dt.timedelta(hours=3)
            if not commitment.get("fired") and key not in new_commitments:
                events.append({"tier": "S", "key": key, "reason": "scheduled reset",
                               "target": target, "tweet_id": tweet_id,
                               "initial_reminder": reminder})
                new_commitments.add(key)
            elif (commitment.get("fired") and reminder and not commitment.get("reminder")
                  and key + ":reminder" not in new_commitments):
                events.append({"tier": "S", "key": key + ":reminder", "reason": "reset under 3 hours",
                               "target": target, "tweet_id": tweet_id})
                new_commitments.add(key + ":reminder")
        elif (qualifies and not target and tweet_id and tweet_id not in scheduled_tweet_ids and
              "tweet:" + tweet_id not in new_commitments):
            events.append({"tier": "A", "key": "tweet:" + tweet_id,
                           "reason": "undated commitment", "tweet_id": tweet_id})
            new_commitments.add("tweet:" + tweet_id)

    resets = parsed.get("resets") or {}
    reset_candidates = state.setdefault("reset_candidates", {})
    if cold:
        state["resets"] = {family: iso(when) for family, when in resets.items() if when}
        reset_candidates.clear()
    else:
        for family, entry in list(reset_candidates.items()):
            moved_at = parse_time(entry.get("moved_at"))
            if moved_at is None or now - moved_at > dt.timedelta(hours=12) or moved_at > now:
                reset_candidates.pop(family, None)
        for family, when in resets.items():
            if not when:
                continue
            previous = parse_time((state.get("resets") or {}).get(family))
            if previous is None:
                state.setdefault("resets", {})[family] = iso(when)
            elif when > previous:
                state["resets"][family] = iso(when)
                reset_candidates[family] = {"time": iso(when), "moved_at": iso(now)}

    local_current = _local_record(local_quota)
    local_previous = _local_record(state.get("local"))
    if local_current and (local_previous is None or local_current["observed"] > local_previous["observed"]):
        local_landing = _local_landing(local_current, local_previous)
        if local_landing:
            # Stored, because the evidence is seen only once and an S event may win this run.
            reset_candidates["E"] = {"time": iso(local_landing["time"]), "since": iso(local_landing["since"]),
                                     "moved_at": iso(now)}

    possible_landings = []
    candidate_rows = []
    for family, entry in reset_candidates.items():
        timestamp = parse_time(entry.get("time"))
        moved_at = parse_time(entry.get("moved_at"))
        if not timestamp or not moved_at or now - moved_at > dt.timedelta(hours=12):
            continue
        if family == "E":
            possible_landings.append((parse_time(entry.get("since")) or timestamp, timestamp))
        else:
            candidate_rows.append((family, timestamp))
    for index, (family, left) in enumerate(candidate_rows):
        for other_family, right in candidate_rows[index + 1:]:
            if family != other_family and abs((left - right).total_seconds()) <= 3 * 3600:
                possible_landings.append((max(left, right), max(left, right)))
    known_landings = _landed_spans(state)
    for span in possible_landings:
        if any(_same_landing(span, known) for known in known_landings):
            continue
        known_landings.append(span)
        events.append({"tier": "C", "key": "reset:" + iso(span[1]), "reason": "reset landing confirmed",
                       "target": span[1], "since": span[0]})

    probabilities = [item for item in parsed.get("families", {}).values()
                     if item.get("p24") is not None or item.get("p48") is not None]
    mean24 = (sum(item["p24"] for item in probabilities if item.get("p24") is not None) /
              len([item for item in probabilities if item.get("p24") is not None])) if any(
                  item.get("p24") is not None for item in probabilities) else None
    mean48 = (sum(item["p48"] for item in probabilities if item.get("p48") is not None) /
              len([item for item in probabilities if item.get("p48") is not None])) if any(
                  item.get("p48") is not None for item in probabilities) else None
    probability_trigger = (mean24 is not None and mean24 >= 40) or (mean48 is not None and mean48 >= 65)
    new_tweets = []
    seen_tweets = set(state.get("tweets", []))
    for tweet in parsed.get("tweets", []):
        created = tweet.get("created")
        if tweet.get("keyword") and created and now - created < dt.timedelta(hours=24) and created <= now:
            if tweet["id"] not in seen_tweets and not cold:
                new_tweets.append(tweet)
    tease = parsed.get("tease", False)
    last_a = parse_time(state.get("last_a"))
    cooldown_ok = not last_a or now - last_a >= dt.timedelta(hours=5)
    a_keys = set(event["key"] for event in events if event["tier"] == "A")
    if (probability_trigger or tease or new_tweets) and (cooldown_ok or new_tweets):
        tweet_key = "tweet:" + new_tweets[0]["id"] if new_tweets else None
        if tweet_key and tweet_key in a_keys:
            new_tweets = []
        if not tweet_key or tweet_key not in a_keys:
            event_key = tweet_key or "period:" + str(int(now.timestamp()) // (5 * 3600))
            events.append({"tier": "A", "key": event_key,
                           "reason": "fresh reset talk" if new_tweets else
                           "high forecast probability" if probability_trigger else "active tease"})
    b_signal = next((signal for signal in parsed.get("signals", [])
                     if signal.get("kind") in ("incident", "model_news")), None)
    if b_signal:
        events.append({"tier": "B", "key": "b:" + b_signal["kind"] + ":" + b_signal.get("text", "")[:80],
                       "reason": "leading signal"})
    state["tweets"] = sorted(set(state.get("tweets", []) + [t["id"] for t in parsed.get("tweets", [])]))[-250:]
    if local_current and (local_previous is None or local_current["observed"] > local_previous["observed"]):
        state["local"] = _serialize_local_record(local_current)
    state["events"] = state["events"][-100:]
    state["landed"] = state.get("landed", [])[-100:]
    state["commitments"] = dict(list(state["commitments"].items())[-100:])
    return events, {"mean24": mean24, "mean48": mean48}


def _event_id(event):
    return event["tier"].lower() + ":" + re.sub(r"[^a-zA-Z0-9:_-]", "-", str(event["key"]))[:100]


def choose_event(events, state, now):
    rank = {"S": 0, "C": 1, "A": 2, "B": 3}
    pending = []
    dated_tweets = set(item.get("tweet_id") for item in state["commitments"].values() if item.get("tweet_id"))
    for previous in state["events"]:
        if previous.get("reason") == "undated commitment" and previous.get("tweet_id") in dated_tweets:
            continue  # superseded: the same commitment has since fired as S
        if previous.get("ack_at") or previous.get("attempts", 1) >= 3:
            continue
        first_fired = parse_time(previous.get("first_fired_at") or previous.get("fired_at"))
        if not first_fired or now - first_fired > dt.timedelta(hours=6):
            continue
        if previous.get("tier") == "S":
            target = parse_time(previous.get("target"))
            if target and target <= now:
                continue
        fired_at = parse_time(previous.get("fired_at"))
        if fired_at and now - fired_at >= dt.timedelta(minutes=45):
            pending.append(previous)
    candidates = [event for event in events if event["tier"] != "B"]
    options = [(rank.get(item.get("tier"), 9), 0, item) for item in pending]
    options.extend((rank.get(item.get("tier"), 9), 1, item) for item in candidates)
    for _, pending_first, selected in sorted(options, key=lambda item: (item[0], item[1])):
        if pending_first == 0:
            selected["attempts"] = selected.get("attempts", 1) + 1
            selected["fired_at"] = iso(now)
            return selected
        event = selected
        event_id = _event_id(event)
        previous = next((item for item in state["events"] if item.get("id") == event_id), None)
        if previous:
            if previous.get("ack_at"):
                continue
            first_fired = parse_time(previous.get("first_fired_at") or previous.get("fired_at"))
            if not first_fired or now - first_fired > dt.timedelta(hours=6):
                continue
            if previous.get("tier") == "S":
                target = parse_time(previous.get("target"))
                if target and target <= now:
                    continue
            fired_at = parse_time(previous.get("fired_at"))
            if fired_at and now - fired_at >= dt.timedelta(minutes=45) and previous.get("attempts", 1) < 3:
                previous["attempts"] = previous.get("attempts", 1) + 1
                previous["fired_at"] = iso(now)
                return previous
            continue
        fired = dict(event)
        for key, value in list(fired.items()):
            if isinstance(value, dt.datetime):
                fired[key] = iso(value)
        fired.update({"id": event_id, "fired_at": iso(now), "first_fired_at": iso(now),
                      "attempts": 1, "ack_at": None})
        state["events"].append(fired)
        state["events"] = state["events"][-100:]
        if event["tier"] == "A":
            state["last_a"] = iso(now)
        elif event["tier"] == "S":
            commitment_key = event["key"]
            if commitment_key.endswith(":reminder"):
                commitment_key = commitment_key[:-9]
                commitment = state["commitments"].setdefault(commitment_key, {})
                commitment["reminder"] = True
            else:
                state["commitments"][commitment_key] = {
                    "target": iso(event["target"]), "tweet_id": event.get("tweet_id"),
                    "fired": True, "reminder": bool(event.get("initial_reminder")),
                }
        elif event["tier"] == "C":
            state.setdefault("landed", []).append(event["key"])
            state["landed"] = state["landed"][-100:]
            target = parse_time(event.get("target"))
            span = (parse_time(event.get("since")) or target, target)
            for family, candidate in list(state.get("reset_candidates", {}).items()):
                moved = parse_time(candidate.get("time"))
                if moved and target and _same_landing(
                        span, (parse_time(candidate.get("since")) or moved, moved)):
                    state["reset_candidates"].pop(family, None)
        return fired
    return None


def _assessment(parsed, events, means, now):
    reasons = []
    target_item = None
    for target in parsed["targets"]:
        when = target["target"]
        score = target.get("score")
        qualifies = target.get("mode") == "announced" or (
            isinstance(score, (int, float)) and score >= 70)
        if qualifies and when and now < when <= now + dt.timedelta(hours=36):
            if target_item is None or when < target_item["target"]:
                target_item = target
    if target_item:
        reasons.append("scheduled reset")
        if target_item["target"] - now < dt.timedelta(hours=3):
            reasons.append("reset under 3 hours")
        return "S", reasons, target_item
    confirmed = next((event for event in events if event["tier"] == "C"), None)
    if confirmed:
        return "C", [confirmed["reason"]], confirmed.get("target")
    undated = next((event for event in events if event["tier"] == "A" and
                    event.get("reason") == "undated commitment"), None)
    if undated:
        return "A", [undated["reason"]], None
    probability_trigger = ((means["mean24"] is not None and means["mean24"] >= 40) or
                           (means["mean48"] is not None and means["mean48"] >= 65))
    fresh_tweet = any(tweet.get("keyword") and tweet.get("created") and
                      dt.timedelta(0) <= now - tweet["created"] < dt.timedelta(hours=24)
                      for tweet in parsed.get("tweets", []))
    if probability_trigger or parsed.get("tease") or fresh_tweet:
        if fresh_tweet:
            reasons.append("fresh reset talk")
        if probability_trigger:
            reasons.append("high forecast probability")
        if parsed.get("tease"):
            reasons.append("active tease")
        return "A", reasons, None
    if any(signal.get("kind") in ("incident", "model_news") for signal in parsed.get("signals", [])):
        return "B", ["leading signal"], None
    return "QUIET", [], None


def _safe_snapshot(parsed, statuses, state, event, means, quota, now, assessment):
    local_quota = {}
    record = _local_record(quota)
    if record:
        for key in ("5h", "7d"):
            item = record[key]
            local_quota[key] = {"used_percent": item.get("used_percent"),
                                "resets_at_utc": iso(item.get("resets_at")),
                                "age_seconds": max(0, int((now - record["observed"]).total_seconds()))}
    safe_signals = []
    seen_signal_ids = set()
    seen_signal_values = set()
    for signal in parsed["signals"]:
        tweet_id = signal.get("tweet_id")
        identity = ("tweet", tweet_id) if tweet_id else (
            signal.get("kind"), signal.get("text"), signal.get("link"))
        if tweet_id and tweet_id in seen_signal_ids or not tweet_id and identity in seen_signal_values:
            continue
        if tweet_id:
            seen_signal_ids.add(tweet_id)
        else:
            seen_signal_values.add(identity)
        safe_signals.append({"kind": clean_text(signal.get("kind"), 40),
                             "quoted_source_text": clean_text(signal.get("text")),
                             "link": valid_link(signal.get("link"))})
    tier, reasons, target = assessment
    target_summary = None
    if target:
        if isinstance(target, dict):
            target_value = target["target"]
            target_kind, target_label = target.get("target_kind"), target.get("label")
        else:
            target_value, target_kind, target_label = target, None, None
        target_summary = {"utc": iso(target_value), "local": target_value.astimezone(BERLIN).isoformat(),
                          "countdown_seconds": int((target_value - now).total_seconds()),
                          "target_kind": target_kind or None, "label": target_label or None}
    # Several sources list the same reset with the same time; the later, tweet-based row wins.
    unique_resets = {row["time"]: row for row in parsed.get("recent_resets", [])}
    recent_resets = sorted(unique_resets.values(), key=lambda row: row["time"], reverse=True)[:10]
    reset_talks = sorted(parsed.get("reset_talks", []), key=lambda row: row["time"], reverse=True)[:10]
    latest_tweet = parsed.get("latest_tweet")
    safe_tweet = None
    if latest_tweet:
        safe_tweet = {"id": clean_text(latest_tweet.get("id"), 64),
                      "created_at": iso(latest_tweet.get("created")),
                      "quoted_source_text": clean_text(latest_tweet.get("text")),
                      "link": valid_link(latest_tweet.get("url"))}
    safe_resets = [{"time": iso(row["time"]), "quoted_source_text": clean_text(row.get("text")),
                    "link": valid_link(row.get("link"))} for row in recent_resets]
    safe_talks = [{"time": iso(row["time"]), "quoted_source_text": clean_text(row.get("text")),
                   "link": valid_link(row.get("link"))} for row in reset_talks]
    past_events = []
    for row in state.get("events", [])[-20:]:
        if not isinstance(row, dict):
            continue
        past_events.append({"event_id": clean_text(row.get("id"), 120),
                            "tier": clean_text(row.get("tier"), 8), "fired_at": clean_text(row.get("fired_at"), 40),
                            "attempts": row.get("attempts", 1), "acked": bool(row.get("ack_at")),
                            "ack_at": clean_text(row.get("ack_at"), 40), "reason": clean_text(row.get("reason"))})
    event_output = None
    if event:
        event_output = {}
        for key, value in event.items():
            if isinstance(value, dt.datetime):
                event_output[key] = iso(value)
            elif key in ("reason", "id", "key", "tweet_id", "tier"):
                event_output[key] = clean_text(value, 120)
            elif key in ("fired_at", "ack_at") and value is not None:
                event_output[key] = clean_text(value, 40)
            elif key == "attempts":
                event_output[key] = value
            else:
                event_output[key] = value
    decision = state.get("last_precheck_decision")
    if isinstance(decision, dict):
        decision = {"decision": clean_text(decision.get("decision"), 12),
                    "tier": clean_text(decision.get("tier"), 8),
                    "event_id": clean_text(decision.get("event_id"), 120),
                    "at": clean_text(decision.get("at"), 40)}
    else:
        decision = None
    ordered_links = []
    link_ids = set()
    links_seen = set()
    eligible_targets = [item for item in parsed["targets"] if item.get("target") and
                        now < item["target"] <= now + dt.timedelta(hours=36) and
                        (item.get("mode") == "announced" or
                         isinstance(item.get("score"), (int, float)) and item["score"] >= 70)]
    if eligible_targets:
        scheduled = min(eligible_targets, key=lambda item: item["target"])
        if scheduled.get("tweet_id") and scheduled.get("link"):
            ordered_links.append({"tweet_id": scheduled["tweet_id"], "link": scheduled["link"]})
    latest = parsed.get("latest_tweet")
    if latest and latest.get("url"):
        ordered_links.append({"tweet_id": latest.get("id"), "link": latest["url"]})
    ordered_links.extend(parsed.get("link_items", []))
    links = []
    for item in ordered_links:
        if len(links) >= 40:
            break
        link, tweet_id = valid_link(item.get("link")), item.get("tweet_id")
        if not link or link in links_seen or (tweet_id and tweet_id in link_ids):
            continue
        links.append(link)
        links_seen.add(link)
        if tweet_id:
            link_ids.add(tweet_id)
    links_seen.update(item.get("link") for item in ordered_links)  # includes rejected duplicates
    for link in parsed["links"]:
        if len(links) >= 40:
            break
        if valid_link(link) and link not in links_seen:
            links.append(link)
            links_seen.add(link)
    forecast_values = {name: parsed.get(name) for name in ("gemini", "antigravity", "claude")}
    return {
        "schema_version": 1, "generated_at": iso(now), "tier": tier,
        "wake": bool(event and event["tier"] in ("S", "C", "A")),
        "event": event_output,
        "reasons": reasons, "target_time": target_summary,
        "probabilities": {"families": parsed["families"], "mean24": means["mean24"], "mean48": means["mean48"],
                          "gemini": parsed.get("gemini"), "antigravity": parsed.get("antigravity"),
                          "claude": parsed.get("claude")},
        "whenreset_forecasts": forecast_values,
        "local_quota": local_quota, "sources": statuses,
        "signals": safe_signals[:30], "links": links,
        "latest_thsottiaux_tweet": safe_tweet, "recent_resets": safe_resets,
        "reset_talks": safe_talks,
        "last_precheck_decision": decision,
        "past_fired_events": past_events,
    }


def _summary(snapshot):
    tier = snapshot.get("tier") or "QUIET"
    names = {"S": "S 预定/公告", "C": "C 已确认重置", "A": "A 高概率/预告",
             "B": "B 领先信号（仅供参考）", "QUIET": "暂无触发"}
    parts = ["最高等级：" + names.get(tier, tier)]
    if snapshot["reasons"]:
        reason_names = {"scheduled reset": "重置已预定或公告", "reset under 3 hours": "重置将在 3 小时内",
                        "reset landing confirmed": "重置已确认到账", "high forecast probability": "预测概率较高",
                        "fresh reset talk": "出现新的重置讨论", "active tease": "出现有效预告",
                        "undated commitment": "公告尚无目标时间", "leading signal": "领先信号（仅供参考）"}
        parts.append("原因：" + "、".join(reason_names.get(reason, reason) for reason in snapshot["reasons"]))
    if snapshot["target_time"]:
        target = snapshot["target_time"]
        secs = target["countdown_seconds"]
        latest_prefix = "最晚" if target.get("target_kind") == "deadline" else "目标"
        parts.append("{}：{}小时{}分（UTC {} / 柏林 {}）{}".format(
            latest_prefix, secs // 3600, secs % 3600 // 60,
            target["utc"], target["local"], target.get("label") or ""))
    probs = snapshot["probabilities"]
    def show_probability(value):
        return "{:.1f}%".format(value) if isinstance(value, (int, float)) and math.isfinite(value) else "暂无"
    family_parts = []
    for family, values in probs["families"].items():
        family_parts.append("{} 24h={} 48h={}".format(
            family, show_probability(values.get("p24")), show_probability(values.get("p48"))))
    parts.append("概率：" + ("；".join(family_parts) if family_parts else "暂无"))
    for key in ("gemini", "antigravity", "claude"):
        value = probs.get(key)
        if isinstance(value, dict):
            parts.append("{} 24h={} 48h={}".format(
                key, show_probability(value.get("p24")), show_probability(value.get("p48"))))
    for key in ("5h", "7d"):
        value = snapshot["local_quota"].get(key)
        if value:
            reset_time = value.get("resets_at_utc") or "暂无"
            parts.append("本地{} 已用 {:.0f}%（重置时间 {}；数据年龄 {} 分）".format(
                key, value["used_percent"], reset_time, value["age_seconds"] // 60))
    source_states = ["{}:{}".format(name, "正常" if item["status"] == "ok"
                                     else "异常(" + item.get("reason", "degraded") + ")")
                     for name, item in snapshot["sources"].items()]
    parts.append("来源：" + "、".join(source_states))
    for signal in snapshot["signals"][:4]:
        parts.append("{}：「{}」".format(signal["kind"], signal["quoted_source_text"]))
    if snapshot["links"]:
        parts.append("链接：" + " ".join(snapshot["links"][:5]))
    return "\n".join(parts)


def _ack(state_path, event_id):
    with open(state_path + ".lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state, _ = load_state(state_path)
        for event in state["events"]:
            if event.get("id") == event_id:
                event["ack_at"] = iso(dt.datetime.now(UTC))
                atomic_json(state_path, state)
                return True
    return False


def run(args):
    now = parse_time(args.now) if args.now else dt.datetime.now(UTC)
    if now is None:
        raise ValueError("--now must be an ISO date-time")
    if args.ack:
        state_dir = os.path.expanduser(args.state_dir)
        os.makedirs(state_dir, exist_ok=True)
        return 0 if _ack(os.path.join(state_dir, "state.json"), args.ack) else 1

    raw = fetch_all()
    parsed, statuses = normalize_sources(raw, now)
    quota, local_error = read_local_quota()
    if local_error:
        statuses["local"] = {"status": "degraded", "family": "E", "reason": local_error}
    else:
        statuses["local"] = {"status": "ok", "family": "E"}
    web_down = not any(item["status"] == "ok" for name, item in statuses.items() if name != "local")
    all_down = not any(item["status"] == "ok" for item in statuses.values())
    state_dir = os.path.expanduser(args.state_dir)
    state_path = os.path.join(state_dir, "state.json")
    if args.precheck:
        os.makedirs(state_dir, exist_ok=True)
        with open(state_path + ".lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state, cold = load_state(state_path)
            events, means = _candidate_events(parsed, state, now, cold, quota)
            event = None if all_down else choose_event(events, state, now)
            assessment = _assessment(parsed, events, means, now)
            state["last_precheck_decision"] = {
                "decision": "ERROR" if all_down else "FIRED" if event else "QUIET",
                "tier": event["tier"] if event else "QUIET",
                "event_id": event.get("id") if event else None,
                "at": iso(now),
            }
            snapshot_quota = _preferred_local_record(quota, state)
            latest = _safe_snapshot(parsed, statuses, state, event, means, snapshot_quota, now, assessment)
            atomic_json(os.path.join(state_dir, "latest.json"), latest)
            if event:
                atomic_json(os.path.join(state_dir, "snapshot.json"), latest)
            if not (cold and web_down):  # an empty baseline would make old tweets look new next time
                atomic_json(state_path, state)
        if all_down:
            print("tibo-forecast: all sources degraded", file=sys.stderr)
            return 1
        if web_down:
            print("tibo-forecast: all web sources degraded", file=sys.stderr)
        return 0 if event else 1

    state = read_state_readonly(state_path) if args.json or args.summary else default_state()
    events, means = _candidate_events(parsed, state, now, not bool(state.get("resets")), quota)
    assessment = _assessment(parsed, events, means, now)
    snapshot_quota = _preferred_local_record(quota, state)
    snapshot = _safe_snapshot(parsed, statuses, state, None, means, snapshot_quota, now, assessment)
    if args.json:
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    else:
        print(_summary(snapshot))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--summary", action="store_true", help="print compact Chinese summary")
    modes.add_argument("--json", action="store_true", help="print a JSON snapshot without changing state")
    modes.add_argument("--precheck", action="store_true", help="write snapshot and return wake/no-wake exit status")
    modes.add_argument("--ack", metavar="EVENT_ID", help="acknowledge an event")
    parser.add_argument("--state-dir", default="~/.local/state/tibo-forecast")
    parser.add_argument("--now", help="override current time (ISO-8601; tests)")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except Exception as exc:
        print("tibo-forecast: " + clean_text(exc, 180), file=sys.stderr)
        return 1 if args.precheck or args.ack else 2


if __name__ == "__main__":
    sys.exit(main())
