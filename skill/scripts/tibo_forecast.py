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
import sys
import tempfile
import threading
import time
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
    "quotareset": ("B", "https://quotareset.net/feed.xml", "xml"),
    "whenreset": ("C", "https://whenreset.online/api/dashboard", "json"),
    "whenreset-feed": ("C", "https://whenreset.online/feeds/codex.atom", "xml"),
    "tweets": ("D", "https://raw.githubusercontent.com/zarazhangrui/follow-builders/main/feed-x.json", "json"),
    "openai-status": ("B", "https://status.openai.com/api/v2/summary.json", "json"),
    "openai-news": ("B", "https://openai.com/news/rss.xml", "xml"),
}


def parse_time(value):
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
    text = str(value or "")
    text = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)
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


def _fetch_one(item):
    key, (_, url, kind) = item
    started = time.monotonic()
    try:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        with urllib.request.urlopen(request, timeout=10) as response:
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


def _probability(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if not math.isfinite(value):
        return None
    if value < 0:
        return None
    if value <= 1:
        value *= 100
    return min(100.0, float(value))


def _get_any(mapping, *keys):
    for key in keys:
        if isinstance(mapping, dict) and mapping.get(key) is not None:
            return mapping[key]
    return None


def normalize_sources(raw, now):
    statuses = {}
    parsed = {
        "families": {}, "targets": [], "resets": {}, "tweets": [],
        "recent_resets": [], "reset_talks": [], "latest_tweet": None,
        "tease": False, "gemini": None, "antigravity": None, "claude": None,
        "signals": [], "links": [],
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
        target = parse_time(((official.get("window") or {}).get("target_at")))
        score = _get_any(signal, "value")
        if score is None:
            score = _get_any((official.get("score") or {}), "value")
        if target:
            parsed["targets"].append({"target": target, "tweet_id": str(official.get("tweet_id") or ""),
                                      "mode": base.get("mode"), "score": score,
                                      "link": valid_link(official.get("url")), "source": "codex-reset"})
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
    if scheduled_time and str(scheduled.get("status", "")).lower() in ("scheduled", "announced", "active"):
        parsed["targets"].append({"target": scheduled_time, "tweet_id": str(scheduled.get("id") or ""),
                                  "mode": "announced", "score": None,
                                  "link": valid_link(((scheduled.get("source") or {}).get("url"))),
                                  "source": "codex-resets"})
    watch = status_data.get("active_watch")
    if watch:
        parsed["signals"].append({"kind": "active_watch", "text": clean_text(
            _get_any(watch, "text", "summary") or "Codex reset watch active"), "link": "https://codex-resets.com/"})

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
                probability = _probability(_get_any(window, "adjusted", "baseline"))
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
                probability = _probability(_get_any(window, "adjusted", "baseline"))
                if days == 1:
                    p24 = probability
                elif days == 2:
                    p48 = probability
            parsed[platform_id] = {"p24": p24, "p48": p48}
        if platform_id in ("codex", "gemini", "antigravity", "claude"):
            status_probs = {}
            for window in forecast.get("windows") or []:
                days = window.get("days")
                probability = _probability(_get_any(window, "adjusted", "baseline"))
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
                parsed["links"].append(valid_link(tweet.get("url")))
                if match and now - created <= dt.timedelta(hours=24) and created <= now:
                    parsed["signals"].append({"kind": "tweet", "text": text,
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
                        parsed["signals"].append({"kind": "tweet", "text": text,
                                                  "link": valid_link(item.get("link"))})

    openai_status = decoded.get("openai-status") or {}
    incidents = openai_status.get("incidents") or []
    for incident in incidents[:10]:
        if isinstance(incident, dict):
            title = clean_text(incident.get("name", ""))
            if title:
                parsed["signals"].append({"kind": "incident", "text": title,
                                          "link": "https://status.openai.com/"})
    news = decoded.get("openai-news")
    if news is not None:
        for item in _atom_entries(news)[:10]:
            title = clean_text(item.get("title", ""))
            if title and any(word in title.lower() for word in ("codex", "gpt-", "chatgpt")):
                parsed["signals"].append({"kind": "model_news", "text": title,
                                          "link": valid_link(item.get("link"))})
    parsed["links"] = sorted(set(link for link in parsed["links"] if link))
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
    except OSError as exc:
        return None, "unable to scan local session files"
    if not files:
        return None, "no session files"
    files.sort(reverse=True)
    quota = {}
    for mtime, path in files[:80]:
        try:
            with open(path, "rb") as stream:
                stream.seek(0, os.SEEK_END)
                end = stream.tell()
                stream.seek(max(0, end - 2 * 1024 * 1024))
                tail = stream.read().decode("utf-8", "replace")
            file_quota = {}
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
                if not isinstance(limits, dict):
                    continue
                stamp = parse_time(_get_any(record, "timestamp", "created_at")) or dt.datetime.fromtimestamp(mtime, UTC)
                for key, label in (("primary", "5h"), ("secondary", "7d")):
                    row = limits.get(key)
                    if not isinstance(row, dict):
                        continue
                    used = row.get("used_percent")
                    reset = parse_time(row.get("resets_at"))
                    if isinstance(used, (int, float)) and 0 <= used <= 100:
                        file_quota.setdefault(label, {"used_percent": float(used),
                                                      "resets_at": reset, "observed": stamp})
            for label, value in file_quota.items():
                quota.setdefault(label, value)
            if len(quota) == 2:
                return quota, None
        except OSError:
            continue
    return (quota or None), None


def default_state():
    return {"version": 1, "resets": {}, "tweets": [], "commitments": {},
            "last_a": None, "local": {}, "events": [], "landed": [],
            "last_precheck_decision": None}


def load_state(path):
    if not os.path.exists(path):
        return default_state(), True
    try:
        with open(path, "r", encoding="utf-8") as stream:
            state = json.load(stream)
        if not isinstance(state, dict) or state.get("version") != 1:
            raise ValueError("unsupported state format")
        for key, default in default_state().items():
            state.setdefault(key, default)
        if (not isinstance(state["resets"], dict) or not isinstance(state["tweets"], list) or
                not all(isinstance(item, str) for item in state["tweets"]) or
                not isinstance(state["commitments"], dict) or
                not all(isinstance(item, dict) for item in state["commitments"].values()) or
                not isinstance(state["local"], dict) or
                not all(isinstance(item, dict) for item in state["local"].values()) or
                not isinstance(state["events"], list) or not all(isinstance(item, dict) for item in state["events"]) or
                not isinstance(state["landed"], list) or not all(isinstance(item, str) for item in state["landed"])):
            raise ValueError("invalid state fields")
        return state, False
    except (OSError, ValueError, TypeError):
        aside = path + ".corrupt-" + str(int(time.time()))
        os.replace(path, aside)
        return default_state(), True


def read_state_readonly(path):
    try:
        with open(path, "r", encoding="utf-8") as stream:
            state = json.load(stream)
        if not isinstance(state, dict) or state.get("version") != 1:
            return default_state()
        for key, value in default_state().items():
            state.setdefault(key, value)
        if (not isinstance(state["resets"], dict) or not isinstance(state["tweets"], list) or
                not all(isinstance(item, str) for item in state["tweets"]) or
                not isinstance(state["commitments"], dict) or
                not all(isinstance(item, dict) for item in state["commitments"].values()) or
                not isinstance(state["local"], dict) or
                not all(isinstance(item, dict) for item in state["local"].values()) or
                not isinstance(state["events"], list) or not all(isinstance(item, dict) for item in state["events"]) or
                not isinstance(state["landed"], list) or not all(isinstance(item, str) for item in state["landed"])):
            return default_state()
        return state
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


def _local_landing(quota, previous, now):
    if not quota:
        return None
    current = quota.get("5h")
    old = previous.get("5h")
    if not current or not old:
        return None
    old_reset = parse_time(old.get("resets_at"))
    old_used = old.get("used_percent")
    used = current.get("used_percent")
    if (old_reset and old_reset > now and isinstance(old_used, (int, float))
            and isinstance(used, (int, float)) and old_used - used >= 20):
        return {"time": current.get("observed") or now, "source": "local"}
    return None


def _candidate_events(parsed, state, now, cold, local_quota):
    events = []
    new_commitments = set()
    for candidate in parsed["targets"]:
        target = candidate["target"]
        score = candidate.get("score")
        qualifies = candidate.get("mode") == "announced" or (
            isinstance(score, (int, float)) and score >= 70)
        if qualifies and now < target <= now + dt.timedelta(hours=36):
            key = _find_commitment(state, target, candidate.get("tweet_id"))
            commitment = state["commitments"].get(key, {})
            reminder = target - now < dt.timedelta(hours=3)
            if not commitment.get("fired") and key not in new_commitments:
                events.append({"tier": "S", "key": key, "reason": "scheduled reset",
                               "target": target, "tweet_id": candidate.get("tweet_id"),
                               "initial_reminder": reminder})
                new_commitments.add(key)
            elif (commitment.get("fired") and reminder and not commitment.get("reminder")
                  and key + ":reminder" not in new_commitments):
                events.append({"tier": "S", "key": key + ":reminder", "reason": "reset under 3 hours",
                               "target": target, "tweet_id": candidate.get("tweet_id")})
                new_commitments.add(key + ":reminder")

    resets = parsed.get("resets") or {}
    new_resets = []
    for family, when in resets.items():
        previous = parse_time((state.get("resets") or {}).get(family))
        if when and previous and when > previous:
            new_resets.append((family, when))
    local = _local_landing(local_quota, state.get("local") or {}, now)
    landed_time = None
    if local:
        landed_time = local["time"]
    else:
        for i, (_, left) in enumerate(new_resets):
            for _, right in new_resets[i + 1:]:
                if abs((left - right).total_seconds()) <= 3 * 3600:
                    landed_time = max(left, right)
                    break
            if landed_time:
                break
    if landed_time:
        key = "reset:" + iso(landed_time)
        seen = set(state.get("landed", []))
        event_id = "c:" + re.sub(r"[^a-zA-Z0-9:_-]", "-", key)[:100]
        pending = any(item.get("id") == event_id and not item.get("ack_at") for item in state["events"])
        if key not in seen or pending:
            events.append({"tier": "C", "key": key, "reason": "reset landing confirmed",
                           "target": landed_time})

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
    if (probability_trigger or tease or new_tweets) and (cooldown_ok or new_tweets):
        events.append({"tier": "A", "key": "tweet:" + new_tweets[0]["id"] if new_tweets else
                       "period:" + str(int(now.timestamp()) // (5 * 3600)),
                       "reason": "fresh reset talk" if new_tweets else
                       "high forecast probability" if probability_trigger else "active tease"})
    b_signal = next((signal for signal in parsed.get("signals", [])
                     if signal.get("kind") in ("incident", "model_news")), None)
    if b_signal:
        events.append({"tier": "B", "key": "b:" + b_signal["kind"] + ":" + b_signal.get("text", "")[:80],
                       "reason": "leading signal"})
    if cold:
        state["resets"] = {family: iso(when) for family, when in resets.items()}
    else:
        for family, when in resets.items():
            previous = parse_time((state.get("resets") or {}).get(family))
            if previous is None or when > previous:
                state.setdefault("resets", {})[family] = iso(when)
    state["tweets"] = sorted(set(state.get("tweets", []) + [t["id"] for t in parsed.get("tweets", [])]))[-250:]
    if local_quota:
        state["local"] = {key: {"used_percent": item["used_percent"], "resets_at": iso(item["resets_at"]),
                                "observed": iso(item["observed"])}
                          for key, item in local_quota.items()}
    state["events"] = state["events"][-100:]
    state["landed"] = state.get("landed", [])[-100:]
    state["commitments"] = dict(list(state["commitments"].items())[-100:])
    return events, {"mean24": mean24, "mean48": mean48}


def _event_id(event):
    return event["tier"].lower() + ":" + re.sub(r"[^a-zA-Z0-9:_-]", "-", str(event["key"]))[:100]


def choose_event(events, state, now):
    rank = {"S": 0, "C": 1, "A": 2, "B": 3}
    pending = []
    for previous in state["events"]:
        if previous.get("ack_at") or previous.get("attempts", 1) >= 3:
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
        fired.update({"id": event_id, "fired_at": iso(now), "attempts": 1, "ack_at": None})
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
        return fired
    return None


def _assessment(parsed, events, means, now):
    reasons = []
    target_time = None
    eligible = []
    for target in parsed["targets"]:
        when = target["target"]
        score = target.get("score")
        qualifies = target.get("mode") == "announced" or (
            isinstance(score, (int, float)) and score >= 70)
        if qualifies and now < when <= now + dt.timedelta(hours=36):
            eligible.append(target)
    if eligible:
        target_time = min(eligible, key=lambda row: row["target"])["target"]
        reasons.append("scheduled reset")
        if target_time - now < dt.timedelta(hours=3):
            reasons.append("reset under 3 hours")
        return "S", reasons, target_time
    confirmed = next((event for event in events if event["tier"] == "C"), None)
    if confirmed:
        return "C", [confirmed["reason"]], confirmed.get("target")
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
    for key, item in (quota or {}).items():
        local_quota[key] = {"used_percent": item.get("used_percent"),
                            "resets_at_utc": iso(item.get("resets_at")),
                            "age_seconds": max(0, int((now - item["observed"]).total_seconds()))}
    safe_signals = []
    for signal in parsed["signals"]:
        safe_signals.append({"kind": clean_text(signal.get("kind"), 40),
                             "quoted_source_text": clean_text(signal.get("text")),
                             "link": valid_link(signal.get("link"))})
    tier, reasons, target = assessment
    target_summary = None
    if target:
        target_summary = {"utc": iso(target), "local": target.astimezone(BERLIN).isoformat(),
                          "countdown_seconds": int((target - now).total_seconds())}
    recent_resets = sorted(parsed.get("recent_resets", []), key=lambda row: row["time"], reverse=True)[:10]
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
        "signals": safe_signals[:30], "links": sorted(set(
            valid_link(x) for x in parsed["links"] if valid_link(x))),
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
                        "leading signal": "领先信号（仅供参考）"}
        parts.append("原因：" + "、".join(reason_names.get(reason, reason) for reason in snapshot["reasons"]))
    if snapshot["target_time"]:
        target = snapshot["target_time"]
        secs = target["countdown_seconds"]
        parts.append("倒计时：{}小时{}分（UTC {} / 柏林 {}）".format(
            secs // 3600, secs % 3600 // 60, target["utc"], target["local"]))
    probs = snapshot["probabilities"]
    family_parts = []
    for family, values in probs["families"].items():
        family_parts.append("{} 24h={} 48h={}".format(family, values.get("p24"), values.get("p48")))
    parts.append("概率：" + ("；".join(family_parts) if family_parts else "暂无"))
    for key in ("gemini", "antigravity"):
        value = probs.get(key)
        if value:
            parts.append("{} 24h={} 48h={}".format(key, value.get("p24"), value.get("p48")))
    for key in ("5h", "7d"):
        value = snapshot["local_quota"].get(key)
        if value:
            parts.append("本地{}额度 {:.0f}%（数据年龄 {} 分）".format(
                key, value["used_percent"], value["age_seconds"] // 60))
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
            latest = _safe_snapshot(parsed, statuses, state, event, means, quota, now, assessment)
            atomic_json(os.path.join(state_dir, "latest.json"), latest)
            if event:
                atomic_json(os.path.join(state_dir, "snapshot.json"), latest)
            atomic_json(state_path, state)
        if all_down:
            print("tibo-forecast: all sources degraded", file=sys.stderr)
            return 1
        return 0 if event else 1

    state = read_state_readonly(state_path) if args.json else default_state()
    events, means = _candidate_events(parsed, state, now, not bool(state.get("resets")), quota)
    assessment = _assessment(parsed, events, means, now)
    snapshot = _safe_snapshot(parsed, statuses, state, None, means, quota, now, assessment)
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
