"""test_validate_proposed_action.py - Unit tests for validate_proposed_action in nova_action_router.

Tests:
- Schema validation (required/optional args, unknown args)
- Dangerous pattern rejection (shell metacharacters, command injection)
- URL scheme validation
- Numeric bounds validation (volume/brightness 0-100)
- Allow-list enforcement (unknown actions rejected)
- Structural argument validation
"""
from __future__ import annotations

import unittest
import nova_action_router as router


class TestValidateProposedActionSchema(unittest.TestCase):
    """Test schema validation: required args, optional args, unknown args."""

    def test_valid_action_with_required_args(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "notepad"}})
        self.assertTrue(ok, msg)
        self.assertEqual(msg, "Valid")

    def test_missing_required_arg(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {}})
        self.assertFalse(ok)
        self.assertIn("Missing required argument 'app'", msg)

    def test_required_arg_empty_string(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "  "}})
        self.assertFalse(ok)
        self.assertIn("Missing required argument 'app'", msg)

    def test_required_arg_none(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": None}})
        self.assertFalse(ok)
        self.assertIn("Missing required argument 'app'", msg)

    def test_optional_args_allowed(self):
        ok, msg = router.validate_proposed_action({"action": "open_file", "arguments": {"path": "/tmp/x.txt", "app": "notepad"}})
        self.assertTrue(ok, msg)

    def test_unknown_arg_rejected(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "notepad", "extra": "bad"}})
        self.assertFalse(ok)
        self.assertIn("Unknown arguments", msg)
        self.assertIn("extra", msg)

    def test_no_arguments_dict(self):
        ok, msg = router.validate_proposed_action({"action": "system_status", "arguments": "not_a_dict"})
        self.assertFalse(ok)
        self.assertIn("Action arguments must be an object", msg)

    def test_no_action_name(self):
        ok, msg = router.validate_proposed_action({"arguments": {}})
        self.assertFalse(ok)
        self.assertIn("Action name is missing", msg)

    def test_empty_action_name(self):
        ok, msg = router.validate_proposed_action({"action": "  ", "arguments": {}})
        self.assertFalse(ok)
        self.assertIn("Action name is missing", msg)

    def test_not_a_dict(self):
        ok, msg = router.validate_proposed_action("not_a_dict")
        self.assertFalse(ok)
        self.assertIn("Proposed action must be a dictionary", msg)

    def test_action_not_in_allowlist(self):
        ok, msg = router.validate_proposed_action({"action": "launch_missile", "arguments": {}})
        self.assertFalse(ok)
        self.assertIn("not in the allow-listed schema", msg)

    def test_custom_allowed_schemas(self):
        custom = {"custom_action": {"required": ["x"], "optional": [], "permission": None}}
        ok, msg = router.validate_proposed_action({"action": "custom_action", "arguments": {"x": 1}}, allowed_schemas=custom)
        self.assertTrue(ok, msg)

    def test_custom_schema_overrides_builtin(self):
        custom = {"open_app": {"required": ["different"], "optional": [], "permission": None}}
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "notepad"}}, allowed_schemas=custom)
        self.assertFalse(ok)
        self.assertIn("Missing required argument 'different'", msg)


