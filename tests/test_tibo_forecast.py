import argparse
import concurrent.futures
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import tempfile
import threading
import unittest
from unittest import mock
import xml.etree.ElementTree as ET


SCRIPT = os.path.join(os.path.dirname(__file__), "..", "skill", "scripts", "tibo_forecast.py")
SPEC = importlib.util.spec_from_file_location("tibo_forecast", SCRIPT)
forecast = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(forecast)
UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


def read_fixture(name, xml=False):
    path = os.path.join(os.path.dirname(__file__), "fixtures", name)
    with open(path, "rb") as stream:
        data = stream.read()
    return ET.fromstring(data) if xml else json.loads(data.decode("utf-8"))


def parsed(**overrides):
    value = {
        "families": {}, "targets": [], "resets": {}, "tweets": [], "tease": False,
        "gemini": None, "antigravity": None, "claude": None, "signals": [], "links": [],
        "link_items": [], "recent_resets": [], "reset_talks": [], "latest_tweet": None,
    }
    value.update(overrides)
    return value


class TierTests(unittest.TestCase):
    def candidate(self, p, state=None, cold=False, quota=None, now=NOW):
        state = state or forecast.default_state()
        return forecast._candidate_events(p, state, now, cold, quota)[0], state

    def test_scheduled_target_boundaries_and_missing_or_past_time(self):
        target = NOW + dt.timedelta(hours=36)
        p = parsed(targets=[{"target": target, "tweet_id": "t1", "mode": "announced"}])
        events, _ = self.candidate(p, cold=True)
        self.assertEqual([e["tier"] for e in events], ["S"])
        for target in (NOW, NOW - dt.timedelta(seconds=1), NOW + dt.timedelta(hours=36, seconds=1)):
            events, _ = self.candidate(parsed(targets=[{"target": target, "mode": "announced"}]), cold=True)
            self.assertEqual(events, [])
        events, _ = self.candidate(parsed(), cold=True)
        self.assertEqual(events, [])

    def test_signal_score_needs_target(self):
        no_target = parsed()
        events, _ = self.candidate(no_target)
        self.assertEqual(events, [])
        target = NOW + dt.timedelta(hours=2)
        events, _ = self.candidate(parsed(targets=[{"target": target, "score": 70}]))
        self.assertEqual(events[0]["tier"], "S")

    def test_announced_commitment_without_target_fires_once_as_a(self):
        p = parsed(targets=[{"target": None, "tweet_id": "no-time", "mode": "announced"}])
        events, state = self.candidate(p)
        self.assertEqual([(event["tier"], event["reason"]) for event in events],
                         [("A", "undated commitment")])
        forecast.choose_event(events, state, NOW)
        events, _ = self.candidate(p, state, now=NOW + dt.timedelta(minutes=15))
        self.assertEqual(len(events), 1)
        self.assertIsNone(forecast.choose_event(events, state, NOW + dt.timedelta(minutes=15)))

        duplicate = parsed(targets=[
            {"target": None, "tweet_id": "same", "mode": "announced"},
            {"target": NOW + dt.timedelta(hours=2), "tweet_id": "same", "mode": "announced"},
        ])
        events, _ = self.candidate(duplicate, cold=True)
        self.assertEqual([event["tier"] for event in events], ["S"])

    def test_source_dedup_and_single_three_hour_reminder(self):
        target = NOW + dt.timedelta(hours=4)
        p = parsed(targets=[
            {"target": target, "tweet_id": "same", "mode": "announced"},
            {"target": target + dt.timedelta(minutes=30), "tweet_id": "same", "mode": "announced"},
        ])
        events, state = self.candidate(p, cold=True)
        self.assertEqual(len(events), 1)
        forecast.choose_event(events, state, NOW)
        state["events"][0]["ack_at"] = forecast.iso(NOW)
        self.assertEqual(len(state["commitments"]), 1)
        events, _ = self.candidate(p, state, now=target - dt.timedelta(hours=3))
        self.assertEqual(events, [])
        events, _ = self.candidate(p, state, now=target - dt.timedelta(hours=2, minutes=59))
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["key"].endswith(":reminder"))
        forecast.choose_event(events, state, target - dt.timedelta(hours=2, minutes=59))
        events, _ = self.candidate(p, state, now=target - dt.timedelta(hours=1))
        self.assertEqual(events, [])

    def test_c_landing_requires_independent_new_agreement(self):
        state = forecast.default_state()
        state["resets"] = {"A": "2026-12-24T00:00:00Z", "C": "2026-12-24T00:00:00Z"}
        p = parsed(resets={
            "A": NOW - dt.timedelta(minutes=20),
            "C": NOW + dt.timedelta(hours=2, minutes=40),
        })
        events, _ = self.candidate(p, state)
        self.assertEqual([e["tier"] for e in events], ["C"])
        p["resets"]["C"] = NOW + dt.timedelta(hours=3, minutes=1)
        events, _ = self.candidate(p, state)
        self.assertEqual(events, [])

    def test_local_landing_and_normal_window_rollover(self):
        previous = {"observed": NOW - dt.timedelta(minutes=1),
                    "5h": {"used_percent": 80, "resets_at": NOW + dt.timedelta(hours=1)},
                    "7d": {"used_percent": 30, "resets_at": NOW + dt.timedelta(days=1)}}
        new = {"observed": NOW,
               "5h": {"used_percent": 25, "resets_at": NOW + dt.timedelta(hours=6)},
               "7d": {"used_percent": 30, "resets_at": NOW + dt.timedelta(days=2)}}
        self.assertEqual(forecast._local_landing(new, previous)["window"], "5h")
        previous["7d"]["used_percent"] = 60
        new["5h"]["used_percent"] = 80
        new["7d"]["used_percent"] = 52
        self.assertEqual(forecast._local_landing(new, previous)["window"], "7d")

    def test_normal_5h_rollover_uses_new_record_timestamp(self):
        previous = {"observed": "2026-12-26T16:30:00Z",
                    "5h": {"used_percent": 48, "resets_at": "2026-12-26T16:31:32Z"},
                    "7d": {"used_percent": 9, "resets_at": "2027-01-01T00:00:00Z"}}
        new = {"observed": "2026-12-26T16:31:37Z",
               "5h": {"used_percent": 0, "resets_at": "2026-12-26T21:31:37Z"},
               "7d": {"used_percent": 9, "resets_at": "2027-01-01T00:00:00Z"}}
        self.assertIsNone(forecast._local_landing(new, previous))
        self.assertIsNone(forecast._local_landing(previous, new))

    def test_stale_local_record_does_not_replace_stored_quota_or_fire(self):
        state = forecast.default_state()
        state["local"] = {
            "observed": forecast.iso(NOW),
            "5h": {"used_percent": 85, "resets_at": forecast.iso(NOW + dt.timedelta(hours=1))},
            "7d": {"used_percent": 30, "resets_at": forecast.iso(NOW + dt.timedelta(days=1))},
        }
        stale = {
            "observed": NOW - dt.timedelta(minutes=1),
            "5h": {"used_percent": 10, "resets_at": NOW + dt.timedelta(hours=1)},
            "7d": {"used_percent": 10, "resets_at": NOW + dt.timedelta(days=1)},
        }
        events, _ = self.candidate(parsed(), state, quota=stale)
        self.assertFalse(any(event["tier"] == "C" for event in events))
        self.assertEqual(state["local"]["5h"]["used_percent"], 85)

    def test_local_quota_reader_reads_recent_rate_limits_without_session_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "session.jsonl")
            record = {
                "timestamp": forecast.iso(NOW),
                "payload": {"type": "token_count", "info": {"rate_limits": {
                    "primary": {"used_percent": 55, "resets_at": int((NOW + dt.timedelta(hours=1)).timestamp())},
                    "secondary": {"used_percent": 20, "resets_at": int((NOW + dt.timedelta(days=2)).timestamp())},
                    "limit_id": "codex",
                }}},
                "sensitive_session_text": "must not appear in output",
            }
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(record) + "\n")
            quota, error = forecast.read_local_quota(tmp)
            self.assertIsNone(error)
            self.assertEqual(quota["5h"]["used_percent"], 55)
            self.assertEqual(quota["7d"]["used_percent"], 20)
            self.assertEqual(quota["observed"], NOW)
            snapshot = forecast._safe_snapshot(parsed(), {}, forecast.default_state(), None,
                                                {"mean24": None, "mean48": None}, quota, NOW,
                                                ("QUIET", [], None))
            self.assertNotIn("sensitive_session_text", json.dumps(snapshot))

    def test_local_reader_uses_latest_timestamp_codex_record_as_a_unit(self):
        def make_record(stamp, limit_id, five, seven):
            return {"timestamp": forecast.iso(stamp), "payload": {"info": {"rate_limits": {
                "limit_id": limit_id,
                "primary": {"used_percent": five, "resets_at": forecast.iso(stamp + dt.timedelta(hours=1))},
                "secondary": {"used_percent": seven, "resets_at": forecast.iso(stamp + dt.timedelta(days=1))},
            }}}}
        with tempfile.TemporaryDirectory() as tmp:
            newest_file = os.path.join(tmp, "newest-mtime.jsonl")
            older_file = os.path.join(tmp, "older-mtime.jsonl")
            with open(newest_file, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(make_record(NOW - dt.timedelta(hours=2), "codex", 70, 8)) + "\n")
            with open(older_file, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(make_record(NOW, "codex", 48, 9)) + "\n")
                stream.write(json.dumps(make_record(NOW + dt.timedelta(minutes=1), "premium", 1, 2)) + "\n")
            os.utime(newest_file, (NOW.timestamp() + 1000, NOW.timestamp() + 1000))
            os.utime(older_file, (NOW.timestamp() - 1000, NOW.timestamp() - 1000))
            quota, error = forecast.read_local_quota(tmp)
            self.assertIsNone(error)
            self.assertEqual(quota["observed"], NOW)
            self.assertEqual((quota["5h"]["used_percent"], quota["7d"]["used_percent"]), (48, 9))

    def test_probability_boundaries_average_only_available_families(self):
        for p24, p48, expected in ((40, 0, True), (0, 65, True), (39, 64, False)):
            p = parsed(families={"A": {"p24": p24, "p48": p48}})
            events, _ = self.candidate(p)
            self.assertEqual(any(e["tier"] == "A" for e in events), expected)
        p = parsed(families={"A": {"p24": 80, "p48": None},
                             "C": {"p24": 0, "p48": None}})
        events, _ = self.candidate(p)
        self.assertEqual([e["tier"] for e in events], ["A"])

    def test_source_probability_units_do_not_turn_one_percent_into_one_hundred(self):
        direct = read_fixture("codex-reset.json")
        direct["probabilities"]["rounded_24h"] = 1
        direct["probabilities"]["rounded_48h"] = 1
        tibo = {"data": {"within24h": 1, "within48h": 1, "lastResetAt": "2026-12-25T00:00:00Z"}}
        dashboard = read_fixture("whenreset-dashboard.json")
        dashboard["platforms"][0]["forecast"]["windows"][0]["adjusted"] = 0.01
        dashboard["platforms"][0]["forecast"]["windows"][1]["adjusted"] = 0.01
        raw = {
            "codex-reset": {"ok": True, "data": direct, "url": forecast.SOURCES["codex-reset"][1]},
            "tiboreset": {"ok": True, "data": tibo, "url": forecast.SOURCES["tiboreset"][1]},
            "whenreset": {"ok": True, "data": dashboard, "url": forecast.SOURCES["whenreset"][1]},
        }
        normalized, _ = forecast.normalize_sources(raw, NOW)
        self.assertEqual(normalized["families"]["A"], {"p24": 1.0, "p48": 1.0})
        self.assertEqual(normalized["families"]["C"]["p24"], 1.0)
        events, _ = self.candidate(normalized, cold=True)
        self.assertFalse(any(event["tier"] == "A" for event in events))

    def test_reset_family_moves_can_confirm_across_checks_and_expire(self):
        state = forecast.default_state()
        state["resets"] = {"A": "2026-12-25T00:00:00Z", "C": "2026-12-25T00:00:00Z"}
        first = parsed(resets={"A": NOW, "C": forecast.parse_time("2026-12-25T00:00:00Z")})
        events, _ = self.candidate(first, state, now=NOW)
        self.assertFalse(any(event["tier"] == "C" for event in events))
        self.assertIn("A", state["reset_candidates"])
        second = parsed(resets={"A": NOW, "C": NOW + dt.timedelta(hours=2)})
        events, _ = self.candidate(second, state, now=NOW + dt.timedelta(minutes=30))
        self.assertTrue(any(event["tier"] == "C" for event in events))

        expired = forecast.default_state()
        expired["resets"] = {"A": "2026-12-25T00:00:00Z", "C": "2026-12-25T00:00:00Z"}
        self.candidate(first, expired, now=NOW)
        after_13h = NOW + dt.timedelta(hours=13)
        later = parsed(resets={"A": NOW, "C": NOW + dt.timedelta(hours=2)})
        events, _ = self.candidate(later, expired, now=after_13h)
        self.assertFalse(any(event["tier"] == "C" for event in events))

    def test_family_b_history_only_counts_explicit_landed_entries(self):
        raw = {
            "codex-resets": {"ok": True, "data": read_fixture("codex-resets.json"),
                             "url": forecast.SOURCES["codex-resets"][1]},
            "codex-resets-history": {"ok": True, "data": read_fixture("codex-resets-history.json"),
                                     "url": forecast.SOURCES["codex-resets-history"][1]},
        }
        normalized, _ = forecast.normalize_sources(raw, NOW)
        self.assertEqual(normalized["resets"]["B"], forecast.parse_time("2026-12-19T22:21:11Z"))
        self.assertFalse(forecast._is_landed_reset(
            "Mostly propagated. Second reset landing tomorrow by 4pm PST."))
        self.assertTrue(forecast._is_landed_reset("Codex usage limits have been reset."))
        state = forecast.default_state()
        state["resets"] = {"A": "2026-12-18T20:00:00Z", "B": "2026-12-18T20:00:00Z"}
        normalized["resets"]["A"] = forecast.parse_time("2026-12-19T21:00:00Z")
        events, _ = self.candidate(normalized, state, now=NOW)
        self.assertTrue(any(event["tier"] == "C" for event in events))

    def test_landing_dedupes_local_and_family_confirmation_within_three_hours(self):
        state = forecast.default_state()
        state["resets"] = {"A": "2026-12-25T00:00:00Z", "C": "2026-12-25T00:00:00Z"}
        state["local"] = {
            "observed": forecast.iso(NOW - dt.timedelta(minutes=1)),
            "5h": {"used_percent": 85, "resets_at": forecast.iso(NOW + dt.timedelta(hours=1))},
            "7d": {"used_percent": 30, "resets_at": forecast.iso(NOW + dt.timedelta(days=1))},
        }
        quota = {
            "observed": NOW,
            "5h": {"used_percent": 40, "resets_at": NOW + dt.timedelta(hours=5)},
            "7d": {"used_percent": 30, "resets_at": NOW + dt.timedelta(days=2)},
        }
        events, _ = self.candidate(parsed(), state, quota=quota)
        landed = forecast.choose_event(events, state, NOW)
        self.assertEqual(landed["tier"], "C")
        later = parsed(resets={"A": NOW + dt.timedelta(minutes=30), "C": NOW + dt.timedelta(hours=1)})
        state["resets"] = {"A": forecast.iso(NOW - dt.timedelta(days=1)),
                           "C": forecast.iso(NOW - dt.timedelta(days=1))}
        events, _ = self.candidate(later, state, now=NOW + dt.timedelta(hours=1))
        self.assertFalse(any(event["tier"] == "C" for event in events))

    def test_five_hour_cooldown_and_b_signal_never_wakes(self):
        state = forecast.default_state()
        state["last_a"] = forecast.iso(NOW - dt.timedelta(hours=4))
        events, _ = self.candidate(parsed(tease=True), state)
        self.assertEqual(events, [])
        events, _ = self.candidate(parsed(tease=True), state, now=NOW + dt.timedelta(hours=1))
        self.assertEqual(events[0]["tier"], "A")
        b_only = parsed(signals=[{"kind": "incident", "text": "API incident"}])
        events, _ = self.candidate(b_only, cold=True)
        self.assertEqual([event["tier"] for event in events], ["B"])
        self.assertIsNone(forecast.choose_event(events, forecast.default_state(), NOW))

    def test_tease_and_tweet_cooldown_exception(self):
        state = forecast.default_state()
        state["last_a"] = forecast.iso(NOW - dt.timedelta(hours=1))
        events, _ = self.candidate(parsed(tease=True), state)
        self.assertEqual(events, [])
        tweet = {"id": "new", "created": NOW - dt.timedelta(minutes=10),
                 "keyword": True, "text": "quota reset", "url": "https://x.com/test"}
        events, _ = self.candidate(parsed(tweets=[tweet]), state)
        self.assertEqual(events[0]["tier"], "A")
        self.assertIn("new", events[0]["key"])

    def test_cold_start_baselines_old_resets_and_tweets_but_fires_s(self):
        target = NOW + dt.timedelta(hours=5)
        old_tweet = {"id": "old", "created": NOW - dt.timedelta(hours=4),
                     "keyword": True, "text": "reset", "url": None}
        p = parsed(resets={"A": NOW - dt.timedelta(days=1)}, tweets=[old_tweet],
                   families={"A": {"p24": 5, "p48": 10}},
                   targets=[{"target": target, "tweet_id": "schedule", "mode": "announced"}])
        events, state = self.candidate(p, cold=True)
        self.assertEqual([e["tier"] for e in events], ["S"])
        self.assertEqual(state["resets"]["A"], forecast.iso(NOW - dt.timedelta(days=1)))
        self.assertIn("old", state["tweets"])

    def test_tease_latest_reset_does_not_count_as_confirmed(self):
        direct = read_fixture("codex-reset.json")
        dashboard = read_fixture("whenreset-dashboard.json")
        raw = {
            "codex-reset": {"ok": True, "data": direct, "url": "https://codex-reset.com/api/forecast"},
            "whenreset": {"ok": True, "data": dashboard, "url": "https://whenreset.online/api/dashboard"},
        }
        normalized, _ = forecast.normalize_sources(raw, NOW)
        self.assertEqual(set(normalized["resets"]), {"A", "C"})
        self.assertEqual(normalized["resets"]["A"], forecast.parse_time("2026-12-25T22:49:12Z"))
        state = forecast.default_state()
        state["resets"] = {"A": "2026-12-24T00:00:00Z", "C": "2026-12-24T00:00:00Z"}
        events, _ = forecast._candidate_events(normalized, state, NOW, False, None)
        self.assertFalse(any(event["tier"] == "C" for event in events))

    def test_ack_refire_after_45_minutes_at_most_twice(self):
        state = forecast.default_state()
        event = {"tier": "A", "key": "test", "reason": "test"}
        first = forecast.choose_event([event], state, NOW)
        self.assertEqual(first["attempts"], 1)
        self.assertIsNone(forecast.choose_event([event], state, NOW + dt.timedelta(minutes=44)))
        self.assertEqual(forecast.choose_event([], state, NOW + dt.timedelta(minutes=45))["attempts"], 2)
        self.assertEqual(forecast.choose_event([], state, NOW + dt.timedelta(minutes=90))["attempts"], 3)
        self.assertIsNone(forecast.choose_event([], state, NOW + dt.timedelta(minutes=135)))
        state["events"][0]["ack_at"] = forecast.iso(NOW + dt.timedelta(minutes=136))
        self.assertIsNone(forecast.choose_event([event], state, NOW + dt.timedelta(minutes=140)))

    def test_refire_stops_after_s_target_or_six_hours(self):
        state = forecast.default_state()
        scheduled = {"tier": "S", "key": "scheduled", "reason": "scheduled reset",
                     "target": NOW + dt.timedelta(hours=1), "tweet_id": "s1"}
        fired = forecast.choose_event([scheduled], state, NOW)
        self.assertEqual(fired["attempts"], 1)
        self.assertIsNone(forecast.choose_event([], state, NOW + dt.timedelta(hours=1, seconds=1)))

        other = forecast.default_state()
        event = {"tier": "A", "key": "old", "reason": "test"}
        forecast.choose_event([event], other, NOW)
        self.assertEqual(forecast.choose_event([], other, NOW + dt.timedelta(hours=6))["attempts"], 2)
        self.assertIsNone(forecast.choose_event([], other, NOW + dt.timedelta(hours=6, seconds=1)))

    def test_source_failures_and_malformed_payloads_are_independent(self):
        raw = {key: {"ok": False, "error": "offline", "url": url}
               for key, (_, url, _) in forecast.SOURCES.items()}
        raw["codex-reset"] = {"ok": True, "data": {"bad": True},
                              "url": forecast.SOURCES["codex-reset"][1]}
        _, statuses = forecast.normalize_sources(raw, NOW)
        self.assertEqual(statuses["codex-reset"]["status"], "degraded")
        self.assertEqual(statuses["whenreset"]["status"], "degraded")
        self.assertEqual(statuses["codex-reset"]["family"], "A")

    def test_total_source_failure_exits_quietly_with_stderr(self):
        statuses = {name: {"status": "degraded", "family": family, "reason": "offline"}
                    for name, (family, _, _) in forecast.SOURCES.items()}
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(precheck=True, ack=None, state_dir=tmp,
                                      now=forecast.iso(NOW), json=False)
            stderr = io.StringIO()
            with mock.patch.object(forecast, "fetch_all", return_value={}), \
                    mock.patch.object(forecast, "normalize_sources",
                                      return_value=(parsed(), statuses)), \
                    mock.patch.object(forecast, "read_local_quota", return_value=(None, "no files")), \
                    contextlib.redirect_stderr(stderr):
                self.assertEqual(forecast.run(args), 1)
            self.assertIn("all sources degraded", stderr.getvalue())
            self.assertTrue(os.path.exists(os.path.join(tmp, "latest.json")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "snapshot.json")))

    def test_live_fixtures_parse_probabilities_and_tweet(self):
        raw = {
            "codex-reset": {"ok": True, "data": read_fixture("codex-reset.json"),
                            "url": forecast.SOURCES["codex-reset"][1]},
            "codex-resets": {"ok": True, "data": read_fixture("codex-resets.json"),
                             "url": forecast.SOURCES["codex-resets"][1]},
            "codex-resets-history": {"ok": True, "data": read_fixture("codex-resets-history.json"),
                                     "url": forecast.SOURCES["codex-resets-history"][1]},
            "whenreset": {"ok": True, "data": read_fixture("whenreset-dashboard.json"),
                          "url": forecast.SOURCES["whenreset"][1]},
            "tweets": {"ok": True, "data": read_fixture("tweets.json"),
                       "url": forecast.SOURCES["tweets"][1]},
            "tibo-feed": {"ok": True, "data": read_fixture("tibo-feed.xml", True),
                          "url": forecast.SOURCES["tibo-feed"][1]},
        }
        parsed_result, statuses = forecast.normalize_sources(raw, NOW)
        self.assertEqual(parsed_result["families"]["A"]["p24"], 10)
        self.assertEqual(parsed_result["families"]["C"]["p48"], 16)
        self.assertEqual(parsed_result["gemini"]["p24"], 10)
        self.assertEqual(len(parsed_result["targets"]), 2)
        self.assertTrue(parsed_result["tweets"])
        self.assertEqual(statuses["tibo-feed"]["status"], "ok")

    def test_deadline_target_is_preserved_and_summary_says_latest(self):
        p = parsed(targets=[{
            "target": NOW + dt.timedelta(hours=4), "tweet_id": "deadline",
            "mode": "announced", "target_kind": "deadline", "label": "by 4 PM PT on Dec 26",
            "link": "https://x.com/thsottiaux/status/deadline",
        }])
        events, state = self.candidate(p, cold=True)
        means = {"mean24": None, "mean48": None}
        assessment = forecast._assessment(p, events, means, NOW)
        snapshot = forecast._safe_snapshot(p, {}, state, None, means, None, NOW, assessment)
        self.assertEqual(snapshot["target_time"]["target_kind"], "deadline")
        self.assertEqual(snapshot["target_time"]["label"], "by 4 PM PT on Dec 26")
        summary = forecast._summary(snapshot)
        self.assertIn("最晚", summary)
        self.assertIn("by 4 PM PT", summary)

    def test_openai_b_signals_require_recent_launch_or_unresolved_major_scoped_incident(self):
        status = {
            "status": {},
            "incidents": [
                {"name": "ChatGPT responses failing", "status": "investigating", "impact": "major"},
                {"name": "Codex is down", "status": "resolved", "impact": "critical"},
                {"name": "ChatGPT slow", "status": "monitoring", "impact": "minor"},
                {"name": "API outage", "status": "investigating", "impact": "critical"},
            ],
        }
        news = ET.fromstring("""<rss><channel>
          <item><title>Introducing GPT-7 for Codex</title><link>https://openai.com/gpt-7</link>
            <pubDate>Sat, 26 Dec 2026 06:00:00 GMT</pubDate></item>
          <item><title>New ChatGPT features</title><link>https://openai.com/features</link>
            <pubDate>Sat, 26 Dec 2026 06:00:00 GMT</pubDate></item>
          <item><title>GPT-6.2 launches</title><link>https://openai.com/gpt-62</link>
            <pubDate>Thu, 24 Dec 2026 09:00:00 GMT</pubDate></item>
        </channel></rss>""")
        raw = {
            "openai-status": {"ok": True, "data": status, "url": forecast.SOURCES["openai-status"][1]},
            "openai-news": {"ok": True, "data": news, "url": forecast.SOURCES["openai-news"][1]},
        }
        normalized, statuses = forecast.normalize_sources(raw, NOW)
        self.assertEqual([item["kind"] for item in normalized["signals"]], ["incident", "model_news"])
        self.assertEqual(statuses["openai-status"]["family"], "OPENAI_STATUS")
        self.assertEqual(statuses["openai-news"]["family"], "OPENAI_NEWS")

    def test_summary_links_prioritize_schedule_and_latest_tweet_and_dedupe(self):
        scheduled_url = "https://x.com/thsottiaux/status/scheduled"
        latest_url = "https://x.com/thsottiaux/status/latest"
        old_url = "https://x.com/thsottiaux/status/old"
        p = parsed(
            targets=[{"target": NOW + dt.timedelta(hours=2), "tweet_id": "scheduled",
                      "mode": "announced", "link": scheduled_url}],
            latest_tweet={"id": "latest", "created": NOW, "text": "latest post", "url": latest_url},
            links=[old_url, scheduled_url, latest_url, "https://tiboreset.com/r/scheduled"],
            link_items=[
                {"tweet_id": "old", "link": old_url},
                {"tweet_id": "scheduled", "link": "https://tiboreset.com/r/scheduled"},
                {"tweet_id": "latest", "link": latest_url},
            ],
            signals=[
                {"kind": "tweet", "tweet_id": "same", "text": "repeat", "link": latest_url},
                {"kind": "tweet", "tweet_id": "same", "text": "repeat", "link": latest_url},
            ],
        )
        means = {"mean24": None, "mean48": None}
        snapshot = forecast._safe_snapshot(
            p, {}, forecast.default_state(), None, means, None, NOW,
            forecast._assessment(p, [], means, NOW))
        self.assertEqual(snapshot["links"], [scheduled_url, latest_url, old_url])
        self.assertEqual(len(snapshot["signals"]), 1)
        p["link_items"] = [{"tweet_id": str(n), "link": "https://x.com/t/status/" + str(n)} for n in range(60)]
        snapshot = forecast._safe_snapshot(
            p, {}, forecast.default_state(), None, means, None, NOW, ("QUIET", [], None))
        self.assertEqual(len(snapshot["links"]), 40)
        self.assertEqual(snapshot["links"][:2], [scheduled_url, latest_url])

    def test_summary_rounds_probabilities_and_formats_empty_values_and_quota(self):
        p = parsed(families={"A": {"p24": 42.26, "p48": None}},
                   gemini={"p24": None, "p48": 12.34})
        quota = {
            "observed": NOW,
            "5h": {"used_percent": 85, "resets_at": NOW + dt.timedelta(hours=2)},
            "7d": {"used_percent": 23, "resets_at": NOW + dt.timedelta(days=3)},
        }
        means = {"mean24": 42.26, "mean48": None}
        snapshot = forecast._safe_snapshot(
            p, {}, forecast.default_state(), None, means, quota, NOW, ("QUIET", [], None))
        summary = forecast._summary(snapshot)
        self.assertIn("42.3%", summary)
        self.assertIn("暂无", summary)
        self.assertIn("已用 85%", summary)
        self.assertIn(forecast.iso(quota["5h"]["resets_at"]), summary)

    def test_summary_and_precheck_include_current_local_quota(self):
        quota = {
            "observed": NOW,
            "5h": {"used_percent": 85, "resets_at": NOW + dt.timedelta(hours=2)},
            "7d": {"used_percent": 23, "resets_at": NOW + dt.timedelta(days=3)},
        }
        statuses = {"fixture": {"status": "ok", "family": "A", "url": "https://example.org"}}
        with tempfile.TemporaryDirectory() as tmp:
            precheck_args = argparse.Namespace(precheck=True, summary=False, json=False, ack=None,
                                               state_dir=tmp, now=forecast.iso(NOW))
            with mock.patch.object(forecast, "fetch_all", return_value={}), \
                    mock.patch.object(forecast, "normalize_sources", return_value=(parsed(), statuses)), \
                    mock.patch.object(forecast, "read_local_quota", return_value=(quota, None)):
                self.assertEqual(forecast.run(precheck_args), 1)
            with open(os.path.join(tmp, "latest.json"), "r", encoding="utf-8") as stream:
                latest = json.load(stream)
            self.assertEqual(latest["local_quota"]["5h"]["used_percent"], 85)

            summary_args = argparse.Namespace(precheck=False, summary=True, json=False, ack=None,
                                              state_dir=tmp, now=forecast.iso(NOW))
            output = io.StringIO()
            with mock.patch.object(forecast, "fetch_all", return_value={}), \
                    mock.patch.object(forecast, "normalize_sources", return_value=(parsed(), statuses)), \
                    mock.patch.object(forecast, "read_local_quota", return_value=(quota, None)), \
                    contextlib.redirect_stdout(output):
                self.assertEqual(forecast.run(summary_args), 0)
            self.assertIn("已用 85%", output.getvalue())

    def test_clean_text_removes_unicode_control_and_bidi_characters(self):
        self.assertEqual(forecast.clean_text("safe\u202e\u200e\x85text"), "safetext")

    def test_clean_text_keeps_words_apart_at_newlines(self):
        self.assertEqual(forecast.clean_text("Reset\nlanded"), "Reset landed")

    def test_model_launch_accepts_typographic_hyphen(self):
        self.assertTrue(forecast._is_model_launch("Introducing GPT\u20116.2 Cyber"))
        self.assertFalse(forecast._is_model_launch("Hebbia gets the right answer with GPT-6.3"))

    def quota(self, observed, used5, used7=9.0):
        return {"observed": observed,
                "5h": {"used_percent": used5, "resets_at": NOW + dt.timedelta(hours=20)},
                "7d": {"used_percent": used7, "resets_at": NOW + dt.timedelta(days=5)}}

    def precheck(self, state_dir, now, p, quota, statuses=None):
        statuses = statuses or {"fixture": {"status": "ok", "family": "A", "url": "https://example.org"}}
        args = argparse.Namespace(precheck=True, ack=None, state_dir=state_dir, now=forecast.iso(now), json=False)
        with mock.patch.object(forecast, "fetch_all", return_value={}), \
                mock.patch.object(forecast, "normalize_sources", return_value=(p, dict(statuses))), \
                mock.patch.object(forecast, "read_local_quota", return_value=(quota, None)):
            return forecast.run(args)

    def test_second_precheck_with_local_quota_is_quiet_through_real_save_and_load(self):
        p = parsed(targets=[{"target": NOW + dt.timedelta(hours=6), "tweet_id": "one", "mode": "announced"}],
                   resets={"A": NOW - dt.timedelta(days=1)})
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.precheck(tmp, NOW, p, self.quota(NOW, 85.0)), 0)
            self.assertEqual(self.precheck(tmp, NOW + dt.timedelta(minutes=1), p, self.quota(NOW, 85.0)), 1)
            self.assertEqual([name for name in os.listdir(tmp) if ".corrupt-" in name], [])
            path = os.path.join(tmp, "state.json")
            state, cold = forecast.load_state(path)
            self.assertFalse(cold)
            self.assertEqual(len(state["events"]), 1)
            self.assertEqual(state["local"]["5h"]["used_percent"], 85.0)
            self.assertEqual(forecast.read_state_readonly(path), state)

    def test_local_landing_survives_a_run_won_by_s(self):
        empty = parsed(resets={"A": NOW - dt.timedelta(days=1)})
        scheduled = parsed(resets=empty["resets"], targets=[
            {"target": NOW + dt.timedelta(hours=6), "tweet_id": "one", "mode": "announced"}])
        dropped = self.quota(NOW + dt.timedelta(minutes=10), 0.0)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.precheck(tmp, NOW, empty, self.quota(NOW, 85.0)), 1)
            tiers = []
            for minutes in (15, 30, 45):
                code = self.precheck(tmp, NOW + dt.timedelta(minutes=minutes), scheduled, dropped)
                with open(os.path.join(tmp, "latest.json"), encoding="utf-8") as stream:
                    event = json.load(stream)["event"]
                tiers.append((code, event and event["tier"]))
            self.assertEqual(tiers, [(0, "S"), (0, "C"), (1, None)])

    def test_late_local_evidence_and_family_landing_are_one_reset(self):
        # The reset lands at 13:00, but this machine is idle until 20:00.
        base = {"A": NOW - dt.timedelta(days=1), "C": NOW - dt.timedelta(days=1)}
        moved = {"A": NOW + dt.timedelta(hours=1), "C": NOW + dt.timedelta(hours=1)}
        before, after = self.quota(NOW, 85.0), self.quota(NOW + dt.timedelta(hours=8), 0.0)
        for first, second in (((moved, before), (moved, after)), ((base, after), (moved, after))):
            with tempfile.TemporaryDirectory() as tmp:
                self.assertEqual(self.precheck(tmp, NOW, parsed(resets=base), before), 1)
                now = NOW + dt.timedelta(hours=8)
                self.assertEqual(self.precheck(tmp, now, parsed(resets=first[0]), first[1]), 0)
                path = os.path.join(tmp, "state.json")
                state, _ = forecast.load_state(path)
                self.assertEqual(state["events"][0]["tier"], "C")
                self.assertTrue(forecast._ack(path, state["events"][0]["id"]))
                self.assertEqual(self.precheck(tmp, now + dt.timedelta(minutes=15),
                                               parsed(resets=second[0]), second[1]), 1)

    def test_fired_commitment_does_not_return_as_undated(self):
        state = forecast.default_state()
        state["commitments"] = {"1": {"target": forecast.iso(NOW - dt.timedelta(minutes=5)),
                                      "tweet_id": "one", "fired": True}}
        events, _ = self.candidate(parsed(targets=[
            {"target": None, "tweet_id": "one", "mode": "announced"}]), state)
        self.assertEqual(events, [])

    def test_undated_event_is_not_refired_after_it_became_scheduled(self):
        state = forecast.default_state()
        undated = parsed(targets=[{"target": None, "tweet_id": "one", "mode": "announced"}])
        events, _ = self.candidate(undated, state)
        self.assertEqual(forecast.choose_event(events, state, NOW)["tier"], "A")
        dated = parsed(targets=[{"target": NOW + dt.timedelta(hours=8), "tweet_id": "one", "mode": "announced"}])
        later = NOW + dt.timedelta(minutes=15)
        events, _ = self.candidate(dated, state, now=later)
        fired = forecast.choose_event(events, state, later)
        self.assertEqual(fired["tier"], "S")
        state["events"][-1]["ack_at"] = forecast.iso(later)
        later = NOW + dt.timedelta(minutes=60)
        events, _ = self.candidate(dated, state, now=later)
        self.assertIsNone(forecast.choose_event(events, state, later))

    def test_cold_start_without_web_sources_saves_no_baseline(self):
        down = {"fixture": {"status": "degraded", "family": "A", "reason": "offline"}}
        tweet = {"id": "old", "created": NOW - dt.timedelta(hours=1), "keyword": True, "text": "reset", "url": None}
        with tempfile.TemporaryDirectory() as tmp:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(self.precheck(tmp, NOW, parsed(), self.quota(NOW, 10.0), down), 1)
            self.assertIn("all web sources degraded", stderr.getvalue())
            self.assertFalse(os.path.exists(os.path.join(tmp, "state.json")))
            self.assertEqual(self.precheck(tmp, NOW, parsed(tweets=[tweet]), self.quota(NOW, 10.0)), 1)

    def test_corrupt_state_is_moved_aside(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            with open(path, "w", encoding="utf-8") as stream:
                stream.write("{not-json")
            state, cold = forecast.load_state(path)
            self.assertTrue(cold)
            self.assertEqual(state["events"], [])
            self.assertFalse(os.path.exists(path))
            self.assertEqual(len([name for name in os.listdir(tmp) if ".corrupt-" in name]), 1)

    def test_concurrent_prechecks_only_fire_once(self):
        target = NOW + dt.timedelta(hours=6)
        p = parsed(targets=[{"target": target, "tweet_id": "one", "mode": "announced"}])
        statuses = {"fixture": {"status": "ok", "family": "A", "url": "https://example.org"}}
        args_list = []
        with tempfile.TemporaryDirectory() as tmp:
            args_list = [argparse.Namespace(precheck=True, ack=None, state_dir=tmp,
                                            now=forecast.iso(NOW), json=False) for _ in range(2)]
            with mock.patch.object(forecast, "fetch_all", return_value={}), \
                    mock.patch.object(forecast, "normalize_sources", return_value=(p, statuses)), \
                    mock.patch.object(forecast, "read_local_quota", return_value=(None, "no files")):
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(forecast.run, args_list))
            self.assertEqual(sorted(results), [0, 1])
            with open(os.path.join(tmp, "state.json"), encoding="utf-8") as stream:
                state = json.load(stream)
            self.assertEqual(len(state["events"]), 1)

    def test_latest_json_schema_and_persistent_last_fired_snapshot(self):
        target = NOW + dt.timedelta(hours=6)
        p = parsed(targets=[{"target": target, "tweet_id": "one", "mode": "announced"}],
                   latest_tweet={"id": "t1", "created": NOW, "text": "hello",
                                 "url": "https://x.com/test"})
        statuses = {"fixture": {"status": "ok", "family": "A", "url": "https://example.org"}}
        with tempfile.TemporaryDirectory() as tmp:
            precheck = argparse.Namespace(precheck=True, ack=None, state_dir=tmp,
                                          now=forecast.iso(NOW), json=False)
            with mock.patch.object(forecast, "fetch_all", return_value={}), \
                    mock.patch.object(forecast, "normalize_sources", return_value=(p, statuses)), \
                    mock.patch.object(forecast, "read_local_quota", return_value=(None, "no files")):
                self.assertEqual(forecast.run(precheck), 0)
                latest_path = os.path.join(tmp, "latest.json")
                snapshot_path = os.path.join(tmp, "snapshot.json")
                with open(latest_path, encoding="utf-8") as stream:
                    first_latest = json.load(stream)
                with open(snapshot_path, "rb") as stream:
                    fired_snapshot = stream.read()
                self.assertEqual(first_latest["schema_version"], 1)
                self.assertEqual(first_latest["tier"], "S")
                self.assertTrue(first_latest["wake"])
                self.assertTrue(first_latest["target_time"]["utc"].endswith("Z"))
                self.assertEqual(set(first_latest["whenreset_forecasts"]),
                                 {"gemini", "antigravity", "claude"})

                self.assertEqual(forecast.run(precheck), 1)
                with open(latest_path, encoding="utf-8") as stream:
                    quiet_latest = json.load(stream)
                with open(snapshot_path, "rb") as stream:
                    self.assertEqual(stream.read(), fired_snapshot)
                self.assertEqual(quiet_latest["tier"], "S")
                self.assertFalse(quiet_latest["wake"])
                self.assertEqual(quiet_latest["last_precheck_decision"]["decision"], "QUIET")

                json_args = argparse.Namespace(precheck=False, ack=None, state_dir=tmp,
                                               now=forecast.iso(NOW), json=True)
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(forecast.run(json_args), 0)
                printed = json.loads(output.getvalue())
                self.assertEqual(set(printed), set(quiet_latest))
                self.assertEqual(printed["schema_version"], 1)


if __name__ == "__main__":
    unittest.main()
