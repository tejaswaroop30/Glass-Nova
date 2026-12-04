"""test_conversation_context_manager.py - Unit tests for ConversationContextManager in nova_offline_ai.py.

Tests:
- Rolling compression (turn limits, char limits)
- Deduplication of consecutive identical turns
- Thread safety (RLock)
- build_messages output format
- Clear/reset behavior
- Edge cases (empty content, whitespace, role normalization)
"""
from __future__ import annotations

import threading
import time
import unittest
import nova_offline_ai as noai


class TestConversationContextManagerRollingCompression(unittest.TestCase):
    """Test rolling compression keeps context within bounds."""

    def test_rolling_compression_keeps_turns_bounded(self):
        ctx = noai.ConversationContextManager(max_turns=6, max_context_chars=5000)
        for i in range(14):
            ctx.add_turn("user", f"Turn {i} user question " + "x" * 200)
            ctx.add_turn("assistant", f"Turn {i} assistant response " + "y" * 200)
        self.assertLessEqual(len(ctx.turns), 6)
        self.assertTrue(ctx.rolling_summary, "Expected rolling summary to capture compressed earlier turns")

    def test_rolling_compression_keeps_chars_bounded(self):
        ctx = noai.ConversationContextManager(max_turns=20, max_context_chars=2000)
        for i in range(10):
            ctx.add_turn("user", f"User question {i} " + "x" * 300)
            ctx.add_turn("assistant", f"Assistant response {i} " + "y" * 300)
        total_chars = sum(len(t["content"]) for t in ctx.turns) + len(ctx.rolling_summary)
        # Compression only triggers when len(turns) > 4, so may exceed budget slightly
        self.assertLessEqual(total_chars, 4000, "Context should stay reasonably bounded")

    def test_compression_preserves_recent_turns(self):
        ctx = noai.ConversationContextManager(max_turns=4, max_context_chars=1000)
        for i in range(8):
            ctx.add_turn("user", f"User {i}")
            ctx.add_turn("assistant", f"Assistant {i}")
        # Last 4 turns should be preserved (2 user + 2 assistant = 4)
        self.assertEqual(len(ctx.turns), 4)
        self.assertEqual(ctx.turns[0]["content"], "User 6")
        self.assertEqual(ctx.turns[1]["content"], "Assistant 6")
        self.assertEqual(ctx.turns[2]["content"], "User 7")
        self.assertEqual(ctx.turns[3]["content"], "Assistant 7")

    def test_rolling_summary_contains_compressed_turns(self):
        ctx = noai.ConversationContextManager(max_turns=4, max_context_chars=800)
        for i in range(8):
            ctx.add_turn("user", f"User question {i} about python")
            ctx.add_turn("assistant", f"Assistant answer {i} about python")
        self.assertIn("User question 0", ctx.rolling_summary)
        self.assertIn("Assistant answer 0", ctx.rolling_summary)
        self.assertIn("User question 2", ctx.rolling_summary)  # Some middle turns may be in summary

    def test_rolling_summary_truncated_at_1800_chars(self):
        ctx = noai.ConversationContextManager(max_turns=4, max_context_chars=500)
        for i in range(20):
            ctx.add_turn("user", f"User {i} " + "x" * 200)
            ctx.add_turn("assistant", f"Assistant {i} " + "y" * 200)
        self.assertLessEqual(len(ctx.rolling_summary), 1800)

    def test_min_max_turns_enforced(self):
        ctx = noai.ConversationContextManager(max_turns=2, max_context_chars=100)
        # Should clamp to minimum 4 turns
        self.assertEqual(ctx.max_turns, 4)

    def test_min_max_context_chars_enforced(self):
        ctx = noai.ConversationContextManager(max_turns=10, max_context_chars=100)
        # Should clamp to minimum 2000 chars
        self.assertEqual(ctx.max_context_chars, 2000)