class TestValidateProposedActionDangerousPatterns(unittest.TestCase):
    """Test rejection of dangerous command patterns and shell metacharacters."""

    def test_rejects_cmd_exe(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "cmd.exe"}})
        self.assertFalse(ok)
        self.assertIn("Rejected dangerous argument pattern", msg)

    def test_rejects_powershell(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "powershell"}})
        self.assertFalse(ok)

    def test_rejects_pwsh(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "pwsh"}})
        self.assertFalse(ok)

    def test_rejects_wscript(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "wscript"}})
        self.assertFalse(ok)

    def test_rejects_cscript(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "cscript"}})
        self.assertFalse(ok)

    def test_rejects_mshta(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "mshta"}})
        self.assertFalse(ok)

    def test_rejects_rundll32(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "rundll32"}})
        self.assertFalse(ok)

    def test_rejects_regsvr32(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "regsvr32"}})
        self.assertFalse(ok)

    def test_rejects_certutil(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "certutil"}})
        self.assertFalse(ok)

    def test_rejects_bitsadmin(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "bitsadmin"}})
        self.assertFalse(ok)

    def test_rejects_schtasks(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "schtasks"}})
        self.assertFalse(ok)

    def test_rejects_reg_exe(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "reg.exe"}})
        self.assertFalse(ok)

    def test_rejects_regedit(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "regedit"}})
        self.assertFalse(ok)

    def test_rejects_bcdedit(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "bcdedit"}})
        self.assertFalse(ok)

    def test_rejects_diskpart(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "diskpart"}})
        self.assertFalse(ok)

    def test_rejects_icacls(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "icacls"}})
        self.assertFalse(ok)

    def test_rejects_takeown(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "takeown"}})
        self.assertFalse(ok)

    def test_rejects_format(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "format c:"}})
        self.assertFalse(ok)

    def test_rejects_del_slash(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "del /f"}})
        self.assertFalse(ok)

    def test_rejects_erase_slash(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "erase /f"}})
        self.assertFalse(ok)

    def test_rejects_rmdir_s(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "rmdir /s"}})
        self.assertFalse(ok)

    def test_rejects_rd_s(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "rd /s"}})
        self.assertFalse(ok)

    def test_rejects_rm_rf(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "rm -rf"}})
        self.assertFalse(ok)

    def test_rejects_remove_item(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "remove-item"}})
        self.assertFalse(ok)

    def test_rejects_shutdown(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "shutdown /r"}})
        self.assertFalse(ok)

    def test_rejects_restart_computer(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "restart-computer"}})
        self.assertFalse(ok)

    def test_rejects_taskkill_f_im_explorer(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "taskkill /f /im explorer"}})
        self.assertFalse(ok)

    def test_rejects_net_user(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "net user"}})
        self.assertFalse(ok)

    def test_rejects_cipher_w(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "cipher /w"}})
        self.assertFalse(ok)

    def test_regex_blocks_rm_rf_variants(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "rm -rf /"}})
        self.assertFalse(ok)

    def test_regex_blocks_del_with_slash(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "del /q file.txt"}})
        self.assertFalse(ok)

    def test_regex_blocks_rmdir_with_s(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "rmdir /s /q dir"}})
        self.assertFalse(ok)

    def test_regex_blocks_rd_with_s(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "rd /s dir"}})
        self.assertFalse(ok)

    def test_regex_blocks_format_drive(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "format c:"}})
        self.assertFalse(ok)

    def test_regex_blocks_shutdown_variants(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "shutdown /s /t 0"}})
        self.assertFalse(ok)

    def test_regex_blocks_taskkill_f(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "taskkill /f /im notepad.exe"}})
        self.assertFalse(ok)

    def test_shell_metacharacters_rejected_in_open_app(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "notepad && calc"}})
        self.assertFalse(ok)
        self.assertIn("shell metacharacters", msg)

    def test_shell_metacharacters_rejected_in_app_control(self):
        ok, msg = router.validate_proposed_action({"action": "app_control", "arguments": {"action": "close", "app": "notepad; dir"}})
        self.assertFalse(ok)
        self.assertIn("shell metacharacters", msg)

    def test_shell_metacharacters_rejected_in_open_folder(self):
        ok, msg = router.validate_proposed_action({"action": "open_folder", "arguments": {"path": "C:\\Users && echo hi"}})
        self.assertFalse(ok)
        self.assertIn("shell metacharacters", msg)

    def test_shell_metacharacters_pipe(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "notepad | calc"}})
        self.assertFalse(ok)

    def test_shell_metacharacters_semicolon(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "notepad; calc"}})
        self.assertFalse(ok)

    def test_shell_metacharacters_backtick(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "notepad `calc`"}})
        self.assertFalse(ok)

    def test_shell_metacharacters_redirect(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "notepad > out.txt"}})
        self.assertFalse(ok)

    def test_shell_metacharacters_subshell(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "notepad $(calc)"}})
        self.assertFalse(ok)

    def test_shell_metacharacters_and_and(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "notepad && calc"}})
        self.assertFalse(ok)

    def test_shell_metacharacters_or_or(self):
        ok, msg = router.validate_proposed_action({"action": "open_app", "arguments": {"app": "notepad || calc"}})
        self.assertFalse(ok)


