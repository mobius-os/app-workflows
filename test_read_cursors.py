"""Offline regression tests for resumable Workflows reads."""

import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from parse_runs import (Attribution, Budget, CursorStore, _new_model, _parse_agent_dir,
                        _session, build_documents, parse_codex, read_delta,
                        read_whole_if_changed)


def fail_open(path, nth):
  """Fails the nth open of `path`: read_delta opens it for the fingerprint, then
  again for the records."""
  opens = []

  def opener(target, *args, **kwargs):
    if Path(target) == path:
      opens.append(target)
      if len(opens) == nth:
        raise OSError("temporarily unavailable")
    return open(target, *args, **kwargs)

  return patch("parse_runs.open", opener, create=True)


class CursorTests(unittest.TestCase):
  def setUp(self):
    root = TemporaryDirectory()
    self.addCleanup(root.cleanup)
    self.path = Path(root.name) / "fixture"

  def test_rewritten_long_first_record_is_not_mistaken_for_an_append(self):
    def record(uid):
      return json.dumps({"uuid": uid, "body": "x" * 5000}) + "\n"

    self.path.write_text(record("old"))
    _, _, cur = read_delta(self.path, {}, Budget(1, 20000))
    self.path.write_text(record("new"))
    reset, rows, cur = read_delta(self.path, cur, Budget(1, 20000))
    self.assertTrue(reset)
    self.assertEqual([row["uuid"] for row in rows], ["new"])
    with self.path.open("a") as out:
      out.write(record("next"))
    reset, rows, _ = read_delta(self.path, cur, Budget(1, 20000))
    self.assertFalse(reset)
    self.assertEqual([row["uuid"] for row in rows], ["next"])

  def test_replacement_seen_while_its_first_record_is_unfinished_is_replayed(self):
    self.path.write_text('{"uuid":"old"}\n')
    _, _, cur = read_delta(self.path, {}, Budget(1, 20000))
    self.path.write_text('{"uuid":"new","body":"still being')
    reset, rows, cur = read_delta(self.path, cur, Budget(1, 20000))
    self.assertTrue(reset)
    self.assertEqual(rows, [])
    with self.path.open("a") as out:
      out.write(' written"}\n')
    _, rows, _ = read_delta(self.path, cur, Budget(1, 20000))
    self.assertEqual([row["uuid"] for row in rows], ["new"])

  def test_transient_read_failure_does_not_consume_a_workflow_revision(self):
    self.path.write_text('{"runId":"wf_example"}')
    with patch.object(Path, "read_text", side_effect=OSError("temporarily unavailable")):
      changed, _, cur = read_whole_if_changed(self.path, {})
    self.assertFalse(changed)
    changed, obj, cur = read_whole_if_changed(self.path, cur)
    self.assertTrue(changed)
    self.assertEqual(obj["runId"], "wf_example")
    self.assertFalse(read_whole_if_changed(self.path, cur)[0])


