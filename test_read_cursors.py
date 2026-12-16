"""Offline regression tests for resumable Workflows reads."""

import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from parse_runs import (Attribution, Budget, CursorStore, _new_model, _parse_agent_dir,
                        _session, build_documents, read_delta, read_whole_if_changed)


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

  def _documents(self):
    attribution = Attribution({("claude", self.sid): "chat-example"}, {},
                              {"chat-example": {"title": "Example", "provider": "claude"}})
    _, chats, helpers, _ = build_documents(self.model, attribution, time.time())
    return chats["chat-example"], helpers

  def test_replaced_journal_counts_only_the_current_helpers(self):
    def journal(helper):
      return "".join(json.dumps(rec) + "\n" for rec in (
        {"type": "started", "agentId": helper, "key": "x" * 5000},
        {"type": "result", "agentId": helper, "result": {"summary": "Done."}},
      ))

    self._replace(self.agent_dir / "journal.jsonl", journal("helperA"), journal("helperB"))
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

  def test_replaced_transcript_publishes_its_own_prompt_and_outcome(self):
    def transcript(task):
      return "".join(json.dumps(rec) + "\n" for rec in (
        {"timestamp": "2026-01-01T00:00:00Z",
         "message": {"role": "user", "content": f"Review the {task} area. " + "x" * 5000}},
        {"timestamp": "2026-01-01T00:00:05Z",
         "message": {"role": "assistant", "stop_reason": "end_turn",
                     "content": [{"type": "text", "text": f"The {task} area is clean."}]}},
      ))

    self._replace(self.agent_dir / "agent-helperA.jsonl",
                  transcript("parser"), transcript("render"))
    self._refresh()

    chat, helpers = self._documents()
    self.assertTrue(helpers["helperA"]["brief_full"].startswith("Review the render area."))
    [agent] = chat["timeline"]["agents"]
    self.assertIn("render area is clean", agent["outcome_summary"])