class TestValidateProposedActionUrlScheme(unittest.TestCase):
    """Test URL scheme validation for open_url action."""

    def test_allows_http(self):
        ok, msg = router.validate_proposed_action({"action": "open_url", "arguments": {"url": "http://example.com"}})
        self.assertTrue(ok, msg)

    def test_allows_https(self):
        ok, msg = router.validate_proposed_action({"action": "open_url", "arguments": {"url": "https://example.com"}})
        self.assertTrue(ok, msg)

    def test_rejects_file_scheme(self):
        ok, msg = router.validate_proposed_action({"action": "open_url", "arguments": {"url": "file:///etc/passwd"}})
        self.assertFalse(ok)
        self.assertIn("Rejected unsupported URL scheme 'file:'", msg)

    def test_rejects_javascript_scheme(self):
        ok, msg = router.validate_proposed_action({"action": "open_url", "arguments": {"url": "javascript:alert(1)"}})
        self.assertFalse(ok)
        self.assertIn("Rejected unsupported URL scheme 'javascript:'", msg)

    def test_rejects_data_scheme(self):
        ok, msg = router.validate_proposed_action({"action": "open_url", "arguments": {"url": "data:text/html,<script>alert(1)</script>"}})
        self.assertFalse(ok)
        self.assertIn("Rejected unsupported URL scheme 'data:'", msg)

    def test_rejects_vbscript_scheme(self):
        ok, msg = router.validate_proposed_action({"action": "open_url", "arguments": {"url": "vbscript:msgbox(1)"}})
        self.assertFalse(ok)

    def test_rejects_ftp_scheme(self):
        ok, msg = router.validate_proposed_action({"action": "open_url", "arguments": {"url": "ftp://example.com"}})
        self.assertFalse(ok)

    def test_rejects_custom_scheme(self):
        ok, msg = router.validate_proposed_action({"action": "open_url", "arguments": {"url": "myapp://action"}})
        self.assertFalse(ok)

    def test_allows_url_without_scheme(self):
        ok, msg = router.validate_proposed_action({"action": "open_url", "arguments": {"url": "example.com"}})
        self.assertTrue(ok, msg)


