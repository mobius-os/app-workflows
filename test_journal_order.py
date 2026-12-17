"""Chronological order must not depend on the spelling of a timestamp."""
import unittest
from datetime import datetime
from unittest import mock

import parse_runs as runs


def journal(turns):
  chats = {key: {"title": key} for key in turns}
  helpers = {key: [{"agent_id": key}] for key in turns}
  return runs.build_documents(
    runs._new_model(), runs.Attribution({}, {}, chats), 0,
    chat_helpers=helpers, chat_turns=turns)[:2]


def epoch_ms(iso):
  return round(datetime.fromisoformat(iso).timestamp() * 1000)


class JournalOrder(unittest.TestCase):
  def test_later_success_follows_failed_turn_in_another_zone(self):
    earlier = "2026-03-04T10:00:00+02:00"
    later = "2026-03-04T09:00:00Z"
    index, chats = journal({"a": [
      {"ts": earlier, "_facts": {"verification": "failed"}},
      {"ts": later, "_original": "All tests passed."},
    ]})
    self.assertEqual([turn["status"] for turn in chats["a"]["turns"]], ["attention", "done"])
    self.assertEqual(index["entries"][0]["ts"], later)

  def test_fractional_seconds_sort_before_older_whole_seconds(self):
    index, _ = journal({
      "first": [{"ts": "2026-02-01T10:00:00Z"}],
      "second": [{"ts": "2026-02-01T10:00:00.500Z"}],
      "missing": [{}],
    })
    self.assertEqual([row["chat_id"] for row in index["entries"]], ["second", "first", "missing"])

  def test_millisecond_chat_turn_orders_against_trace_in_same_second(self):
    chat_turn = {"ts": epoch_ms("2026-03-04T10:00:00.750+00:00"), "_original": "All tests passed."}
    for trace_ts, statuses in (("2026-03-04T09:00:00-01:00", ["attention", "done"]),
                               ("2026-03-04T10:00:00.500Z", ["attention", "done"]),
                               ("2026-03-04T10:00:00.900Z", ["done", "attention"])):
      with self.subTest(trace_ts=trace_ts):
        _, chats = journal({"a": [chat_turn, {"ts": trace_ts, "_facts": {"verification": "failed"}}]})
        self.assertEqual([turn["status"] for turn in chats["a"]["turns"]], statuses)

  def test_chat_cutoff_keeps_the_newer_chat_in_the_same_second(self):
    turns = {
      "newer": [{"ts": epoch_ms("2026-03-04T10:00:00.900+00:00")}],
      "older": [{"ts": epoch_ms("2026-03-04T10:00:00.100+00:00")}],
    }
    with mock.patch.object(runs, "MAX_JOURNAL_CHATS", 1):
      index, chats = journal(turns)
    self.assertEqual(list(chats), ["newer"])
    self.assertEqual(index["entries"][0]["ts"], "2026-03-04T10:00:00.900+00:00")

  def test_cap_prefers_the_more_recent_chat_not_later_wall_time(self):
    index = {"entries": [
      {"chat_id": "a", "ts": "2026-03-04T10:00:00+02:00"},
      {"chat_id": "b", "ts": "2026-03-04T09:00:00Z"},
    ]}
    helpers = {key: {"chat_id": key, "brief_full": "x" * 1000} for key in "ab"}
    self.assertEqual(runs.enforce_app_cap(index, {}, helpers, 1500), ["b"])
