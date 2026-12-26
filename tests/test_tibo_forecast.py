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
        "gemini": None, "antigravity": None, "signals": [], "links": [],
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
        previous = {"5h": {"used_percent": 80, "resets_at": forecast.iso(NOW + dt.timedelta(hours=1))}}
        new = {"5h": {"used_percent": 25, "resets_at": NOW + dt.timedelta(hours=6), "observed": NOW}}
        self.assertIsNotNone(forecast._local_landing(new, previous, NOW))
        previous["5h"]["resets_at"] = forecast.iso(NOW)
        self.assertIsNone(forecast._local_landing(new, previous, NOW))

    def test_local_quota_reader_reads_recent_rate_limits_without_session_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "session.jsonl")
            record = {
                "timestamp": forecast.iso(NOW),
                "payload": {"type": "token_count", "info": {"rate_limits": {
                    "primary": {"used_percent": 55, "resets_at": int((NOW + dt.timedelta(hours=1)).timestamp())},
                    "secondary": {"used_percent": 20, "resets_at": int((NOW + dt.timedelta(days=2)).timestamp())},
                }}},
                "sensitive_session_text": "must not appear in output",
            }
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(record) + "\n")
            quota, error = forecast.read_local_quota(tmp)
            self.assertIsNone(error)
            self.assertEqual(quota["5h"]["used_percent"], 55)
            self.assertEqual(quota["7d"]["used_percent"], 20)
            snapshot = forecast._safe_snapshot(parsed(), {}, forecast.default_state(), None,
                                                {"mean24": None, "mean48": None}, quota, NOW,
                                                ("QUIET", [], None))
            self.assertNotIn("sensitive_session_text", json.dumps(snapshot))

    def test_probability_boundaries_average_only_available_families(self):
        for p24, p48, expected in ((40, 0, True), (0, 65, True), (39, 64, False)):
            p = parsed(families={"A": {"p24": p24, "p48": p48}})
            events, _ = self.candidate(p)
            self.assertEqual(any(e["tier"] == "A" for e in events), expected)
        p = parsed(families={"A": {"p24": 80, "p48": None},
                             "C": {"p24": 0, "p48": None}})
        events, _ = self.candidate(p)
        self.assertEqual([e["tier"] for e in events], ["A"])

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