class TestValidateProposedActionNumericBounds(unittest.TestCase):
    """Test numeric bounds validation for volume and brightness."""

    def test_volume_value_0_allowed(self):
        ok, msg = router.validate_proposed_action({"action": "volume_control", "arguments": {"action": "set", "value": 0}})
        self.assertTrue(ok, msg)

    def test_volume_value_100_allowed(self):
        ok, msg = router.validate_proposed_action({"action": "volume_control", "arguments": {"action": "set", "value": 100}})
        self.assertTrue(ok, msg)

    def test_volume_value_50_allowed(self):
        ok, msg = router.validate_proposed_action({"action": "volume_control", "arguments": {"action": "set", "value": 50}})
        self.assertTrue(ok, msg)

    def test_volume_value_negative_rejected(self):
        ok, msg = router.validate_proposed_action({"action": "volume_control", "arguments": {"action": "set", "value": -1}})
        self.assertFalse(ok)
        self.assertIn("must be between 0 and 100", msg)

    def test_volume_value_over_100_rejected(self):
        ok, msg = router.validate_proposed_action({"action": "volume_control", "arguments": {"action": "set", "value": 101}})
        self.assertFalse(ok)
        self.assertIn("must be between 0 and 100", msg)

    def test_volume_value_non_int_rejected(self):
        ok, msg = router.validate_proposed_action({"action": "volume_control", "arguments": {"action": "set", "value": "loud"}})
        self.assertFalse(ok)
        self.assertIn("must be an integer", msg)

    def test_volume_value_float_truncated(self):
        # int(50.5) -> 50, so float is accepted but truncated
        ok, msg = router.validate_proposed_action({"action": "volume_control", "arguments": {"action": "set", "value": 50.5}})
        self.assertTrue(ok, msg)

    def test_brightness_value_bounds(self):
        ok, msg = router.validate_proposed_action({"action": "brightness_control", "arguments": {"action": "set", "value": 75}})
        self.assertTrue(ok, msg)

    def test_brightness_value_negative_rejected(self):
        ok, msg = router.validate_proposed_action({"action": "brightness_control", "arguments": {"action": "set", "value": -5}})
        self.assertFalse(ok)

    def test_brightness_value_over_100_rejected(self):
        ok, msg = router.validate_proposed_action({"action": "brightness_control", "arguments": {"action": "set", "value": 150}})
        self.assertFalse(ok)

    def test_volume_action_up_down_no_value_check(self):
        ok, msg = router.validate_proposed_action({"action": "volume_control", "arguments": {"action": "up", "steps": 5}})
        self.assertTrue(ok, msg)

    def test_brightness_action_up_down_no_value_check(self):
        ok, msg = router.validate_proposed_action({"action": "brightness_control", "arguments": {"action": "down", "amount": 10}})
        self.assertTrue(ok, msg)