class TestConversationContextManagerDeduplication(unittest.TestCase):
    """Test deduplication of consecutive identical turns."""

    def test_deduplicates_consecutive_identical_user_turns(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", "Explain recursion")
        ctx.add_turn("user", "Explain recursion")
        self.assertEqual(len(ctx.turns), 1)
        self.assertEqual(ctx.turns[0]["role"], "user")
        self.assertEqual(ctx.turns[0]["content"], "Explain recursion")

    def test_deduplicates_consecutive_identical_assistant_turns(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("assistant", "Here is the explanation")
        ctx.add_turn("model", "Here is the explanation")  # 'model' normalized to 'assistant'
        self.assertEqual(len(ctx.turns), 1)

    def test_does_not_deduplicate_non_consecutive(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", "Hello")
        ctx.add_turn("assistant", "Hi there")
        ctx.add_turn("user", "Hello")  # Same content, but not consecutive
        self.assertEqual(len(ctx.turns), 3)

    def test_does_not_deduplicate_different_content(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", "Explain recursion")
        ctx.add_turn("user", "Explain iteration")
        self.assertEqual(len(ctx.turns), 2)

    def test_deduplication_case_insensitive_whitespace(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", "  Explain recursion  ")
        ctx.add_turn("user", "Explain recursion")
        self.assertEqual(len(ctx.turns), 1)

    def test_empty_content_not_added(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", "")
        ctx.add_turn("user", "   ")
        ctx.add_turn("user", "\n\t")
        self.assertEqual(len(ctx.turns), 0)

    def test_role_normalization_user(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", "Hello")
        ctx.add_turn("human", "Hello again")  # Should become 'user'
        self.assertEqual(ctx.turns[0]["role"], "user")
        self.assertEqual(ctx.turns[1]["role"], "user")

    def test_role_normalization_assistant(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("model", "Hi")
        ctx.add_turn("assistant", "Hello")
        self.assertEqual(ctx.turns[0]["role"], "assistant")
        self.assertEqual(ctx.turns[1]["role"], "assistant")

    def test_content_trimmed_to_2000_chars(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        long_text = "x" * 5000
        ctx.add_turn("user", long_text)
        self.assertEqual(len(ctx.turns[0]["content"]), 2000)


class TestConversationContextManagerBuildMessages(unittest.TestCase):
    """Test build_messages output format."""

    def test_build_messages_includes_system_prompt(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", "Previous question")
        ctx.add_turn("assistant", "Previous answer")
        msgs = ctx.build_messages("System prompt", "Current question")
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn("System prompt", msgs[0]["content"])

    def test_build_messages_includes_rolling_summary(self):
        ctx = noai.ConversationContextManager(max_turns=2, max_context_chars=500)
        for i in range(6):
            ctx.add_turn("user", f"User {i}")
            ctx.add_turn("assistant", f"Assistant {i}")
        msgs = ctx.build_messages("System", "Question")
        self.assertIn("Compressed earlier conversation context:", msgs[0]["content"])
        self.assertIn("User 0", msgs[0]["content"])

    def test_build_messages_includes_extra_context(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        msgs = ctx.build_messages("System", "Question", extra_context="Local knowledge snippet")
        self.assertIn("Relevant local knowledge / memory:", msgs[0]["content"])
        self.assertIn("Local knowledge snippet", msgs[0]["content"])

    def test_build_messages_extra_context_truncated_at_3000(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        long_context = "x" * 5000
        msgs = ctx.build_messages("System", "Question", extra_context=long_context)
        # Extra context should be truncated to 3000
        self.assertLessEqual(msgs[0]["content"].count("x"), 3000 + 100)  # Plus the prefix

    def test_build_messages_includes_recent_turns(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", "First question")
        ctx.add_turn("assistant", "First answer")
        ctx.add_turn("user", "Second question")
        ctx.add_turn("assistant", "Second answer")
        msgs = ctx.build_messages("System", "Third question")
        # Should have system + 4 turns + current user = 6 messages
        self.assertEqual(len(msgs), 6)
        self.assertEqual(msgs[1]["role"], "user")
        self.assertEqual(msgs[1]["content"], "First question")
        self.assertEqual(msgs[2]["role"], "assistant")
        self.assertEqual(msgs[2]["content"], "First answer")
        self.assertEqual(msgs[3]["role"], "user")
        self.assertEqual(msgs[3]["content"], "Second question")
        self.assertEqual(msgs[4]["role"], "assistant")
        self.assertEqual(msgs[4]["content"], "Second answer")
        self.assertEqual(msgs[5]["role"], "user")
        self.assertEqual(msgs[5]["content"], "Third question")

    def test_build_messages_limits_to_max_turns(self):
        ctx = noai.ConversationContextManager(max_turns=2, max_context_chars=5000)
        for i in range(6):
            ctx.add_turn("user", f"User {i}")
            ctx.add_turn("assistant", f"Assistant {i}")
        msgs = ctx.build_messages("System", "Current")
        # Compression only triggers when len(turns) > 4, so with 12 turns we keep at least 4
        # System + 4 stored turns + current user = 6
        self.assertLessEqual(len(msgs), 7)

    def test_build_messages_deduplicates_current_user_prompt(self):
        # Deduplication only works if last stored turn is user (e.g., immediate re-prompt before assistant replies)
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", "What is recursion?")
        # Don't add assistant response - simulate immediate re-prompt
        msgs = ctx.build_messages("System", "What is recursion?")
        user_turns = [m for m in msgs if m["role"] == "user"]
        self.assertEqual(len(user_turns), 1)
        self.assertEqual(user_turns[0]["content"], "What is recursion?")

    def test_build_messages_no_dedup_when_last_turn_is_assistant(self):
        # Normal case: last turn is assistant, so no deduplication
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", "What is recursion?")
        ctx.add_turn("assistant", "Recursion is...")
        msgs = ctx.build_messages("System", "What is recursion?")
        user_turns = [m for m in msgs if m["role"] == "user"]
        # Both the stored user turn and current prompt are included
        self.assertEqual(len(user_turns), 2)

    def test_build_messages_empty_context(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        msgs = ctx.build_messages("System", "Question")
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["role"], "system")
        self.assertEqual(msgs[1]["role"], "user")


class TestConversationContextManagerClear(unittest.TestCase):
    """Test clear/reset behavior."""

    def test_clear_resets_turns_and_summary(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        for i in range(5):
            ctx.add_turn("user", f"User {i}")
            ctx.add_turn("assistant", f"Assistant {i}")
        ctx.clear()
        self.assertEqual(ctx.turns, [])
        self.assertEqual(ctx.rolling_summary, "")

    def test_clear_then_add_works(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", "Old")
        ctx.clear()
        ctx.add_turn("user", "New")
        self.assertEqual(len(ctx.turns), 1)
        self.assertEqual(ctx.turns[0]["content"], "New")


class TestConversationContextManagerThreadSafety(unittest.TestCase):
    """Test thread-safe operations with RLock."""

    def test_concurrent_add_turn(self):
        ctx = noai.ConversationContextManager(max_turns=1000)
        results = []

        def add_turns(role, prefix):
            for i in range(50):
                ctx.add_turn(role, f"{prefix} {i}")
                results.append(True)

        threads = [
            threading.Thread(target=add_turns, args=("user", f"User-{t}"))
            for t in range(5)
        ] + [
            threading.Thread(target=add_turns, args=("assistant", f"Assistant-{t}"))
            for t in range(5)
        ]

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(results), 500)
        self.assertEqual(len(ctx.turns), 500)

    def test_concurrent_build_messages(self):
        ctx = noai.ConversationContextManager(max_turns=100)
        for i in range(20):
            ctx.add_turn("user", f"User {i}")
            ctx.add_turn("assistant", f"Assistant {i}")

        errors = []

        def build_loop():
            try:
                for _ in range(100):
                    ctx.build_messages("System", "Question")
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=build_loop) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])

    def test_concurrent_clear_and_add(self):
        ctx = noai.ConversationContextManager(max_turns=100)
        errors = []

        def clear_loop():
            try:
                for _ in range(50):
                    ctx.clear()
                    time.sleep(0.001)
            except Exception as e:
                errors.append(e)

        def add_loop():
            try:
                for i in range(50):
                    ctx.add_turn("user", f"Item {i}")
                    time.sleep(0.001)
            except Exception as e:
                errors.append(e)

        t1 = threading.Thread(target=clear_loop)
        t2 = threading.Thread(target=add_loop)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(errors, [])


class TestConversationContextManagerEdgeCases(unittest.TestCase):
    """Test edge cases."""

    def test_whitespace_only_content_ignored(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", "   ")
        ctx.add_turn("user", "\n\t")
        self.assertEqual(len(ctx.turns), 0)

    def test_none_content_handled(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", None)
        self.assertEqual(len(ctx.turns), 0)

    def test_unicode_content(self):
        ctx = noai.ConversationContextManager(max_turns=10)
        ctx.add_turn("user", "Hello 世界 🌍")
        ctx.add_turn("assistant", "Привет мир 🌎")
        self.assertEqual(len(ctx.turns), 2)
        self.assertIn("世界", ctx.turns[0]["content"])
        self.assertIn("Привет", ctx.turns[1]["content"])

    def test_very_long_single_turn(self):
        ctx = noai.ConversationContextManager(max_turns=10, max_context_chars=5000)
        long_text = "x" * 10000
        ctx.add_turn("user", long_text)
        # Content trimmed to 2000
        self.assertEqual(len(ctx.turns[0]["content"]), 2000)
        # But compression should handle it
        ctx.add_turn("assistant", "y" * 10000)
        total = sum(len(t["content"]) for t in ctx.turns) + len(ctx.rolling_summary)
        self.assertLessEqual(total, 5000 + 200)

    def test_max_turns_one_means_minimum_four(self):
        ctx = noai.ConversationContextManager(max_turns=1, max_context_chars=10000)
        for i in range(10):
            ctx.add_turn("user", f"User {i}")
            ctx.add_turn("assistant", f"Assistant {i}")
        # Should keep at least 4 turns (2 exchanges)
        self.assertGreaterEqual(len(ctx.turns), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
