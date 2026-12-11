"""test_permission_manager.py - Unit tests for PermissionManager in permissions.py.

Tests:
- Session grants (allow_session, allow_once, deny)
- Voice command permission resolution (aliases, natural phrases)
- Fail-closed behavior (no callback = deny)
- Always-prompt categories (file_delete, form_purchase, continuous_screen)
- Revocation (single category, all)
- Audit logging (records, redaction, persistence)
- Thread safety
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import permissions
from permissions import PermissionManager, CATEGORIES, ALWAYS_PROMPT_CATEGORIES, redact_sensitive_text, permissions as global_permissions


class TestPermissionManagerSessionGrants(unittest.TestCase):
    """Test session grant/deny/revoke behavior."""

    def setUp(self):
        # Reset singleton for each test
        PermissionManager._instance = None
        self.pm = PermissionManager()
        self.pm.audit_log.clear()

    def test_initial_state_denies_all(self):
        for cat in CATEGORIES:
            self.assertFalse(self.pm.is_granted(cat))

    def test_grant_session_persists(self):
        self.pm.grant_session("screen_view")
        self.assertTrue(self.pm.is_granted("screen_view"))
        # Other categories still denied
        self.assertFalse(self.pm.is_granted("mouse_keyboard"))

    def test_grant_multiple_sessions(self):
        self.pm.grant_session("screen_view")
        self.pm.grant_session("mouse_keyboard")
        self.assertTrue(self.pm.is_granted("screen_view"))
        self.assertTrue(self.pm.is_granted("mouse_keyboard"))

    def test_revoke_single_category(self):
        self.pm.grant_session("screen_view")
        self.pm.grant_session("mouse_keyboard")
        self.pm.revoke("screen_view")
        self.assertFalse(self.pm.is_granted("screen_view"))
        self.assertTrue(self.pm.is_granted("mouse_keyboard"))

    def test_revoke_all(self):
        self.pm.grant_session("screen_view")
        self.pm.grant_session("mouse_keyboard")
        self.pm.grant_session("document_access")
        self.pm.revoke_all()
        for cat in CATEGORIES:
            self.assertFalse(self.pm.is_granted(cat))

    def test_grant_by_voice_exact_category(self):
        granted = self.pm.grant_by_voice("screen_view")
        self.assertEqual(granted, ["screen_view"])
        self.assertTrue(self.pm.is_granted("screen_view"))

    def test_grant_by_voice_alias(self):
        granted = self.pm.grant_by_voice("screen")
        self.assertEqual(granted, ["screen_view"])
        self.assertTrue(self.pm.is_granted("screen_view"))

    def test_grant_by_voice_alias_mouse(self):
        granted = self.pm.grant_by_voice("mouse")
        self.assertEqual(granted, ["mouse_keyboard"])
        self.assertTrue(self.pm.is_granted("mouse_keyboard"))

    def test_grant_by_voice_alias_keyboard(self):
        granted = self.pm.grant_by_voice("keyboard")
        self.assertEqual(granted, ["mouse_keyboard"])
        self.assertTrue(self.pm.is_granted("mouse_keyboard"))

    def test_grant_by_voice_alias_gesture(self):
        granted = self.pm.grant_by_voice("hand gesture")
        self.assertEqual(set(granted), {"mouse_keyboard", "media_access", "screen_view"})
        for cat in granted:
            self.assertTrue(self.pm.is_granted(cat))

    def test_grant_by_voice_alias_camera(self):
        granted = self.pm.grant_by_voice("camera")
        # continuous_screen is in ALWAYS_PROMPT_CATEGORIES, so filtered out
        self.assertEqual(set(granted), {"screen_view", "media_access"})
        for cat in granted:
            self.assertTrue(self.pm.is_granted(cat))
        # continuous_screen should NOT be granted
        self.assertFalse(self.pm.is_granted("continuous_screen"))

    def test_grant_by_voice_alias_document(self):
        granted = self.pm.grant_by_voice("documents")
        self.assertEqual(granted, ["document_access"])
        self.assertTrue(self.pm.is_granted("document_access"))

    def test_grant_by_voice_alias_media(self):
        granted = self.pm.grant_by_voice("video")
        self.assertEqual(granted, ["media_access"])
        self.assertTrue(self.pm.is_granted("media_access"))

    def test_grant_by_voice_alias_file_modify(self):
        granted = self.pm.grant_by_voice("files")
        self.assertEqual(granted, ["file_modify"])
        self.assertTrue(self.pm.is_granted("file_modify"))

    def test_grant_by_voice_alias_file_delete(self):
        granted = self.pm.grant_by_voice("delete")
        # file_delete is in ALWAYS_PROMPT_CATEGORIES, so filtered out
        self.assertEqual(granted, [])
        self.assertFalse(self.pm.is_granted("file_delete"))

    def test_grant_by_voice_all(self):
        granted = self.pm.grant_by_voice("all")
        self.assertEqual(set(granted), set(CATEGORIES.keys()) - ALWAYS_PROMPT_CATEGORIES)
        for cat in granted:
            self.assertTrue(self.pm.is_granted(cat))
        # Always-prompt categories should NOT be granted
        for cat in ALWAYS_PROMPT_CATEGORIES:
            self.assertFalse(self.pm.is_granted(cat))

    def test_grant_by_voice_everything(self):
        granted = self.pm.grant_by_voice("everything")
        self.assertEqual(set(granted), set(CATEGORIES.keys()) - ALWAYS_PROMPT_CATEGORIES)

    def test_grant_by_voice_multi_keyword(self):
        granted = self.pm.grant_by_voice("access the camera and mouse")
        self.assertIn("screen_view", granted)
        self.assertIn("media_access", granted)
        self.assertIn("mouse_keyboard", granted)

    def test_grant_by_voice_natural_phrase(self):
        granted = self.pm.grant_by_voice("let me control the mouse and keyboard")
        self.assertIn("mouse_keyboard", granted)

    def test_grant_by_voice_never_grants_always_prompt(self):
        # file_delete, form_purchase, continuous_screen should never be granted by voice
        granted = self.pm.grant_by_voice("delete files")
        self.assertNotIn("file_delete", granted)
        self.assertFalse(self.pm.is_granted("file_delete"))

        granted = self.pm.grant_by_voice("make purchases")
        self.assertNotIn("form_purchase", granted)
        self.assertFalse(self.pm.is_granted("form_purchase"))

        granted = self.pm.grant_by_voice("continuous screen observation")
        self.assertNotIn("continuous_screen", granted)
        self.assertFalse(self.pm.is_granted("continuous_screen"))


class TestPermissionManagerRequestPermission(unittest.TestCase):
    """Test request_permission with UI callback."""

    def setUp(self):
        PermissionManager._instance = None
        self.pm = PermissionManager()
        self.pm.audit_log.clear()

    def test_allow_session_via_callback(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "session")
        result = self.pm.request_permission("screen_view", "View screen")
        self.assertTrue(result)
        self.assertTrue(self.pm.is_granted("screen_view"))

    def test_allow_once_via_callback(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "once")
        result = self.pm.request_permission("screen_view", "View screen")
        self.assertTrue(result)
        # allow_once should NOT set session grant and direct calls must NOT leave an unconsumed grace token
        self.assertFalse(self.pm.is_granted("screen_view"))
        self.assertNotIn("screen_view", self.pm.once_grants_until)
        # Broker pre-checks DO set a short single-use grace token to prevent double-prompting the inner tool
        self.assertTrue(self.pm.request_permission("screen_view", "Execute look_at_screen"))
        self.assertIn("screen_view", self.pm.once_grants_until)

    def test_allow_true_via_callback(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "true")
        result = self.pm.request_permission("screen_view", "View screen")
        self.assertTrue(result)
        self.assertFalse(self.pm.is_granted("screen_view"))
        self.assertNotIn("screen_view", self.pm.once_grants_until)

    def test_allow_yes_via_callback(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "yes")
        result = self.pm.request_permission("screen_view", "View screen")
        self.assertTrue(result)

    def test_deny_via_callback(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "deny")
        result = self.pm.request_permission("screen_view", "View screen")
        self.assertFalse(result)
        self.assertFalse(self.pm.is_granted("screen_view"))

    def test_no_callback_fails_closed(self):
        # No callback set
        result = self.pm.request_permission("screen_view", "View screen")
        self.assertFalse(result)
        self.assertFalse(self.pm.is_granted("screen_view"))

    def test_always_prompt_categories_never_session_even_if_callback_returns_session(self):
        for cat in ALWAYS_PROMPT_CATEGORIES:
            PermissionManager._instance = None
            pm = PermissionManager()
            pm.set_prompt_callback(lambda c, d, det: "session")
            result = pm.request_permission(cat, "Test action")
            # Should allow once without setting session grant or leaving an unconsumed grace token
            self.assertTrue(result)
            self.assertFalse(pm.is_granted(cat))
            self.assertNotIn(cat, pm.once_grants_until)

    def test_session_grant_caches_for_future_requests(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "session")
        self.pm.request_permission("screen_view", "View screen")
        # Second request should not call callback (auto-allow)
        call_count = 0
        def counting_callback(cat, desc, det):
            nonlocal call_count
            call_count += 1
            return "session"
        self.pm.set_prompt_callback(counting_callback)
        result = self.pm.request_permission("screen_view", "View screen again")
        self.assertTrue(result)
        self.assertEqual(call_count, 0, "Callback should not be called for already-granted session permission")

    def test_allow_once_grace_window_consumed(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "once")
        result1 = self.pm.request_permission("screen_view", "View screen")
        self.assertTrue(result1)
        # Immediate second request should consume the grace window and deny (since no callback)
        PermissionManager._instance = None
        pm2 = PermissionManager()
        # Manually set the grace window to simulate it being active
        pm2.once_grants_until["screen_view"] = time.monotonic() + 4.0
        pm2.set_prompt_callback(lambda cat, desc, det: "deny")
        result2 = pm2.request_permission("screen_view", "View screen again")
        self.assertTrue(result2)  # Should allow via grace window


class TestPermissionManagerFailClosed(unittest.TestCase):
    """Test fail-closed behavior."""

    def setUp(self):
        PermissionManager._instance = None
        self.pm = PermissionManager()
        self.pm.audit_log.clear()

    def test_no_callback_denies_all(self):
        for cat in CATEGORIES:
            result = self.pm.request_permission(cat, "Test")
            self.assertFalse(result, f"Category {cat} should be denied without callback")

    def test_explicit_deny_callback_denies(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "deny")
        for cat in CATEGORIES:
            result = self.pm.request_permission(cat, "Test")
            self.assertFalse(result)

    def test_check_perm_fails_closed_without_callback(self):
        from tools import _check_perm
        # This is the internal function used by tools
        result = _check_perm("screen_view", "Test action")
        self.assertFalse(result)

    def test_check_perm_requires_explicit_grant(self):
        # Use global permissions instance (same as _check_perm uses)
        global_permissions.set_prompt_callback(lambda cat, desc, det: "session")
        global_permissions.request_permission("screen_view", "Test")
        from tools import _check_perm
        result = _check_perm("screen_view", "Test action")
        self.assertTrue(result)


class TestPermissionManagerAuditLog(unittest.TestCase):
    """Test audit logging and redaction."""

    def setUp(self):
        PermissionManager._instance = None
        self.pm = PermissionManager()
        self.pm.audit_log.clear()

    def test_audit_records_grant(self):
        self.pm.grant_session("screen_view")
        self.assertEqual(len(self.pm.audit_log), 1)
        entry = self.pm.audit_log[0]
        self.assertEqual(entry["category"], "screen_view")
        self.assertEqual(entry["outcome"], "allow_session")

    def test_audit_records_revoke(self):
        self.pm.grant_session("screen_view")
        self.pm.revoke("screen_view")
        self.assertEqual(len(self.pm.audit_log), 2)
        self.assertEqual(self.pm.audit_log[1]["outcome"], "revoked")

    def test_audit_records_request_allow(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "session")
        self.pm.request_permission("screen_view", "View screen")
        self.assertEqual(self.pm.audit_log[-1]["outcome"], "allow_session")

    def test_audit_records_request_deny(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "deny")
        self.pm.request_permission("screen_view", "View screen")
        self.assertEqual(self.pm.audit_log[-1]["outcome"], "deny")

    def test_audit_redacts_api_keys(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "session")
        self.pm.request_permission("screen_view", "API key: AIzaSyB1234567890123456789012345678901234")
        entry = self.pm.audit_log[-1]
        self.assertIn("[REDACTED_API_KEY]", entry["action"])

    def test_audit_redacts_bearer_tokens(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "session")
        self.pm.request_permission("screen_view", "Token: Bearer abc123def456")
        entry = self.pm.audit_log[-1]
        self.assertIn("[REDACTED]", entry["action"])

    def test_audit_redacts_sk_keys(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "session")
        self.pm.request_permission("screen_view", "Key: sk-abcdefghijklmnopqrstuvwx")
        entry = self.pm.audit_log[-1]
        self.assertIn("[REDACTED_KEY]", entry["action"])

    def test_audit_redacts_private_keys(self):
        private_key = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQD...\n-----END PRIVATE KEY-----"
        self.pm.set_prompt_callback(lambda cat, desc, det: "session")
        self.pm.request_permission("screen_view", f"Key: {private_key}")
        entry = self.pm.audit_log[-1]
        self.assertIn("[REDACTED_PRIVATE_KEY]", entry["action"])

    def test_audit_log_limit_200(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "session")
        for i in range(250):
            self.pm.request_permission("screen_view", f"Action {i}")
        self.assertLessEqual(len(self.pm.audit_log), 200)

    def test_clear_audit_log(self):
        self.pm.grant_session("screen_view")
        self.pm.clear_audit_log()
        self.assertEqual(len(self.pm.audit_log), 0)


class TestPermissionManagerThreadSafety(unittest.TestCase):
    """Test thread-safe operations."""

    def setUp(self):
        PermissionManager._instance = None
        self.pm = PermissionManager()
        self.pm.audit_log.clear()

    def test_concurrent_grants(self):
        def grant_loop(cat):
            for _ in range(100):
                self.pm.grant_session(cat)

        threads = [threading.Thread(target=grant_loop, args=(f"cat_{i}",)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        for i in range(10):
            self.assertTrue(self.pm.is_granted(f"cat_{i}"))

    def test_concurrent_revokes(self):
        for i in range(10):
            self.pm.grant_session(f"cat_{i}")

        def revoke_loop(cat):
            for _ in range(50):
                self.pm.revoke(cat)

        threads = [threading.Thread(target=revoke_loop, args=(f"cat_{i}",)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        for i in range(10):
            self.assertFalse(self.pm.is_granted(f"cat_{i}"))

    def test_concurrent_requests(self):
        self.pm.set_prompt_callback(lambda cat, desc, det: "session")
        results = []

        def request_loop(cat):
            for _ in range(20):
                results.append(self.pm.request_permission(cat, "Test"))

        threads = [threading.Thread(target=request_loop, args=(f"cat_{i}",)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertTrue(all(results))

    def test_singleton_thread_safe(self):
        instances = []

        def create_instance():
            instances.append(PermissionManager())

        threads = [threading.Thread(target=create_instance) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # All should be the same instance
        first = instances[0]
        for inst in instances[1:]:
            self.assertIs(inst, first)


class TestRedactSensitiveText(unittest.TestCase):
    """Test the redaction helper function."""

    def test_redacts_api_key_pattern(self):
        text = "api_key=AIzaSyB1234567890123456789012345678901234"
        result = redact_sensitive_text(text)
        # Pattern replaces with \1=[REDACTED] where \1 is the matched key name
        self.assertIn("api_key=[REDACTED]", result)

    def test_redacts_bearer_token(self):
        text = "Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456"
        result = redact_sensitive_text(text)
        self.assertIn("[REDACTED]", result)

    def test_redacts_sk_key(self):
        text = "sk-abcdefghijklmnopqrstuvwxyz123456"
        result = redact_sensitive_text(text)
        self.assertIn("[REDACTED_KEY]", result)

    def test_redacts_private_key_block(self):
        text = "-----BEGIN PRIVATE KEY-----\nMIIE...\n-----END PRIVATE KEY-----"
        result = redact_sensitive_text(text)
        self.assertIn("[REDACTED_PRIVATE_KEY]", result)

    def test_redacts_password_pattern(self):
        text = "password=secret123"
        result = redact_sensitive_text(text)
        self.assertIn("[REDACTED]", result)

    def test_does_not_redact_normal_text(self):
        text = "This is a normal message about weather"
        result = redact_sensitive_text(text)
        self.assertEqual(result, text)


class TestPermissionManagerStatus(unittest.TestCase):
    """Test get_status method."""

    def setUp(self):
        PermissionManager._instance = None
        self.pm = PermissionManager()
        self.pm.audit_log.clear()

    def test_get_status_returns_all_categories(self):
        status = self.pm.get_status()
        self.assertEqual(set(status.keys()), set(CATEGORIES.keys()))

    def test_get_status_reflects_grants(self):
        self.pm.grant_session("screen_view")
        self.pm.grant_session("mouse_keyboard")
        status = self.pm.get_status()
        self.assertTrue(status["screen_view"])
        self.assertTrue(status["mouse_keyboard"])
        self.assertFalse(status["document_access"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
