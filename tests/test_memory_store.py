import os
import tempfile
import unittest

from app import MemoryStore


class MemoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mem-test-")
        self.store = MemoryStore(self.tmp.name, os.path.join(self.tmp.name, "index.db"), ["im", "coding"])

    def tearDown(self):
        self.tmp.cleanup()

    def test_idempotency_dedup(self):
        payload = {
            "user_id": "u1",
            "agent_role": "im",
            "project_id": "p1",
            "type": "note",
            "content": "Decision: polling first",
            "idempotency_key": "ik-1",
            "tags": ["decision"],
        }
        a, d1 = self.store.create_memory(payload)
        b, d2 = self.store.create_memory(payload)
        self.assertFalse(d1)
        self.assertTrue(d2)
        self.assertEqual(a["memory_id"], b["memory_id"])

    def test_search_and_pull(self):
        self.store.create_memory(
            {
                "user_id": "u1",
                "agent_role": "coding",
                "project_id": "p2",
                "type": "spec",
                "content": "Implement score breakdown with semantic keyword recency",
                "idempotency_key": "ik-2",
                "visibility": "both",
                "tags": ["score", "recency"],
            }
        )

        s = self.store.search_by_project("p2", "semantic recency", "both", 10, "7d")
        self.assertGreaterEqual(len(s["hits"]), 1)
        self.assertIn("why_hit", s)
        self.assertIn("engine_trace_id", s)

        p = self.store.pull_updated(0, "p2", None, 10)
        self.assertEqual(len(p["memories"]), 1)
        self.assertIn("next_cursor", p)


if __name__ == "__main__":
    unittest.main()
