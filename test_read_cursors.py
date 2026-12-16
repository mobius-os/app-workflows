"""Offline regression tests for resumable Workflows reads."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from parse_runs import Budget, read_delta, read_whole_if_changed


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
