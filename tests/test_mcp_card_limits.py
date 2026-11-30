import unittest
from types import SimpleNamespace
from unittest.mock import patch

from entrypoints import mcp_server


class CardQueryLimitsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pattern_hits = [
            {"pattern": {"id": f"p{index}", "title": f"Pattern {index}",
                         "recommended_behavior": "Run verification before changing storage."}}
            for index in range(1, 4)
        ]
        self.memory_hits = []
        self.start_patch(
            "app.save_pipeline.pipeline.route_query", return_value={"use_memory": True, "mode": "both"},
        )
        self.start_patch("app.save_pipeline.pipeline.load_settings", return_value={})
        self.start_patch(
            "app.retrieval_pipeline.federated.get_federated_recall",
            side_effect=lambda active_agent: SimpleNamespace(sources=lambda sources: [active_agent]),
        )
        self.start_patch("app.retrieval_pipeline.retriever.retrieve_memories", return_value=self.memory_hits)
        self.start_patch("app.patterns.retrieval.retrieve_accepted_patterns", return_value=self.pattern_hits)
        self.recorded = self.start_patch("app.patterns.retrieval.record_pattern_applications")

    def start_patch(self, path, **kwargs):
        patcher = patch(path, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def test_zero_character_limit_omits_patterns(self):
        result = await mcp_server.query_memories(query="storage", detail="cards", max_chars=0)
        self.assertEqual(result, {"brief": "", "count": 0})
        self.recorded.assert_not_called()

    async def test_zero_item_limit_omits_patterns(self):
        result = await mcp_server.query_memories(query="storage", detail="cards", max_items=0)
        self.assertEqual(result, {"brief": "", "count": 0})
        self.recorded.assert_not_called()

    async def test_pattern_brief_respects_positive_character_limit(self):
        result = await mcp_server.query_memories(query="storage", detail="cards", max_chars=115)
        self.assertIn("Pattern 1", result["brief"])
        self.assertLessEqual(len(result["brief"]), 115)
        self.assertEqual([reference["id"] for reference in result["pattern_refs"]], ["p1"])
        self.recorded.assert_called_once_with("storage", [self.pattern_hits[0]])

    async def test_pattern_brief_respects_positive_item_limit(self):
        result = await mcp_server.query_memories(query="storage", detail="cards", max_items=1)
        self.assertIn("Pattern 1", result["brief"])
        self.assertNotIn("Pattern 2", result["brief"])
        self.assertEqual([reference["id"] for reference in result["pattern_refs"]], ["p1"])
        self.recorded.assert_called_once_with("storage", [self.pattern_hits[0]])

    async def test_item_limit_is_shared_by_patterns_and_memories(self):
        del self.pattern_hits[1:]
        self.memory_hits.extend(
            {"score": 0.9, "memory": {"id": f"m{index}", "text": f"Storage memory {index}", "session_id": "test"}}
            for index in range(1, 3)
        )
        result = await mcp_server.query_memories(query="storage", detail="cards", max_items=2)
        self.assertEqual(result["count"], 1)
        self.assertEqual([reference["id"] for reference in result["pattern_refs"]], ["p1"])
        self.recorded.assert_called_once_with("storage", [self.pattern_hits[0]])
