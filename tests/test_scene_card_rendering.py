import unittest

from app.retrieval_pipeline.cards import neighbor_header, render_scene


class SceneCardRenderingTests(unittest.TestCase):
    def test_neighbor_stops_after_first_nonblank_message(self):
        def messages():
            yield {"content": " \t "}
            yield {"content": "  first\n" + "x" * 100}
            self.fail("neighbor header requested a later message")

        scene = {"scene_id": "s", "ts": "2026-07-12T10:04:00Z", "messages": messages()}
        self.assertEqual(neighbor_header(scene, -1), "-1 s | 2026-07-12T10:04 | first " + "x" * 83 + "…")

    def test_full_transcript_keeps_turn_order_and_event_ids(self):
        scene = {
            "scene_id": "s",
            "messages": [
                {"role": "user", "event_id": "e1", "content": " one "},
                {"role": "assistant", "event_id": "e2", "content": " two "},
                {"content": "three"},
            ],
            "extraction_user_text": "fallback",
        }
        self.assertEqual(render_scene(scene), (
            "scene s | evidence partial\nuser (e1): one\nassistant (e2): two\nmessage: three", False
        ))

    def test_extraction_fallback_for_headers_and_transcripts(self):
        for user, assistant, preview, body in [
            (" U ", " A ", " | U", "user: U\nassistant: A"),
            (" ", " A ", " | A", "assistant: A"),
            ("", "", "", 'no message text; 0 raw events (detail="full")'),
        ]:
            with self.subTest(user=user, assistant=assistant):
                scene = {
                    "scene_id": "s", "messages": [{}, {"content": " "}],
                    "extraction_user_text": user, "extraction_assistant_text": assistant,
                }
                self.assertEqual(neighbor_header(scene, 1), "+1 s | " + preview)
                self.assertEqual(render_scene(scene), ("scene s | evidence partial\n" + body, False))