class ReplacedLongRecordTests(unittest.TestCase):
  """A same-inode, same-size replacement with a changed >4 KiB opening record
  is rescanned; the rescan must rebuild that file's evidence, not mix it with
  what the replaced file said."""

  sid = "replaced-session"
  run_id = "wf_replaced"

  def setUp(self):
    root = TemporaryDirectory()
    self.addCleanup(root.cleanup)
    self.agent_dir = Path(root.name) / self.run_id
    self.agent_dir.mkdir()
    self.cursors = CursorStore(Path(root.name) / "cursors.json")
    self.model = _new_model()
    _session(self.model, self.sid, "claude")

  def _refresh(self):
    _parse_agent_dir(self.agent_dir, self.sid, self.run_id, "workflow",
                     self.model, self.cursors, Budget(5, 1_000_000))

  def _replace(self, path, old, new):
    self.assertEqual(len(old), len(new))
    path.write_text(old)
    self._refresh()
    inode = path.stat().st_ino
    path.write_text(new)
    self.assertEqual(path.stat().st_ino, inode)

  def _journal(self, started, reported):
    return "".join(json.dumps(rec) + "\n" for rec in (
      *({"type": "started", "agentId": helper, "key": "x" * 5000} for helper in started),
      *({"type": "result", "agentId": helper, "result": {"summary": "Done."}}
        for helper in reported),
    ))

  def _transcript(self, task):
    return "".join(json.dumps(rec) + "\n" for rec in (
      {"timestamp": "2026-01-01T00:00:00Z",
       "message": {"role": "user", "content": f"Review the {task} area. " + "x" * 5000}},
      {"timestamp": "2026-01-01T00:00:05Z",
       "message": {"role": "assistant", "stop_reason": "end_turn",
                   "content": [{"type": "text", "text": f"The {task} area is clean."}]}},
    ))

  def _refresh_with_failed_read(self, path, nth):
    before = dict(self.cursors.get(str(path)))
    with fail_open(path, nth):
      self._refresh()
    self.assertEqual(self.cursors.get(str(path)), before)

  def _documents(self):
    attribution = Attribution({("claude", self.sid): "chat-example"}, {},
                              {"chat-example": {"title": "Example", "provider": "claude"}})
    _, chats, helpers, _ = build_documents(self.model, attribution, time.time())
    return chats["chat-example"], helpers

  def test_replaced_journal_counts_only_the_current_helpers(self):
    self._replace(self.agent_dir / "journal.jsonl",
                  self._journal(["helperA"], ["helperA"]),
                  self._journal(["helperB"], ["helperB"]))
    self._refresh()

    run = self.model["runs"][f"{self.sid}::{self.run_id}"]
    self.assertEqual(run["agent_keys"], [f"{self.sid}::helperB"])
    self.assertNotIn(f"{self.sid}::helperA", self.model["agents"])
    chat, _ = self._documents()
    self.assertEqual([turn["note"] for turn in chat["turns"]], [None])

  def test_replaced_journal_keeps_transcript_evidence(self):
    def journal(result):
      return "".join(json.dumps(rec) + "\n" for rec in (
        {"type": "started", "agentId": "helperA", "key": result[0] * 5000},
        {"type": "result", "agentId": "helperA", "result": {"summary": result}},
      ))

    (self.agent_dir / "agent-helperA.jsonl").write_text(json.dumps({
      "timestamp": "2026-01-01T00:00:00Z",
      "message": {"role": "user", "content": "Check the example"}}) + "\n")
    self._replace(self.agent_dir / "journal.jsonl", journal("First."), journal("Again."))
    self._refresh()

    agent = self.model["agents"][f"{self.sid}::helperA"]
    self.assertEqual(agent["goal"], "Check the example")
    self.assertEqual(agent["result"], {"summary": "Again."})

  def test_completeness_note_ignores_a_retained_helper_the_journal_no_longer_lists(self):
    (self.agent_dir / "agent-helperA.jsonl").write_text(self._transcript("parser"))
    path = self.agent_dir / "journal.jsonl"
    self._replace(path, self._journal(["helperA"], ["helperA"]),
                  self._journal(["helperB"], ["helperB"]))
    self._refresh()
    chat, _ = self._documents()
    [turn] = chat["turns"]
    self.assertEqual([sub["agent_id"] for sub in turn["subs"]], ["helperA", "helperB"])
    self.assertIn("helperA", [agent["agent_id"] for agent in chat["timeline"]["agents"]])
    self.assertIsNone(turn["note"])

    path.write_text(self._journal(["helperC", "helperD"], ["helperC"]))
    self._refresh()
    chat, _ = self._documents()
    [turn] = chat["turns"]
    self.assertTrue(turn["note"].startswith("1 of 2 helpers never reported a result"))

  def test_failed_journal_read_keeps_evidence_and_retries_the_replacement(self):
    path = self.agent_dir / "journal.jsonl"
    for nth, old, new in ((1, "helperA", "helperB"), (2, "helperC", "helperD")):
      with self.subTest(failed_open=nth):
        self._replace(path, self._journal([old], [old]), self._journal([new], [new]))
        self._refresh_with_failed_read(path, nth)
        run = self.model["runs"][f"{self.sid}::{self.run_id}"]
        self.assertEqual(run["agent_keys"], [f"{self.sid}::{old}"])
        self.assertEqual(self.model["agents"][f"{self.sid}::{old}"]["result"],
                         {"summary": "Done."})
        self.assertFalse(run["journal_caught_up"])

        self._refresh()
        self.assertEqual(run["agent_keys"], [f"{self.sid}::{new}"])
        self.assertTrue(run["journal_caught_up"])

  def test_failed_transcript_read_keeps_evidence_and_retries_the_replacement(self):
    path = self.agent_dir / "agent-helperA.jsonl"
    for nth in (1, 2):
      with self.subTest(failed_open=nth):
        self._replace(path, self._transcript("parser"), self._transcript("render"))
        self._refresh_with_failed_read(path, nth)
        chat, helpers = self._documents()
        self.assertTrue(helpers["helperA"]["brief_full"].startswith("Review the parser area."))
        [agent] = chat["timeline"]["agents"]
        self.assertIn("parser area is clean", agent["outcome_summary"])

        self._refresh()
        chat, helpers = self._documents()
        self.assertTrue(helpers["helperA"]["brief_full"].startswith("Review the render area."))
        [agent] = chat["timeline"]["agents"]
        self.assertIn("render area is clean", agent["outcome_summary"])

  def test_failed_codex_read_keeps_evidence_and_retries_the_replacement(self):
    def rollout(tool):
      return "".join(json.dumps(rec) + "\n" for rec in (
        {"type": "session_meta", "payload": {
          "id": "child", "parent_thread_id": "parent", "instructions": tool * 1000}},
        {"type": "response_item", "payload": {
          "type": "function_call", "name": tool, "arguments": "{}"}},
      ))

    home = self.agent_dir / "codex"
    path = home / "sessions" / "rollout-child.jsonl"
    path.parent.mkdir(parents=True)

    def tools():
      return [step["title"] for step in self.model["agents"]["child::child"]["steps"]]

    def refresh():
      parse_codex(home, self.model, self.cursors, Budget(5, 1_000_000))

    for nth in (1, 2):
      with self.subTest(failed_open=nth):
        path.write_text(rollout("shell"))
        refresh()
        path.write_text(rollout("patch"))
        with fail_open(path, nth):
          refresh()
        self.assertEqual(tools(), ["shell"])
        refresh()
        self.assertEqual(tools(), ["patch"])

  def test_replaced_transcript_publishes_its_own_prompt_and_outcome(self):
    self._replace(self.agent_dir / "agent-helperA.jsonl",
                  self._transcript("parser"), self._transcript("render"))
    self._refresh()

    chat, helpers = self._documents()
    self.assertTrue(helpers["helperA"]["brief_full"].startswith("Review the render area."))
    [agent] = chat["timeline"]["agents"]
    self.assertIn("render area is clean", agent["outcome_summary"])