class TestValidateProposedActionEdgeCases(unittest.TestCase):
    """Test edge cases and structural validation."""

    def test_delete_file_requires_confirm_optional(self):
        ok, msg = router.validate_proposed_action({"action": "delete_file", "arguments": {"path": "/tmp/x.txt"}})
        self.assertTrue(ok, msg)

    def test_delete_file_confirm_optional(self):
        ok, msg = router.validate_proposed_action({"action": "delete_file", "arguments": {"path": "/tmp/x.txt", "confirm": True}})
        self.assertTrue(ok, msg)

    def test_calculator_operation_expression_required(self):
        ok, msg = router.validate_proposed_action({"action": "calculator_operation", "arguments": {"expression": "2+2"}})
        self.assertTrue(ok, msg)

    def test_calculator_missing_expression(self):
        ok, msg = router.validate_proposed_action({"action": "calculator_operation", "arguments": {}})
        self.assertFalse(ok)
        self.assertIn("Missing required argument 'expression'", msg)

    def test_write_text_file_both_required(self):
        ok, msg = router.validate_proposed_action({"action": "write_text_file", "arguments": {"filename": "x.txt", "text": "hello"}})
        self.assertTrue(ok, msg)

    def test_write_text_file_missing_filename(self):
        ok, msg = router.validate_proposed_action({"action": "write_text_file", "arguments": {"text": "hello"}})
        self.assertFalse(ok)
        self.assertIn("Missing required argument 'filename'", msg)

    def test_write_text_file_missing_text(self):
        ok, msg = router.validate_proposed_action({"action": "write_text_file", "arguments": {"filename": "x.txt"}})
        self.assertFalse(ok)
        self.assertIn("Missing required argument 'text'", msg)

    def test_hotkey_requires_keys(self):
        ok, msg = router.validate_proposed_action({"action": "hotkey", "arguments": {"keys": ["ctrl", "c"]}})
        self.assertTrue(ok, msg)

    def test_hotkey_missing_keys(self):
        ok, msg = router.validate_proposed_action({"action": "hotkey", "arguments": {}})
        self.assertFalse(ok)

    def test_mouse_control_requires_action(self):
        ok, msg = router.validate_proposed_action({"action": "mouse_control", "arguments": {"action": "move", "x": 100, "y": 200}})
        self.assertTrue(ok, msg)

    def test_mouse_control_missing_action(self):
        ok, msg = router.validate_proposed_action({"action": "mouse_control", "arguments": {"x": 100}})
        self.assertFalse(ok)
        self.assertIn("Missing required argument 'action'", msg)

    def test_clipboard_control_action_required(self):
        ok, msg = router.validate_proposed_action({"action": "clipboard_control", "arguments": {"action": "get"}})
        self.assertTrue(ok, msg)

    def test_memory_control_action_required(self):
        ok, msg = router.validate_proposed_action({"action": "memory_control", "arguments": {"action": "set", "key": "k", "value": "v"}})
        self.assertTrue(ok, msg)

    def test_task_control_action_required(self):
        ok, msg = router.validate_proposed_action({"action": "task_control", "arguments": {"action": "add", "title": "Task"}})
        self.assertTrue(ok, msg)

    def test_nova_control_action_required(self):
        ok, msg = router.validate_proposed_action({"action": "nova_control", "arguments": {"action": "toggle_bot"}})
        self.assertTrue(ok, msg)

    def test_hand_gesture_control_action_required(self):
        ok, msg = router.validate_proposed_action({"action": "hand_gesture_control", "arguments": {"action": "start"}})
        self.assertTrue(ok, msg)

    def test_manage_permission_action_required(self):
        ok, msg = router.validate_proposed_action({"action": "manage_permission", "arguments": {"action": "grant", "category": "screen_view"}})
        self.assertTrue(ok, msg)

    def test_walkthrough_control_action_required(self):
        ok, msg = router.validate_proposed_action({"action": "walkthrough_control", "arguments": {"action": "start", "goal": "demo"}})
        self.assertTrue(ok, msg)

    def test_workflow_control_action_required(self):
        ok, msg = router.validate_proposed_action({"action": "workflow_control", "arguments": {"action": "play", "name": "demo"}})
        self.assertTrue(ok, msg)

    def test_point_at_screen_question_optional(self):
        ok, msg = router.validate_proposed_action({"action": "point_at_screen", "arguments": {"question": "what is this?"}})
        self.assertTrue(ok, msg)

    def test_point_at_screen_no_args(self):
        ok, msg = router.validate_proposed_action({"action": "point_at_screen", "arguments": {}})
        self.assertTrue(ok, msg)

    def test_inspect_screen_query_optional(self):
        ok, msg = router.validate_proposed_action({"action": "inspect_screen", "arguments": {"query": "find errors"}})
        self.assertTrue(ok, msg)

    def test_cancel_operation_no_args(self):
        ok, msg = router.validate_proposed_action({"action": "cancel_operation", "arguments": {}})
        self.assertTrue(ok, msg)

    def test_offline_capabilities_no_args(self):
        ok, msg = router.validate_proposed_action({"action": "offline_capabilities", "arguments": {}})
        self.assertTrue(ok, msg)

    def test_local_knowledge_control_action_required(self):
        ok, msg = router.validate_proposed_action({"action": "local_knowledge_control", "arguments": {"action": "list"}})
        self.assertTrue(ok, msg)

    def test_search_local_files_query_required(self):
        ok, msg = router.validate_proposed_action({"action": "search_local_files", "arguments": {"query": "budget"}})
        self.assertTrue(ok, msg)

    def test_search_local_files_missing_query(self):
        ok, msg = router.validate_proposed_action({"action": "search_local_files", "arguments": {}})
        self.assertFalse(ok)
        self.assertIn("Missing required argument 'query'", msg)

    def test_run_safe_python_code_required(self):
        ok, msg = router.validate_proposed_action({"action": "run_safe_python", "arguments": {"code": "print(1+1)"}})
        self.assertTrue(ok, msg)

    def test_run_safe_python_missing_code(self):
        ok, msg = router.validate_proposed_action({"action": "run_safe_python", "arguments": {}})
        self.assertFalse(ok)
        self.assertIn("Missing required argument 'code'", msg)

    def test_run_safe_python_timeout_optional(self):
        ok, msg = router.validate_proposed_action({"action": "run_safe_python", "arguments": {"code": "print(1)", "timeout_seconds": 3.0}})
        self.assertTrue(ok, msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
