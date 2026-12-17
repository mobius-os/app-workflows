"""The prompt budget and references must match what the storage sink receives."""
import json
import unittest

import parse_runs as runs


def size(document):
  return len(json.dumps(document, ensure_ascii=False).encode("utf-8"))


class PromptRetention(unittest.TestCase):
  def setUp(self):
    self.index = {"entries": [{"chat_id": "a", "title": "Résumé 📝"}]}
    self.helper = {"agent_id": "h", "chat_id": "a", "brief_full": "Read notes"}
    self.chat = {
      "title": "東京",
      "turns": [{"subs": [{"agent_id": "h", "prompt_available": True}]}],
      "timeline": {"agents": [{"agent_id": "h", "prompt_available": True}]},
    }

  def publish(self, budget):
    sink = runs.DictSink()
    runs.flush_documents(self.index, {"a": self.chat}, {"h": self.helper}, sink, {}, budget)
    return sink.docs

  def test_exact_utf8_budget_keeps_the_page(self):
    budget = size(self.index) + size(self.chat) + size(self.helper)
    docs = self.publish(budget)
    self.assertIn("helpers/h.json", docs)
    self.assertEqual(sum(map(size, docs.values())), budget)

  def test_eviction_updates_both_references(self):
    docs = self.publish(size(self.index) + size(self.chat) + 2)
    self.assertNotIn("helpers/h.json", docs)
    chat = docs["chats/a.json"]
    self.assertFalse(chat["turns"][0]["subs"][0]["prompt_available"])
    self.assertFalse(chat["timeline"]["agents"][0]["prompt_available"])
