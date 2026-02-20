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

    def test_case_a_without_idempotency_key_should_not_dedupe(self):
        payload = {
            "user_id": "u1",
            "agent_role": "im",
            "project_id": "p1",
            "type": "note",
            "content": "Decision: polling first",
            "tags": ["decision"],
        }
        a, d1 = self.store.create_memory(payload)
        b, d2 = self.store.create_memory(payload)

        self.assertFalse(d1)
        self.assertFalse(d2)
        self.assertNotEqual(a["memory_id"], b["memory_id"])

    def test_case_b_with_same_idempotency_key_should_dedupe(self):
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

    def test_case_c_search_default_returns_snippet_and_tags_without_content(self):
        self.store.create_memory(
            {
                "user_id": "u1",
                "agent_role": "coding",
                "project_id": "p2",
                "type": "spec",
                "content": "Implement score breakdown with semantic keyword recency.\nLine2 for snippet.",
                "idempotency_key": "ik-2",
                "visibility": "both",
                "tags": ["score", "recency"],
            }
        )

        default_resp = self.store.search_by_project("p2", "semantic recency", "both", 10, "7d")
        self.assertGreaterEqual(len(default_resp["hits"]), 1)
        hit = default_resp["hits"][0]
        self.assertIn("snippet", hit)
        self.assertIn("tags", hit)
        self.assertNotIn("content", hit)
        self.assertEqual(hit["tags"], ["score", "recency"])

        debug_resp = self.store.search_by_project("p2", "semantic recency", "both", 10, "7d", include_content=True)
        self.assertIn("content", debug_resp["hits"][0])

    def test_case_d_searched_paths_should_not_expose_host_absolute_path(self):
        self.store.create_memory(
            {
                "user_id": "u2",
                "agent_role": "im",
                "project_id": "p3",
                "type": "content",
                "content": "Path visibility check",
                "idempotency_key": "ik-3",
                "tags": ["path"],
            }
        )

        resp = self.store.search_by_project("p3", "path", "both", 10, "7d")
        self.assertGreaterEqual(len(resp["searched_paths"]), 1)
        for p in resp["searched_paths"]:
            self.assertNotIn(":/Users/", p)
            self.assertNotIn("/Users/", p)
            self.assertTrue(p.startswith("/users/"))


if __name__ == "__main__":
    unittest.main()
