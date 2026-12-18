"""Nova - single-file glass UI for the PC voice assistant. Run: python ui.py"""
import sys, math, random, time, os, html, json, winreg, threading
from pathlib import Path
from PySide6.QtCore import Qt, QProcess, QProcessEnvironment, QTimer, QSettings, QPointF, QRectF, QPoint, QEvent, Signal, QObject, QThread, QPropertyAnimation, QVariantAnimation, QEasingCurve, QAbstractAnimation
from PySide6.QtGui import QColor as C, QPainter, QPen, QBrush, QRadialGradient, QLinearGradient, QPainterPath, QCursor, QGuiApplication, QIcon, QPixmap, QShortcut, QKeySequence
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QFrame, QLabel, QPushButton, QVBoxLayout, QHBoxLayout,
                               QGridLayout, QStackedWidget, QTextEdit, QLineEdit, QMessageBox, QInputDialog, QSlider, QSizeGrip, QMenu, QSystemTrayIcon, QDialog, QListWidget, QListWidgetItem, QScrollArea, QComboBox, QCheckBox, QFileDialog, QProgressBar)
from permissions import CATEGORIES, PermissionManager
from wake_word import WakeWordListener
from nova_companion_bridge import CompanionBridge
from nova_lifecycle import LifecycleManager, SingleInstanceGuard
from nova_voice_control import VoiceControlState, match_voice_control_command
from nova_offline_ai import OllamaClient, RECOMMENDED_4GB_TEXT_MODELS, RECOMMENDED_4GB_VISION_MODELS
from nova_local_knowledge import knowledge_store

_UI_OLLAMA = OllamaClient()
from nova_screen_pointing import RegionSelector, ScreenPointingService
from nova_walkthrough import Walkthrough, WalkthroughStep, walkthrough_from_plan
from nova_workflows import (
    Workflow, WorkflowStep, WorkflowRecorder, WorkflowStore, WorkflowPlayer,
    list_workflow_templates, instantiate_template, WorkflowDebugger,
)
from nova_onboarding import (
    detect_local_capabilities, save_gemini_api_key, should_show_onboarding,
)
from nova_spotlight import SpotlightBar
from nova_chat_history import ChatHistoryStore
from nova_attachments import (
    PreparedAttachment, build_attachment_prompt, format_attachment_size,
    prepare_attachment,
)
from nova_clipboard_ai import (
    build_clipboard_prompt, prepare_clipboard_qimage_jpeg_b64, prepare_clipboard_text,
)
from nova_productivity import (
    MeetingNotesResult, build_daily_briefing, fetch_ics_events_today,
    load_calendar_ics_url, open_gmail_compose, open_google_calendar_event,
    process_meeting_notes, save_calendar_ics_url,
)
from nova_copilot import (
    LectureSession, build_error_doctor_prompt, build_snap_solve_prompt,
    detect_active_app_context, get_foreground_window_title,
    match_nova_ui_voice_command, parse_voice_confirmation,
)
from nova_workspace import (
    FocusTimerState, launch_workspace_targets, load_workspace_modes,
    match_workspace_voice_command,
)
from nova_updater import (
    APP_VERSION, RELEASES_PAGE_URL, UpdateCheckResult, DownloadResult,
    apply_verified_source_zip_update, check_for_updates, download_update_installer,
    format_size_mb, is_source_zip_asset, is_trusted_release_url,
    launch_verified_installer, open_trusted_release_url,
)

from bot import DesktopBot, STATES, cl, ease, glow, gold, hl, lgrad, onyx, pearl, rgrad, st
from ui_dialogs import (
    MicSensitivityWidget, MicWaveformCanvas, OnboardingWizardDialog, PermissionDialog,
    WalkthroughHighlightOverlay, WorkflowEditorDialog, WorkflowStepConfirmDialog,
    WorkflowTemplatesDialog, WorkflowDebuggerDialog,
)
from ui_theme import (
    APP_NAME, BOT_NAMES, GlassRoot, HoverGlowFilter, MENU_CSS, NavPill, ORB, OrbWidget, ROOT,
    STYLE, THEME_ORDER, THEMES, ToggleSwitch, WakeSignal, _make_tray_icon,
    apply_backdrop, build_theme_stylesheet, get_theme, is_run_at_startup,
    set_run_at_startup,
)


class Nova(QMainWindow):
    _daily_briefing_ready = Signal(str)
    _orb_state_sig = Signal(str)

    def __init__(self):
        super().__init__(None, Qt.Window | Qt.FramelessWindowHint); self.setWindowTitle(f'{APP_NAME} — Personal AI'); self.resize(1240, 800); self.setMinimumSize(980, 650)
        self.setAttribute(Qt.WA_TranslucentBackground); self.setAttribute(Qt.WA_NoSystemBackground); self.setAutoFillBackground(False)
        self.settings = QSettings('Nova', 'Nova'); self.glass_mode = 'clear' if str(self.settings.value('glass_mode', 'frost')) == 'clear' else 'frost'
        try: self.tint = cl(int(self.settings.value('tint', 224)), 145, 252)
        except (TypeError, ValueError): self.tint = 224
        self.wake_enabled = str(self.settings.value('wake_enabled', 'true')).lower() != 'false'
        # Default: clicking X on the main window fully exits Glass Nova (close_to_tray is opt-in)
        self.minimize_to_tray = str(self.settings.value('close_to_tray', 'false')).lower() == 'true'
        self.text_mode_active = str(self.settings.value('text_mode_active', 'false')).lower() == 'true'
        try: self.mic_sensitivity = max(0, min(100, int(self.settings.value('mic_sensitivity', 68))))
        except (TypeError, ValueError): self.mic_sensitivity = 68
        self.mic_auto_nearest = str(self.settings.value('mic_auto_nearest', 'false')).lower() == 'true'
        self._mic_sens_widgets = []
        self._force_quit = False
        self._quitting = False
        self._instance_guard = None
        self.lifecycle = LifecycleManager(on_log=self.append_log)
        saved_voice_out = False if self.text_mode_active else (str(self.settings.value('voice_output', 'true')).lower() != 'false')
        self.voice_state = VoiceControlState(
            mic_listening=False,
            spoken_replies=saved_voice_out,
            wake_word_enabled=self.wake_enabled,
            text_mode_locked=self.text_mode_active,
        )
        saved_ai_mode = str(self.settings.value('ai_mode', 'hybrid')).strip().lower()
        self.ai_mode = saved_ai_mode if saved_ai_mode in ('offline', 'hybrid', 'online') else 'hybrid'
        try:
            import screen_agent
            screen_agent.set_offline_mode(self.ai_mode == 'offline')
        except Exception:
            pass
        self.auto_start_mic = str(self.settings.value('auto_start_mic', 'false')).strip().lower() == 'true'
        saved_theme = str(self.settings.value('ui_theme', 'cyan')).strip().lower()
        self.theme_key = saved_theme if saved_theme in THEMES else 'cyan'
        self._theme_buttons = {}
        self._theme_toggles = []
        self._hover_glows = []
        self._setting_switches = {}
        self.ai_provider = 'Local'
        self.gesture_active = False
        self._active_perm_dialogs = {}
        self.chat_history = ChatHistoryStore()
        self.chat_entries, self._awaiting_reply = self.chat_history.get_active_entries(), False
        self._chat_search_query = ''
        self._pending_attachment: PreparedAttachment | None = None
        self._last_notes_result: MeetingNotesResult | None = None
        self.workspace_modes = load_workspace_modes()
        self.focus_timer = FocusTimerState()
        self.lecture_session = LectureSession()
        self._focus_tick_count = 0
        self._focus_tick_timer = QTimer(self, timeout=self._on_focus_timer_tick)
        self._daily_briefing_ready.connect(self._on_daily_briefing_ready)
        self.setAcceptDrops(True)
        self._chat_timer = QTimer(self, singleShot=True, timeout=self._render_chat)
        self.voice_output = saved_voice_out
        self.mic_on = self.mic_starting = self._stopping = self._fatal_shown = False
        self.backend_state, self._pending, self._out_raw, self._err_raw, self._err_tail = 'stopped', [], b'', b'', []
        self.process = QProcess(self); self.process.setWorkingDirectory(str(ROOT))
        env = QProcessEnvironment.systemEnvironment(); env.insert('PYTHONIOENCODING', 'utf-8'); env.insert('PYTHONUTF8', '1'); env.insert('PYTHONUNBUFFERED', '1')
        self.process.setProcessEnvironment(env)
        self.process.started.connect(self._backend_started)
        self.process.readyReadStandardOutput.connect(self._read_stdout)
        self.process.readyReadStandardError.connect(self._read_stderr)
        self.process.finished.connect(self.backend_finished)
        self.process.errorOccurred.connect(self._backend_error)
        self.bots, self.assistant_state, self._bot_error = {}, 'idle', ''
        self.bot_kind = str(self.settings.value('bot_kind', 'mechanical'))
        if self.bot_kind not in BOT_NAMES: self.bot_kind = 'mechanical'
        # If settings contain an unsupported companion choice, use NOVA's original robot.
        self.orb = self._make_bot(self.bot_kind)
        if self.orb is None:
            self.bot_kind = 'mechanical'; self.settings.setValue('bot_kind', self.bot_kind)
            self.orb = self._make_bot('mechanical')
        self.show_companion = str(self.settings.value('show_companion', 'true')).strip().lower() != 'false'
        if self.orb is not None:
            if self.show_companion:
                if hasattr(self.orb, 'show_bot'):
                    self.orb.show_bot()
                else:
                    self.orb.show()
            else:
                self.orb.hide()
        self.companion_bridge = CompanionBridge(
            show_companion=self._show_companion_only,
            hide_companion=self._hide_companion_only,
            bring_main_window_forward=self.open_main_window,
            is_visible=lambda: bool(self.orb and self.orb.isVisible()),
        )
        self.walkthrough_overlay = WalkthroughHighlightOverlay()
        self._active_region_selector = None
        self._saved_workflows_cache = []
        self._workflow_recording = False
        self._skycore_state = {'state': 'IDLE', 'active': False}
        self._skycore_overlay = None
        self._skycore_pill = None
        self._orb_state_sig.connect(self.set_orb_state)
        self.screen_pointing_service = ScreenPointingService(
            request_screen_permission=self._request_local_screen_permission,
            capture_region_jpeg=self._capture_selected_region_jpeg,
            analyze_region=self._analyze_selected_region,
        )
        self.root = GlassRoot(); self.root.set_tint(self.tint); self.setCentralWidget(self.root)
        self.lay = QVBoxLayout(self.root); self.lay.setContentsMargins(32, 26, 32, 32); self.lay.setSpacing(10)
        tb = QHBoxLayout(); tb.setContentsMargins(8, 2, 2, 0); tb.setSpacing(8)
        self.top_brand_lbl = QLabel(f'◉  {APP_NAME.upper()}'); self.top_brand_lbl.setStyleSheet('font-weight:700;color:#b7f4ff'); tb.addWidget(self.top_brand_lbl)
        self.wake_badge = QLabel('👂 Wake Word: Active (Local)')
        self.wake_badge.setStyleSheet('padding:3px 10px;background:rgba(30,120,180,90);border:1px solid rgba(80,210,255,140);border-radius:10px;font-size:9pt;font-weight:600;color:#a5f1ff')
        self.wake_badge.setToolTip('Local offline wake-word monitoring status (separate from conversational microphone listening)')
        tb.addWidget(self.wake_badge)
        self.mode_badge = QPushButton('⚡ Hybrid • Starting')
        self.mode_badge.setFlat(True)
        self.mode_badge.setCursor(Qt.PointingHandCursor)
        self.mode_badge.setStyleSheet('padding:3px 10px;background:rgba(45,75,145,110);border:1px solid rgba(110,180,255,135);border-radius:10px;font-size:9pt;font-weight:600;color:#cde8ff')
        self.mode_badge.setToolTip('Click to switch AI mode: Hybrid → Online → Offline')
        self.mode_badge.clicked.connect(self.cycle_ai_mode)
        tb.addWidget(self.mode_badge)
        self.screen_badge = QLabel('👁 Screen Active')
        self.screen_badge.setStyleSheet('padding:3px 10px;background:rgba(20,160,180,140);border:1px solid #39e5ff;border-radius:10px;font-size:9pt;font-weight:700;color:#ffffff')
        self.screen_badge.setToolTip('Nova is actively observing or capturing your screen')
        self.screen_badge.hide()
        tb.addWidget(self.screen_badge)
        self.control_badge = QLabel('🖱 Control Active')
        self.control_badge.setStyleSheet('padding:3px 10px;background:rgba(220,110,20,150);border:1px solid #ffa339;border-radius:10px;font-size:9pt;font-weight:700;color:#ffffff')
        self.control_badge.setToolTip('Nova is interacting with your mouse or keyboard')
        self.control_badge.hide()
        tb.addWidget(self.control_badge)
        self.gesture_badge = QLabel('🖐 Gesture Active')
        self.gesture_badge.setStyleSheet('padding:3px 10px;background:rgba(40,180,100,150);border:1px solid #55ff99;border-radius:10px;font-size:9pt;font-weight:700;color:#ffffff')
        self.gesture_badge.setToolTip('Hand Gesture Mouse Control is active via webcam')
        self.gesture_badge.hide()
        tb.addWidget(self.gesture_badge)
        self.state_badge = QLabel('● Idle')
        self.state_badge.setStyleSheet('padding:3px 10px;background:rgba(25,95,145,110);border:1px solid rgba(90,210,255,130);border-radius:10px;font-size:9pt;font-weight:600;color:#b8f4ff')
        self.state_badge.setToolTip('Current assistant runtime state')
        tb.addWidget(self.state_badge)
        self.focus_badge = self.button('⏱ Focus', self.stop_workspace_focus)
        self.focus_badge.setMinimumHeight(26)
        self.focus_badge.setStyleSheet('padding:3px 10px;border-radius:10px;font-size:9pt;font-weight:700;text-align:center;')
        self.focus_badge.setToolTip('Active Workspace Focus Timer — click to stop Focus Mode')
        self.focus_badge.hide()
        tb.addWidget(self.focus_badge)
        tb.addStretch(1)
        for txt, fn in (('—', self.showMinimized), ('□', self._toggle_max), ('×', self.close)):
            b = self.button(txt, fn, 'ctl'); b.setFixedSize(34, 28); tb.addWidget(b)
            if txt == '×':
                self.close_btn = b
                self.close_btn.setToolTip(
                    'Minimize Glass Nova to System Tray (use Tray → Exit Glass Nova to quit)'
                    if self.minimize_to_tray
                    else 'Close & Exit Glass Nova'
                )
        self.lay.addLayout(tb); content = QHBoxLayout(); content.setSpacing(16); self.lay.addLayout(content, 1)
        side = QFrame(); side.setObjectName('sidebar'); side.setFixedWidth(218); sl = QVBoxLayout(side); sl.setContentsMargins(16, 18, 16, 18); sl.setSpacing(8)
        brand = QLabel(f'◉  {APP_NAME.upper()}'); brand.setObjectName('brand'); sl.addWidget(brand)
        sub = QLabel('PERSONAL AI ASSISTANT'); sub.setObjectName('muted'); sub.setStyleSheet('font-size:8pt;letter-spacing:1px'); sl.addWidget(sub); sl.addSpacing(20)
        self.stack, self.nav_buttons = QStackedWidget(), []
        for i, (name, icon) in enumerate((('Overview', '⌂'), ('Chat && Voice', '◉'), ('Tasks && Memory', '▤'), ('Computer Tools', '▦'), ('Settings', '⚙'))):
            b = self.button(f'{icon}   {name}', lambda _=False, i=i: self.change_page(i), 'nav'); b.setCheckable(True); sl.addWidget(b); self.nav_buttons.append(b)
        sl.addStretch(1); self.status_dot = QLabel('●  Assistant stopped'); self.status_dot.setObjectName('muted'); sl.addWidget(self.status_dot)
        self.sidebar_gesture_btn = self.button('🖐  Hand Gesture: Off', self.toggle_hand_gesture)
        sl.addWidget(self.sidebar_gesture_btn)
        sl.addWidget(self.button('◉  Toggle Floating Bot', self.toggle_orb)); content.addWidget(side)
        right = QVBoxLayout(); right.setSpacing(14); content.addLayout(right, 1); top = QHBoxLayout()
        title = QLabel('Your personal AI workspace'); title.setObjectName('heading'); top.addWidget(title); top.addStretch()
        self.voice_btn = self.button('▶  Start voice assistant', self.toggle_voice, 'primary'); top.addWidget(self.voice_btn); right.addLayout(top)
        for pg in (self._overview(), self._chat(), self._tasks(), self._tools(), self._settings()): self.stack.addWidget(pg)
        right.addWidget(self.stack, 1); self.change_page(0); self.apply_ui_theme(self.theme_key, persist=False)
        self.grip = QSizeGrip(self.root); self.grip.setFixedSize(16, 16); self._glass_text()
        self.pill = NavPill(side); self.pill.set_theme(self.theme_key); self.pill.lower(); self.pill.hide(); curve = QEasingCurve(QEasingCurve.OutBack); curve.setOvershoot(1.1)
        self.pill_anim = QPropertyAnimation(self.pill, b'geometry', self); self.pill_anim.setDuration(430); self.pill_anim.setEasingCurve(curve)
        self.boost_anim = QVariantAnimation(self, startValue=1.0, endValue=0.0, duration=560, valueChanged=self.pill.set_boost); self.boost_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._layout_mode()
        # System Tray Icon
        self.tray_icon = QSystemTrayIcon(self)
        self.tray_icon.setIcon(_make_tray_icon())
        self.tray_icon.setToolTip(f'{APP_NAME} — Personal AI Assistant')

        tray_menu = QMenu()
        tray_menu.setStyleSheet(MENU_CSS)
        tray_menu.addAction('Open Glass Nova', self.open_main_window)
        self.tray_spotlight_act = tray_menu.addAction('⚡ Quick-Ask Spotlight (Alt + Space)', self.toggle_spotlight)
        self.tray_clipboard_act = tray_menu.addAction('📋 Smart Clipboard AI (Alt + Shift + C)', self.open_smart_clipboard_ai)
        self.tray_gesture_act = tray_menu.addAction('Hand Gesture Mouse: Off', self.toggle_hand_gesture)
        self.tray_wake_act = tray_menu.addAction('Wake Word: Active', self.toggle_wake_word)
        self.tray_voice_out_act = tray_menu.addAction('Spoken Replies: On', self.toggle_voice_output)
        self.tray_startup_act = tray_menu.addAction('Start with Windows', self.toggle_startup)
        self.tray_startup_act.setCheckable(True)
        self.tray_startup_act.setChecked(is_run_at_startup())
        tray_menu.addSeparator()
        tray_menu.addAction(f'Exit {APP_NAME}', self.quit_app)

        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()

        # Wake-word listener & signals
        self._wake_signal = WakeSignal()
        self._wake_signal.detected.connect(self._handle_wake_word_qt)
        self._wake_signal.status.connect(self._handle_wake_status_qt)

        self.wake_listener = WakeWordListener(
            on_detected=lambda: self._wake_signal.detected.emit(),
            on_status_change=lambda s: self._wake_signal.status.emit(s)
        )
        if self.wake_enabled and not self.text_mode_active:
            self.wake_listener.start()
        elif self.text_mode_active:
            self._update_wake_badge(paused=True)
        else:
            self._handle_wake_status_qt('stopped')
        self.shortcut_key_str = str(self.settings.value('companion_shortcut', 'Ctrl+Shift+N') or 'Ctrl+Shift+N')
        self._companion_shortcut = QShortcut(QKeySequence(self.shortcut_key_str), self)
        self._companion_shortcut.setContext(Qt.ApplicationShortcut)
        self._companion_shortcut.activated.connect(self.toggle_orb)
        self._point_shortcut = QShortcut(QKeySequence('Ctrl+Shift+P'), self)
        self._point_shortcut.setContext(Qt.ApplicationShortcut)
        self._point_shortcut.activated.connect(self.start_screen_pointing_ui)
        self._spotlight_hotkey_label = 'Alt + Space'
        self._spotlight_turn_active = False
        self.spotlight = SpotlightBar(shortcut_label=self._spotlight_hotkey_label)
        self.spotlight.apply_theme(self.theme_key)
        self.spotlight.submitted.connect(self._on_spotlight_submitted)
        self.spotlight.mic_toggled.connect(self.toggle_voice)
        self.spotlight.spoken_reply_toggled.connect(self.toggle_voice_output)
        self.spotlight.point_screen_requested.connect(self._spotlight_point_at_screen)
        self.spotlight.clipboard_load_requested.connect(self.open_smart_clipboard_ai)
        self.spotlight.clipboard_action_requested.connect(self._on_spotlight_clipboard_action)
        self.spotlight.clipboard_image_requested.connect(self._on_spotlight_clipboard_image)
        self.spotlight.open_chat_requested.connect(self.open_chat_page)
        self.spotlight.exit_requested.connect(self.quit_app)
        self.spotlight.context_action_requested.connect(self._on_spotlight_context_action)
        self.spotlight.set_app_context(detect_active_app_context(''))
        self._spotlight_shortcut = QShortcut(QKeySequence('Alt+Space'), self)
        self._spotlight_shortcut.setContext(Qt.ApplicationShortcut)
        self._spotlight_shortcut.activated.connect(self.toggle_spotlight)
        self._clipboard_hotkey_label = 'Alt + Shift + C'
        self._clipboard_shortcut = QShortcut(QKeySequence('Alt+Shift+C'), self)
        self._clipboard_shortcut.setContext(Qt.ApplicationShortcut)
        self._clipboard_shortcut.activated.connect(self.open_smart_clipboard_ai)
        self._ultra_shortcut = QShortcut(QKeySequence('Ctrl+Shift+U'), self)
        self._ultra_shortcut.setContext(Qt.ApplicationShortcut)
        self._ultra_shortcut.activated.connect(self.toggle_skycore_ultra_mode)
        self._global_hotkeys_registered = False
        self._register_lifecycle_components()
        QTimer.singleShot(300, self._register_win32_global_hotkeys)
        QTimer.singleShot(200, self._auto_start_backend)

    def _register_lifecycle_components(self):
        """Register all UI-owned resources with LifecycleManager for ordered, error-isolated shutdown."""
        self.lifecycle.register('instance_guard', stop_fn=lambda: self._instance_guard.release() if getattr(self, '_instance_guard', None) else None, priority=10)
        self.lifecycle.register('tray_icon', stop_fn=lambda: self.tray_icon.hide() if hasattr(self, 'tray_icon') else None, priority=20)
        self.lifecycle.register('companions', stop_fn=self._close_all_companions, priority=30)
        self.lifecycle.register('backend', stop_fn=self.shutdown_backend, priority=40)
        self.lifecycle.register('wake_listener', stop_fn=lambda: self.wake_listener.stop() if getattr(self, 'wake_listener', None) else None, priority=50)
        self.lifecycle.register('update_download_worker', stop_fn=self._stop_download_worker, priority=54)
        self.lifecycle.register('update_worker', stop_fn=self._stop_update_worker, priority=55)
        self.lifecycle.register('overlays_and_dialogs', stop_fn=self._close_overlays_and_dialogs, priority=60)
        self.lifecycle.register('hotkeys', stop_fn=self._unregister_win32_global_hotkeys, priority=70)
        self.lifecycle.start_all()
        QTimer.singleShot(450, self._maybe_show_first_run_onboarding)
        QTimer.singleShot(650, self._maybe_auto_start_mic)

    def _close_overlays_and_dialogs(self):
        if hasattr(self, 'chat_history') and self.chat_history is not None:
            self.chat_history.update_active_entries(getattr(self, 'chat_entries', []), persist=True)
        if hasattr(self, '_chat_timer') and self._chat_timer:
            self._chat_timer.stop()
        if hasattr(self, '_focus_tick_timer') and self._focus_tick_timer:
            self._focus_tick_timer.stop()
        if hasattr(self, 'spotlight') and self.spotlight is not None:
            self.spotlight.hide()
            self.spotlight.close()
        if getattr(self, '_active_region_selector', None) is not None:
            self._active_region_selector.close()
            self._active_region_selector = None
        for dlg in list(getattr(self, '_active_perm_dialogs', {}).values()):
            dlg.reject()
        self._active_perm_dialogs.clear()
        if getattr(self, '_active_wf_confirm_dlg', None) is not None:
            try:
                self._active_wf_confirm_dlg._on_cancel()
            except Exception:
                pass
            self._active_wf_confirm_dlg = None
        if hasattr(self, 'walkthrough_overlay') and self.walkthrough_overlay:
            self.walkthrough_overlay.hide_target()
            self.walkthrough_overlay.close()

    def _close_all_companions(self):
        for b in self.bots.values():
            b.close()

    def _maybe_show_first_run_onboarding(self):
        if should_show_onboarding(self.settings):
            self.open_onboarding_wizard()

    def _maybe_auto_start_mic(self):
        if os.environ.get('QT_QPA_PLATFORM', '').strip().lower() == 'offscreen':
            return
        if self.auto_start_mic and not self.text_mode_active and not self.mic_on and not self.mic_starting:
            self.toggle_voice()

    def _update_auto_mic_btn_text(self):
        if hasattr(self, 'auto_mic_btn'):
            self.auto_mic_btn.setText(
                f"🎙  Auto-Start Mic on Launch: {'On' if self.auto_start_mic else 'Off'}"
            )
        self._sync_setting_switch('auto_mic', self.auto_start_mic)

    def toggle_auto_start_mic(self):
        self.auto_start_mic = not self.auto_start_mic
        self.settings.setValue('auto_start_mic', 'true' if self.auto_start_mic else 'false')
        self._update_auto_mic_btn_text()
        self.append_log(f"[Setup] Auto-start mic on launch {'enabled' if self.auto_start_mic else 'disabled'}.")

    def open_onboarding_wizard(self):
        dlg = OnboardingWizardDialog(
            self,
            capabilities=detect_local_capabilities(local_dir=ROOT),
            current_bot_kind=self.bot_kind,
            current_text_only=self.text_mode_active,
            current_auto_start_mic=self.auto_start_mic,
        )
        accepted = dlg.exec() == QDialog.Accepted
        self.settings.setValue('onboarding_completed', 'true')
        if accepted and dlg.result_config:
            self._apply_onboarding_config(dlg.result_config)

    def _apply_onboarding_config(self, cfg: dict):
        self.settings.setValue('onboarding_completed', 'true')
        if not isinstance(cfg, dict):
            return

        # 1. AI mode & optional Gemini API key (never log the raw key)
        desired_mode = 'offline' if cfg.get('ai_mode') == 'offline' else 'hybrid'
        self.ai_mode = desired_mode
        self.settings.setValue('ai_mode', desired_mode)
        try:
            import screen_agent
            screen_agent.set_offline_mode(desired_mode == 'offline')
        except Exception:
            pass
        if hasattr(self, 'mode_badge'):
            self.mode_badge.setText('🔒 Offline • Local' if desired_mode == 'offline' else '⚡ Hybrid • Ready')
        if self.backend_running():
            self.send_cmd(cmd='set_ai_mode', mode=desired_mode)

        api_key = str(cfg.get('api_key') or '').strip()
        need_backend_restart = False
        if desired_mode == 'hybrid' and api_key:
            ok, msg = save_gemini_api_key(api_key)
            if ok:
                env = self.process.processEnvironment()
                env.insert('GEMINI_API_KEY', api_key)
                self.process.setProcessEnvironment(env)
                need_backend_restart = True
                self.append_log('[Setup] Saved Gemini API key to %APPDATA%\\PC_Complete_Assistant\\.env.')
            else:
                self.append_log(f'[Setup] API key not saved: {msg}')
        if need_backend_restart and self.backend_running():
            self.shutdown_backend()
            QTimer.singleShot(250, self.ensure_backend)

        # 2. Interaction style (Voice + Chat vs Text-Only Mode)
        want_text_only = bool(cfg.get('text_only', False))
        self.text_mode_active = want_text_only
        self.settings.setValue('text_mode_active', 'true' if want_text_only else 'false')
        if want_text_only:
            self.voice_output = False
            self.settings.setValue('voice_output', 'false')
            if hasattr(self, 'voice_state'):
                self.voice_state.text_mode_locked = True
                self.voice_state.spoken_replies = False
                self.voice_state.mic_listening = False
            if getattr(self, 'wake_listener', None) is not None:
                try:
                    self.wake_listener.pause()
                except Exception:
                    pass
            if hasattr(self, '_update_wake_badge'):
                self._update_wake_badge(paused=True)
            if self.backend_running():
                self.send_cmd(cmd='voice_control', control='text_mode')
        else:
            self.voice_output = True
            self.settings.setValue('voice_output', 'true')
            if hasattr(self, 'voice_state'):
                self.voice_state.text_mode_locked = False
                self.voice_state.spoken_replies = True
            if self.wake_enabled and not self.mic_on and not self.mic_starting and getattr(self, 'wake_listener', None) is not None:
                try:
                    self.wake_listener.resume()
                except Exception:
                    pass
                if hasattr(self, '_update_wake_badge'):
                    self._update_wake_badge(paused=False)
            if self.backend_running():
                self.send_cmd(cmd='voice_output', on=True)
        if hasattr(self, '_voice_out_text'):
            self._voice_out_text()

        # 2b. Opt-in Auto-Start Mic on Launch
        self.auto_start_mic = bool(cfg.get('auto_start_mic', False)) and not want_text_only
        self.settings.setValue('auto_start_mic', 'true' if self.auto_start_mic else 'false')
        self._update_auto_mic_btn_text()
        if self.auto_start_mic and not self.mic_on and not self.mic_starting and os.environ.get('QT_QPA_PLATFORM', '').strip().lower() != 'offscreen':
            QTimer.singleShot(250, self._maybe_auto_start_mic)

        # 3. Companion selection & visibility
        desired_bot = str(cfg.get('bot_kind') or self.bot_kind)
        if desired_bot in BOT_NAMES and desired_bot != self.bot_kind:
            new_orb = self._make_bot(desired_bot)
            if new_orb is not None:
                try:
                    self.orb.hide()
                except Exception:
                    pass
                self.bot_kind = desired_bot
                self.orb = new_orb
                self.settings.setValue('bot_kind', self.bot_kind)
                if hasattr(self, '_bot_text'):
                    self._bot_text()

        show_comp = bool(cfg.get('show_companion', True))
        self.show_companion = show_comp
        self.settings.setValue('show_companion', 'true' if show_comp else 'false')
        if hasattr(self, 'orb') and self.orb is not None:
            if show_comp:
                if hasattr(self.orb, 'show_bot'):
                    self.orb.show_bot()
                else:
                    self.orb.show()
            else:
                self.orb.hide()
            self._sync_setting_switch('orb', self.orb.isVisible())
        self.append_log('[Setup] Onboarding preferences applied.')

    # -- builders
    def button(self, text, fn, name=None):
        b = QPushButton(text); b.clicked.connect(fn)
        if name: b.setObjectName(name)
        if name != 'ctl': b.setMinimumHeight(34)
        if name not in ('nav', 'ctl'):
            gf = HoverGlowFilter(b, getattr(self, 'theme_key', 'cyan'), primary=(name == 'primary'))
            b._glow_filter = gf
            if hasattr(self, '_hover_glows'):
                self._hover_glows.append(gf)
        return b
    def textbox(self, ph):
        t = QTextEdit(); t.setReadOnly(True); t.setPlaceholderText(ph); return t
    def panel(self, title, desc=None):
        f = QFrame(); f.setObjectName('panel'); v = QVBoxLayout(f); v.setContentsMargins(18, 16, 18, 16); v.setSpacing(8)
        h = QLabel(title); h.setStyleSheet('font-size:13pt;font-weight:650'); v.addWidget(h)
        if desc: d = QLabel(desc); d.setObjectName('muted'); d.setWordWrap(True); d.setMinimumWidth(120); v.addWidget(d)
        return f, v
    def _create_mic_sensitivity_widget(self):
        w = MicSensitivityWidget(self.mic_sensitivity, self.mic_auto_nearest, self)
        w.sensitivityChanged.connect(self._on_ui_mic_sensitivity_changed)
        self._mic_sens_widgets.append(w)
        return w

    def _on_ui_mic_sensitivity_changed(self, sensitivity: int, auto_nearest: bool, calibrate_now: bool):
        self.mic_sensitivity = max(0, min(100, int(sensitivity)))
        self.mic_auto_nearest = bool(auto_nearest)
        self.settings.setValue('mic_sensitivity', self.mic_sensitivity)
        self.settings.setValue('mic_auto_nearest', 'true' if self.mic_auto_nearest else 'false')
        for w in self._mic_sens_widgets:
            w.sync_state(self.mic_sensitivity, self.mic_auto_nearest)
        if self.backend_running():
            self.send_cmd(
                cmd='mic_sensitivity',
                sensitivity=self.mic_sensitivity,
                auto_nearest=self.mic_auto_nearest,
                calibrate_now=bool(calibrate_now),
            )

    def _overview(self):
        w = QWidget(); v = QVBoxLayout(w); v.setSpacing(14); hero, h = self.panel('Welcome back', 'A calmer, clearer home for your AI assistant.')
        self.hero_orb = OrbWidget(); self.hero_orb.setMinimumHeight(240); h.addWidget(self.hero_orb, 1)
        self.big_status = QLabel('Ready when you are'); self.big_status.setAlignment(Qt.AlignCenter); self.big_status.setStyleSheet('font-size:15pt;font-weight:600'); h.addWidget(self.big_status)
        self.overview_voice_btn = self.button('▶  Start voice assistant', self.toggle_voice, 'primary'); h.addWidget(self.overview_voice_btn)
        prod_row = QHBoxLayout(); prod_row.setSpacing(8)
        self.daily_briefing_btn = self.button('☀  Daily Briefing', self._ui_run_daily_briefing)
        self.daily_briefing_btn.setToolTip('Get today\'s date, Google Calendar events, pending tasks, and PC health in one summary')
        self.quick_gmail_btn = self.button('✉  Draft Gmail', self._ui_quick_gmail)
        self.quick_gmail_btn.setToolTip('Open Gmail compose pre-filled with a subject and message')
        self.quick_cal_btn = self.button('📅  Add Calendar Event', self._ui_quick_calendar_event)
        self.quick_cal_btn.setToolTip('Open Google Calendar pre-filled with your new event')
        prod_row.addWidget(self.daily_briefing_btn)
        prod_row.addWidget(self.quick_gmail_btn)
        prod_row.addWidget(self.quick_cal_btn)
        h.addLayout(prod_row)

        ws_row = QHBoxLayout(); ws_row.setSpacing(8)
        self.study_mode_btn = self.button('📚  Study Mode', lambda: self.activate_workspace_mode('study'))
        self.coding_mode_btn = self.button('💻  Coding Mode', lambda: self.activate_workspace_mode('coding'))
        self.chill_mode_btn = self.button('🎬  Chill Mode', lambda: self.activate_workspace_mode('chill'))
        for b in (self.study_mode_btn, self.coding_mode_btn, self.chill_mode_btn):
            b.setStyleSheet('text-align:center;padding:7px 10px;font-weight:600;')
            ws_row.addWidget(b, 1)
        h.addLayout(ws_row)

        copilot_row = QHBoxLayout(); copilot_row.setSpacing(8)
        self.error_doctor_btn = self.button('🚨  Fix Screen Error', lambda: self.run_error_doctor())
        self.snap_solve_btn = self.button('📸  Snap-to-Solve', lambda: self.start_snap_to_solve())
        self.lecture_mode_btn = self.button('🎙  Live Lecture Notes', self.toggle_lecture_copilot)
        for b in (self.error_doctor_btn, self.snap_solve_btn, self.lecture_mode_btn):
            b.setStyleSheet('text-align:center;padding:7px 10px;font-weight:600;')
            copilot_row.addWidget(b, 1)
        h.addLayout(copilot_row)

        v.addWidget(hero, 1); row = QHBoxLayout()
        self.mic_sens_overview = self._create_mic_sensitivity_widget()
        b, bv = self.panel('Activity monitor', 'Recent status messages appear here.'); self.activity = self.textbox('Assistant activity will appear here when started.'); self.activity.setMaximumHeight(115); bv.addWidget(self.activity)
        row.addWidget(self.mic_sens_overview, 1); row.addWidget(b, 1); v.addLayout(row); return w
    def _chat(self):
        w = QWidget(); v = QVBoxLayout(w); pnl, p = self.panel('Chat & Voice', 'Type a message or use the live voice assistant. Toggle microphone listening and spoken replies independently anytime.')
        # Compact live status strip clearly separating Mic Listening, Spoken Replies, Wake Word, and AI Mode
        self.chat_status_bar = QLabel('')
        self.chat_status_bar.setObjectName('muted')
        self.chat_status_bar.setStyleSheet('font-size:8.5pt;padding:4px 8px;background:rgba(15,35,58,110);border:1px solid rgba(90,190,240,80);border-radius:8px;color:#b8e6ff')
        p.addWidget(self.chat_status_bar)

        # Persistent Chat History & Search toolbar
        hbar = QHBoxLayout(); hbar.setSpacing(6)
        self.chat_history_combo = QComboBox()
        self.chat_history_combo.setMinimumWidth(190)
        self.chat_history_combo.setToolTip('Switch between saved local conversations')
        self.chat_history_combo.activated.connect(self._on_chat_history_selected)
        hbar.addWidget(self.chat_history_combo, 1)

        self.chat_search_input = QLineEdit()
        self.chat_search_input.setPlaceholderText('🔍 Search history…')
        self.chat_search_input.setMaximumWidth(200)
        self.chat_search_input.textChanged.connect(self._on_chat_search_changed)
        hbar.addWidget(self.chat_search_input)

        self.chat_new_btn = self.button('＋  New Chat', self._ui_new_chat)
        self.chat_new_btn.setToolTip('Start a fresh conversation (keeps current chat saved in History)')
        hbar.addWidget(self.chat_new_btn)

        self.chat_clear_btn = self.button('🗑  Clear', self._ui_clear_chat_history)
        self.chat_clear_btn.setToolTip('Clear current chat or all saved history')
        hbar.addWidget(self.chat_clear_btn)
        p.addLayout(hbar)

        self.chatlog = self.textbox(f'Type a message below to chat with {APP_NAME}. Voice transcriptions also appear here.')
        self.chatlog.setAcceptDrops(False)
        p.addWidget(self.chatlog, 1)

        # Quick-access independent voice & spoken-reply controls right above chat input
        qbar = QHBoxLayout(); qbar.setSpacing(8)
        self.chat_mic_btn = self.button('🎙  Mic: OFF', self.toggle_voice)
        self.chat_mic_btn.setToolTip('Toggle conversational microphone listening ON/OFF without ending chat or disconnecting Gemini Live')
        self.chat_voice_btn = self.button('🔊  Spoken Replies: ON', self.toggle_voice_output)
        self.chat_voice_btn.setToolTip('Toggle spoken replies ON/OFF independently of microphone listening (immediately stops speech when turned off)')
        self.chat_stop_speak_btn = self.button('⏹  Stop Speaking', self.stop_speaking_ui)
        self.chat_stop_speak_btn.setToolTip('Immediately stop Nova from speaking right now without disabling future spoken replies')
        self.chat_mode_btn = self.button('💬  Text Mode', self.toggle_text_voice_mode)
        self.chat_mode_btn.setToolTip('Quick shortcut to switch between Text-Only Mode (Mic OFF, Voice OFF) and Voice Mode (Mic ON, Voice ON)')
        self.chat_ultra_btn = self.button('⚡  Ultra Mode: OFF', self.toggle_skycore_ultra_mode)
        self.chat_ultra_btn.setToolTip('Switch between Basic Nova and SkyCore Ultra Mode (faster autonomous desktop mode, single-voice handoff)')
        qbar.addWidget(self.chat_mic_btn)
        qbar.addWidget(self.chat_voice_btn)
        qbar.addWidget(self.chat_stop_speak_btn)
        qbar.addWidget(self.chat_mode_btn)
        qbar.addWidget(self.chat_ultra_btn)
        qbar.addStretch(1)
        p.addLayout(qbar)

        # Staged drag-and-drop / attached file pill (hidden when empty)
        self.chat_attach_bar = QFrame()
        self.chat_attach_bar.setStyleSheet('QFrame{background:rgba(20,52,86,155);border:1px solid rgba(95,205,255,135);border-radius:10px}')
        ab_lay = QHBoxLayout(self.chat_attach_bar); ab_lay.setContentsMargins(10, 4, 8, 4); ab_lay.setSpacing(8)
        self.chat_attach_lbl = QLabel('')
        self.chat_attach_lbl.setStyleSheet('color:#d8f5ff;font-size:9pt;font-weight:600')
        ab_lay.addWidget(self.chat_attach_lbl, 1)
        self.chat_attach_clear_btn = self.button('✕', self._clear_pending_attachment)
        self.chat_attach_clear_btn.setMaximumWidth(32)
        self.chat_attach_clear_btn.setToolTip('Remove attached file')
        ab_lay.addWidget(self.chat_attach_clear_btn)
        self.chat_attach_bar.setVisible(False)
        p.addWidget(self.chat_attach_bar)

        row = QHBoxLayout()
        self.attach_button = self.button('📎', self._ui_pick_attachment)
        self.attach_button.setMaximumWidth(44)
        self.attach_button.setToolTip('Attach an image, PDF, or text/code file (or drag & drop anywhere onto Nova)')
        row.addWidget(self.attach_button)
        self.chat_input = QLineEdit(); self.chat_input.setAcceptDrops(False); self.chat_input.setPlaceholderText(f'Message {APP_NAME}… (or drop a file/image here)'); self.chat_input.returnPressed.connect(self.send_chat); row.addWidget(self.chat_input, 1)
        self.send_button = self.button('Send', self.send_chat, 'primary'); row.addWidget(self.send_button)
        p.addLayout(row); v.addWidget(pnl, 1)
        self._sync_voice_control_ui()
        self._refresh_chat_history_combo()
        self._render_chat()
        return w
    def _tasks(self):
        w = QWidget(); outer = QVBoxLayout(w); outer.setContentsMargins(0, 0, 0, 0); outer.setSpacing(0)
        scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        container = QWidget(); v = QVBoxLayout(container); v.setContentsMargins(0, 0, 6, 0); v.setSpacing(14)

        tp, tv = self.panel('Tasks & Reminders', 'Manage tracked goals, tasks, and scheduled reminders stored locally.')
        self.tasks_view = self.textbox('No tracked tasks yet. Add one below or ask Nova by voice.')
        self.tasks_view.setMinimumHeight(110)
        tv.addWidget(self.tasks_view, 1)
        t_btns = QHBoxLayout()
        t_btns.addWidget(self.button('＋  Add Task', self._ui_add_task, 'primary'))
        t_btns.addWidget(self.button('✓  Complete Task', self._ui_complete_task))
        t_btns.addWidget(self.button('🗑  Delete Task', self._ui_delete_task))
        t_btns.addWidget(self.button('↻  Refresh', self._refresh_tasks_and_memory))
        tv.addLayout(t_btns)
        v.addWidget(tp)

        # Meeting / Class Notes -> Summary, Tasks, Gmail & Google Calendar
        np, nv = self.panel(
            'Meeting & Class Notes Assistant',
            'Paste rough meeting or class notes to generate clean bullet points, save action items to Tasks, open a ready-to-send Gmail, or schedule a Google Calendar follow-up.',
        )
        self.notes_input = QTextEdit()
        self.notes_input.setPlaceholderText('Paste rough meeting or class notes here… (e.g., "Project demo Friday 3pm. TODO: send slides to team. Fix login bug.")')
        self.notes_input.setMinimumHeight(86)
        self.notes_input.setMaximumHeight(130)
        nv.addWidget(self.notes_input)
        n_btns = QHBoxLayout(); n_btns.setSpacing(8)
        self.notes_process_btn = self.button('✨  Process Notes', self._ui_process_meeting_notes, 'primary')
        self.notes_add_tasks_btn = self.button('＋  Add Actions to Tasks', self._ui_notes_add_to_tasks)
        self.notes_add_tasks_btn.setEnabled(False)
        self.notes_gmail_btn = self.button('✉  Open in Gmail', self._ui_notes_open_gmail)
        self.notes_gmail_btn.setEnabled(False)
        self.notes_cal_btn = self.button('📅  Add to Calendar', self._ui_notes_open_calendar)
        self.notes_cal_btn.setEnabled(False)
        n_btns.addWidget(self.notes_process_btn)
        n_btns.addWidget(self.notes_add_tasks_btn)
        n_btns.addWidget(self.notes_gmail_btn)
        n_btns.addWidget(self.notes_cal_btn)
        nv.addLayout(n_btns)
        self.notes_output = self.textbox('Processed summary, action items, and drafted email preview will appear here.')
        self.notes_output.setMinimumHeight(105)
        nv.addWidget(self.notes_output)
        v.addWidget(np)

        mp, mv = self.panel('Persistent Local Memory', 'Manage approved non-sensitive facts and preferences Nova remembers across sessions.')
        self.memories_view = self.textbox('No saved memories yet. Save one below or ask Nova to remember something.')
        self.memories_view.setMinimumHeight(96)
        mv.addWidget(self.memories_view, 1)
        m_btns = QHBoxLayout()
        m_btns.addWidget(self.button('＋  Save Memory', self._ui_add_memory, 'primary'))
        m_btns.addWidget(self.button('🗑  Forget Memory', self._ui_forget_memory))
        m_btns.addWidget(self.button('🧹  Clear All Memories', self._ui_clear_memories))
        mv.addLayout(m_btns)
        v.addWidget(mp)

        scroll.setWidget(container)
        outer.addWidget(scroll, 1)
        QTimer.singleShot(100, self._refresh_tasks_and_memory)
        return w

    # -- Daily Productivity Pack: Smart Daily Briefing, Meeting Notes, Gmail & Google Calendar
    def _ui_run_daily_briefing(self):
        if hasattr(self, 'daily_briefing_btn'):
            self.daily_briefing_btn.setEnabled(False)
            self.daily_briefing_btn.setText('☀  Loading Briefing…')
        self.append_log('[Briefing] Building your Smart Daily Briefing…')

        def _worker():
            try:
                tasks = []
                try:
                    import tools
                    t_res = tools.task_control(action='list')
                    if isinstance(t_res, dict) and t_res.get('ok'):
                        tasks = t_res.get('tasks', []) or []
                except Exception:
                    pass
                ics_url = load_calendar_ics_url()
                cal_events, cal_err = ([], '')
                if ics_url:
                    if str(getattr(self, 'ai_mode', 'hybrid')).strip().lower() == 'offline':
                        cal_err = 'Calendar refresh skipped in Offline Mode.'
                    else:
                        cal_events, cal_err = fetch_ics_events_today(ics_url, timeout=5.0)
                briefing = build_daily_briefing(
                    tasks=tasks,
                    calendar_events=cal_events,
                    calendar_error=cal_err,
                )
            except Exception as exc:
                briefing = f"Could not generate Daily Briefing: {exc}"
            try:
                self._daily_briefing_ready.emit(briefing)
            except RuntimeError:
                pass

        threading.Thread(target=_worker, daemon=True, name='nova-daily-briefing').start()

    def _on_daily_briefing_ready(self, briefing: str):
        if hasattr(self, 'daily_briefing_btn'):
            self.daily_briefing_btn.setEnabled(True)
            self.daily_briefing_btn.setText('☀  Daily Briefing')
        self._chat_close('voice'); self._chat_close('model')
        self.chat_entries.append({'role': 'model', 'text': f'☀ Daily Briefing\n{briefing}', 'open': False})
        del self.chat_entries[:-300]
        self._chat_dirty()
        self._save_chat_history()
        self.change_page(1)

    def _ui_quick_gmail(self):
        subj, ok = QInputDialog.getText(self, 'Draft Gmail', 'Email subject (optional — leave blank for empty draft):')
        if not ok:
            return
        body, ok2 = QInputDialog.getMultiLineText(self, 'Draft Gmail', 'Email message (optional):', '')
        if not ok2:
            return
        ok_open, msg = open_gmail_compose(subject=subj.strip(), body=body.strip())
        self.append_log(f'[Gmail] {msg}')
        if not ok_open:
            QMessageBox.warning(self, 'Gmail Compose', msg)

    def _ui_quick_calendar_event(self):
        title, ok = QInputDialog.getText(self, 'Add Google Calendar Event', 'Event title (e.g., "Project Demo" or "Math Study"):')
        if not ok or not title.strip():
            return
        details, ok2 = QInputDialog.getText(self, 'Add Google Calendar Event', 'Optional notes / link:')
        if not ok2:
            details = ''
        ok_open, msg = open_google_calendar_event(title=title.strip(), details=details.strip())
        self.append_log(f'[Calendar] {msg}')
        if not ok_open:
            QMessageBox.warning(self, 'Google Calendar', msg)

    def _ui_process_meeting_notes(self):
        raw = self.notes_input.toPlainText().strip() if hasattr(self, 'notes_input') else ''
        res = process_meeting_notes(raw)
        if not res.ok:
            self._last_notes_result = None
            self.notes_add_tasks_btn.setEnabled(False)
            self.notes_gmail_btn.setEnabled(False)
            self.notes_cal_btn.setEnabled(False)
            self.notes_output.setHtml(f'<span style="color:#ff9aa8">{html.escape(res.error)}</span>')
            return
        self._last_notes_result = res
        self.notes_add_tasks_btn.setEnabled(bool(res.action_items))
        self.notes_gmail_btn.setEnabled(True)
        self.notes_cal_btn.setEnabled(True)
        sum_html = ''.join(f'<li>{html.escape(b)}</li>' for b in res.summary_bullets)
        act_html = ''.join(f'<li>{html.escape(a)}</li>' for a in res.action_items)
        mail_html = html.escape(res.email_body).replace('\n', '<br>')
        self.notes_output.setHtml(
            f'<p style="margin:0 0 4px 0"><b>📌 Summary ({html.escape(res.title)}):</b></p>'
            f'<ul style="margin:0 0 8px 18px">{sum_html}</ul>'
            f'<p style="margin:0 0 4px 0"><b>✅ Action Items ({len(res.action_items)}):</b></p>'
            f'<ul style="margin:0 0 8px 18px">{act_html}</ul>'
            f'<p style="margin:0 0 4px 0"><b>✉ Drafted Follow-Up Email:</b> {html.escape(res.email_subject)}</p>'
            f'<p style="margin:0;color:#b8e2f8;font-size:9pt">{mail_html}</p>'
        )

    def _ui_notes_add_to_tasks(self):
        res = getattr(self, '_last_notes_result', None)
        if not res or not res.ok or not res.action_items:
            return
        added = 0
        try:
            import tools
            for item in res.action_items:
                out = tools.task_control(action='add', title=item, details=f'From notes: {res.title}')
                if isinstance(out, dict) and out.get('ok'):
                    added += 1
        except Exception as exc:
            self.append_log(f'[Notes->Tasks] Error: {exc}')
        self._refresh_tasks_and_memory()
        self.append_log(f'[Notes] Added {added} action item(s) to Tasks.')
        self.notes_add_tasks_btn.setEnabled(False)

    def _ui_notes_open_gmail(self):
        res = getattr(self, '_last_notes_result', None)
        if not res or not res.ok:
            return
        ok_open, msg = open_gmail_compose(subject=res.email_subject, body=res.email_body)
        self.append_log(f'[Notes->Gmail] {msg}')
        if not ok_open:
            QMessageBox.warning(self, 'Gmail Compose', msg)

    def _ui_notes_open_calendar(self):
        res = getattr(self, '_last_notes_result', None)
        if not res or not res.ok:
            return
        details = 'Action Items:\n' + '\n'.join(f'- {a}' for a in res.action_items)
        ok_open, msg = open_google_calendar_event(title=res.calendar_title, details=details)
        self.append_log(f'[Notes->Calendar] {msg}')
        if not ok_open:
            QMessageBox.warning(self, 'Google Calendar', msg)

    def _ui_save_calendar_ics(self):
        url = self.cal_ics_input.text().strip() if hasattr(self, 'cal_ics_input') else ''
        ok, msg = save_calendar_ics_url(url)
        if hasattr(self, 'cal_ics_status_lbl'):
            self.cal_ics_status_lbl.setStyleSheet('color:#6ee7b7;' if ok else 'color:#fda4af;')
            self.cal_ics_status_lbl.setText(msg)
        self.append_log(f'[Calendar] {msg}')

    def _refresh_tasks_and_memory(self):
        try:
            import tools
            t_res = tools.task_control(action='list')
            tasks = t_res.get('tasks', []) if t_res.get('ok') else []
            if not tasks:
                self.tasks_view.setHtml('<i style="color:#9cb5c6">No tracked tasks yet.</i>')
            else:
                lines = []
                for t in tasks:
                    tid = html.escape(str(t.get('id', '')))
                    title = html.escape(str(t.get('title', '')))
                    status = str(t.get('status', 'active'))
                    due = html.escape(str(t.get('due_at') or ''))
                    details = html.escape(str(t.get('details') or ''))
                    badge = '✅ Completed' if status == 'completed' else '⏳ Active'
                    due_str = f' &nbsp;<span style="color:#7dc4ea">(Due: {due})</span>' if due else ''
                    det_str = f'<br><span style="color:#b8e2f8;font-size:9pt">{details}</span>' if details else ''
                    lines.append(f'<p style="margin:0 0 8px 0"><b>[{tid}]</b> {badge} — <b>{title}</b>{due_str}{det_str}</p>')
                self.tasks_view.setHtml(''.join(lines))

            m_res = tools.memory_control(action='list')
            mems = m_res.get('memories', []) if m_res.get('ok') else []
            if not mems:
                self.memories_view.setHtml('<i style="color:#9cb5c6">No saved memories yet.</i>')
            else:
                mlines = []
                for m in mems:
                    k = html.escape(str(m.get('key', '')))
                    val = html.escape(str(m.get('value', '')))
                    mlines.append(f'<p style="margin:0 0 6px 0"><b>• {k}:</b> {val}</p>')
                self.memories_view.setHtml(''.join(mlines))
        except Exception as e:
            self.append_log(f'[Tasks/Memory UI] Refresh error: {e}')

    def _ui_add_task(self):
        import tools
        title, ok = QInputDialog.getText(self, 'Add Task', 'Task title:')
        if not ok or not title.strip():
            return
        details, _ = QInputDialog.getText(self, 'Task Details', 'Optional details (or leave blank):')
        due, _ = QInputDialog.getText(self, 'Due Time (Optional)', 'Optional ISO 8601 due time (e.g. 2026-11-15T18:00:00) or leave blank:')
        res = tools.task_control(action='create', title=title.strip(), details=details.strip(), due_at=due.strip())
        if not res.get('ok'):
            QMessageBox.warning(self, 'Could not add task', str(res.get('message', 'Error')))
        self._refresh_tasks_and_memory()

    def _ui_complete_task(self):
        import tools
        tid, ok = QInputDialog.getText(self, 'Complete Task', 'Enter Task ID (shown in [brackets]):')
        if not ok or not tid.strip():
            return
        res = tools.task_control(action='complete', task_id=tid.strip().strip('[]'))
        if not res.get('ok'):
            QMessageBox.warning(self, 'Could not complete task', str(res.get('message', 'Error')))
        self._refresh_tasks_and_memory()

    def _ui_delete_task(self):
        import tools
        tid, ok = QInputDialog.getText(self, 'Delete Task', 'Enter Task ID to delete (shown in [brackets]):')
        if not ok or not tid.strip():
            return
        res = tools.task_control(action='delete', task_id=tid.strip().strip('[]'), confirm=True)
        if not res.get('ok'):
            QMessageBox.warning(self, 'Could not delete task', str(res.get('message', 'Error')))
        self._refresh_tasks_and_memory()

    def _ui_add_memory(self):
        import tools
        key, ok = QInputDialog.getText(self, 'Save Memory', 'Memory key / topic (e.g. Favorite IDE):')
        if not ok or not key.strip():
            return
        val, ok2 = QInputDialog.getText(self, 'Save Memory', f'Value to remember for "{key.strip()}":')
        if not ok2 or not val.strip():
            return
        res = tools.memory_control(action='remember', key=key.strip(), value=val.strip())
        if not res.get('ok'):
            QMessageBox.warning(self, 'Could not save memory', str(res.get('message', 'Error')))
        self._refresh_tasks_and_memory()

    def _ui_forget_memory(self):
        import tools
        key, ok = QInputDialog.getText(self, 'Forget Memory', 'Enter memory key to remove:')
        if not ok or not key.strip():
            return
        res = tools.memory_control(action='forget', key=key.strip())
        if not res.get('ok'):
            QMessageBox.warning(self, 'Could not forget memory', str(res.get('message', 'Error')))
        self._refresh_tasks_and_memory()

    def _ui_clear_memories(self):
        import tools
        ans = QMessageBox.question(self, 'Clear All Memories', 'Are you sure you want to delete all saved memories?', QMessageBox.Yes | QMessageBox.No)
        if ans == QMessageBox.Yes:
            tools.memory_control(action='clear', confirm=True)
            self._refresh_tasks_and_memory()
    def _tools(self):
        w = QWidget(); v = QVBoxLayout(w); v.setContentsMargins(0, 0, 0, 0); v.setSpacing(10)
        grid = QGridLayout(); grid.setHorizontalSpacing(8); grid.setVerticalSpacing(8)
        quick_items = (
            ('🎯  Point at Screen', 'point_screen'),
            ('🖐  Hand Gesture', 'gesture'),
            ('🧮  Calculator', 'calc'),
            ('📝  Notepad', 'notepad'),
            ('📁  File Explorer', 'explorer'),
            ('⬇  Downloads', 'downloads'),
            ('🌐  Search Web', 'web'),
            ('📊  System Status', 'status'),
        )
        for i, (label, kind) in enumerate(quick_items):
            b = self.button(label, lambda _=False, k=kind: self.quick_action(k))
            b.setStyleSheet('text-align:center;padding:8px 10px;font-weight:600;')
            grid.addWidget(b, i // 4, i % 4)
        p, pv = self.panel('Computer Tools & Point at Screen')
        pv.addLayout(grid)
        pt_row = QHBoxLayout(); pt_row.setSpacing(8)
        self.point_question_input = QLineEdit()
        self.point_question_input.setPlaceholderText('Question for Point at Screen (e.g., "What does this error mean?")...')
        self.point_question_input.returnPressed.connect(self.start_screen_pointing_ui)
        pt_row.addWidget(self.point_question_input, 1)
        pt_btn = self.button('🎯  Select Region & Explain', self.start_screen_pointing_ui, 'primary')
        pt_btn.setStyleSheet('text-align:center;padding:8px 14px;')
        pt_row.addWidget(pt_btn)
        pv.addLayout(pt_row)
        self.point_result_view = self.textbox('Point at Screen explanation will appear here. Guidance only — Nova never clicks or types during screen pointing.')
        self.point_result_view.setMinimumHeight(44)
        self.point_result_view.setMaximumHeight(64)
        pv.addWidget(self.point_result_view)
        v.addWidget(p)

        bottom_row = QHBoxLayout(); bottom_row.setSpacing(10)

        # Guided Walkthroughs compact panel
        wt_p, wt_v = self.panel('🧭  Guided Walkthroughs', 'Step-by-step on-screen visual highlights.')
        wt_top = QHBoxLayout(); wt_top.setSpacing(8)
        self.walkthrough_goal_input = QLineEdit()
        self.walkthrough_goal_input.setPlaceholderText('Ask "Show me how to..."')
        self.walkthrough_goal_input.returnPressed.connect(self._ui_start_walkthrough)
        wt_top.addWidget(self.walkthrough_goal_input, 1)
        gm_btn = self.button('▶  Guide Me', self._ui_start_walkthrough, 'primary')
        gm_btn.setStyleSheet('text-align:center;padding:8px 14px;')
        wt_top.addWidget(gm_btn)
        wt_v.addLayout(wt_top)
        self.walkthrough_view = self.textbox('No active walkthrough. Enter a topic above or ask Nova "show me how to do this".')
        self.walkthrough_view.setMinimumHeight(60)
        wt_v.addWidget(self.walkthrough_view, 1)
        wt_btns = QHBoxLayout(); wt_btns.setSpacing(6)
        for lbl, fn, nm in (
            ('◀  Back', lambda: self._ui_walkthrough_nav('back'), None),
            ('⏸  Pause', self._ui_walkthrough_toggle_pause, None),
            ('▶  Next', lambda: self._ui_walkthrough_nav('next'), 'primary'),
            ('■  Stop', lambda: self._ui_walkthrough_nav('stop'), None),
        ):
            b = self.button(lbl, fn, nm)
            b.setStyleSheet('text-align:center;padding:7px 10px;')
            wt_btns.addWidget(b, 1)
        wt_v.addLayout(wt_btns)
        bottom_row.addWidget(wt_p, 1)

        # Reusable Semantic Workflows compact panel
        wf_p, wf_v = self.panel('⚙  Reusable Workflows', 'Record & replay routines with per-step approval.')
        self.workflow_view = self.textbox('No saved workflows yet. Start recording or refresh.')
        self.workflow_view.setMinimumHeight(60)
        wf_v.addWidget(self.workflow_view, 1)
        wf_btns1 = QHBoxLayout(); wf_btns1.setSpacing(6)
        self.wf_rec_btn = self.button('●  Record', self._ui_toggle_workflow_recording, 'primary')
        self.wf_rec_btn.setStyleSheet('text-align:center;padding:7px 10px;')
        wf_btns1.addWidget(self.wf_rec_btn, 1)
        for lbl, fn in (('▶  Replay', self._ui_replay_workflow), ('■  Cancel', self._ui_cancel_workflow_replay)):
            b = self.button(lbl, fn)
            b.setStyleSheet('text-align:center;padding:7px 10px;')
            wf_btns1.addWidget(b, 1)
        wf_v.addLayout(wf_btns1)
        wf_btns2 = QHBoxLayout(); wf_btns2.setSpacing(6)
        for lbl, fn in (
            ('✏  Edit', self._ui_edit_workflow),
            ('📦  Templates', self._ui_open_workflow_templates),
            ('🪲  Dry-Run', self._ui_debug_workflow),
        ):
            b = self.button(lbl, fn)
            b.setStyleSheet('text-align:center;padding:7px 10px;')
            wf_btns2.addWidget(b, 1)
        for tip, lbl, fn in (('Delete selected workflow', '🗑', self._ui_delete_workflow), ('Refresh workflows', '↻', self._ui_refresh_workflows)):
            b = self.button(lbl, fn)
            b.setToolTip(tip)
            b.setFixedWidth(36)
            b.setStyleSheet('text-align:center;padding:7px 0;')
            wf_btns2.addWidget(b)
        wf_v.addLayout(wf_btns2)
        bottom_row.addWidget(wf_p, 1)

        v.addLayout(bottom_row, 1)
        QTimer.singleShot(250, self._ui_refresh_workflows)
        return w

    def _settings(self):
        w = QWidget(); outer = QVBoxLayout(w); outer.setContentsMargins(0, 0, 0, 0); outer.setSpacing(0)
        scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        container = QWidget(); v = QVBoxLayout(container); v.setContentsMargins(0, 0, 6, 0); v.setSpacing(10)
        p, pv = self.panel('Settings', 'Configure your Gemini API key via the Setup Wizard or local .env file; never paste it into chat.')
        self.onboarding_btn = self.button('✨  Run Quick Setup Wizard', self.open_onboarding_wizard, 'primary')
        pv.addWidget(self.onboarding_btn)

        # 6 Curated Live Glass Themes (Cyan, Violet, Rose, Amber, White, Black)
        theme_box, theme_v = self.panel('Glass Nova Theme', 'Switch accent & light/dark glass style instantly.')
        theme_row = QHBoxLayout(); theme_row.setSpacing(6)
        self._theme_buttons = {}
        for tkey in THEME_ORDER:
            lbl = THEMES[tkey]['label']
            tb = self.button(lbl, lambda _=False, k=tkey: self.apply_ui_theme(k, persist=True))
            tb.setStyleSheet('text-align:center;padding:6px 8px;')
            theme_row.addWidget(tb)
            self._theme_buttons[tkey] = tb
        theme_v.addLayout(theme_row)
        pv.addWidget(theme_box)

        quick_row = QHBoxLayout(); quick_row.setSpacing(8)
        self.spotlight_btn = self.button('⚡  Quick-Ask Spotlight (Alt + Space)', self.toggle_spotlight)
        self.clipboard_ai_btn = self.button('📋  Smart Clipboard AI (Alt + Shift + C)', self.open_smart_clipboard_ai)
        quick_row.addWidget(self.spotlight_btn, 1)
        quick_row.addWidget(self.clipboard_ai_btn, 1)
        pv.addLayout(quick_row)

        def _card_toggle_row(parent_layout, label_text, key, checked, on_toggle):
            row = QHBoxLayout(); row.setContentsMargins(0, 4, 0, 4); row.setSpacing(10)
            lbl = QLabel(label_text)
            lbl.setStyleSheet('font-size:10.5pt;font-weight:500;')
            sw = ToggleSwitch(checked=checked, theme_key=self.theme_key)
            sw.toggled.connect(lambda _v: on_toggle())
            self._theme_toggles.append(sw)
            self._setting_switches[key] = sw
            row.addWidget(lbl, 1)
            row.addWidget(sw)
            parent_layout.addLayout(row)

        cards_row = QHBoxLayout(); cards_row.setSpacing(12)

        vc_card, vc_v = self.panel('🎙  Voice & Companion')
        vc_v.setSpacing(8)
        _card_toggle_row(vc_v, 'Auto-Start Mic on Launch', 'auto_mic', self.auto_start_mic, self.toggle_auto_start_mic)
        _card_toggle_row(vc_v, 'Wake Word ("Hey Nova")', 'wake', self.wake_enabled, self.toggle_wake_word)
        _card_toggle_row(vc_v, 'Spoken Replies', 'voice_out', self.voice_output, self.toggle_voice_output)
        _card_toggle_row(vc_v, 'Floating Companion Bot', 'orb', self.orb.isVisible(), self.toggle_orb)
        vc_v.addStretch(1)
        cards_row.addWidget(vc_card, 1)

        sys_card, sys_v = self.panel('💻  System & Shortcuts')
        sys_v.setSpacing(8)
        _card_toggle_row(sys_v, 'Start with Windows', 'startup', is_run_at_startup(), self.toggle_startup)
        _card_toggle_row(sys_v, 'Minimize to Tray on ×', 'tray', self.minimize_to_tray, self.toggle_minimize_to_tray)
        _card_toggle_row(sys_v, 'Hand Gesture Mouse', 'gesture', self.gesture_active, self.toggle_hand_gesture)
        bot_row = QHBoxLayout(); bot_row.setContentsMargins(0, 4, 0, 4); bot_row.setSpacing(10)
        bot_lbl = QLabel('Companion Style'); bot_lbl.setStyleSheet('font-size:10.5pt;font-weight:500;')
        self.bot_btn = self.button('', self.choose_bot)
        self.bot_btn.setMinimumHeight(30)
        self.bot_btn.setStyleSheet('padding:5px 12px;text-align:center;border-radius:10px;')
        self._bot_text()
        bot_row.addWidget(bot_lbl, 1)
        bot_row.addWidget(self.bot_btn)
        sys_v.addLayout(bot_row)
        sys_v.addStretch(1)
        cards_row.addWidget(sys_card, 1)

        pv.addLayout(cards_row)
        self._update_gesture_ui()
        self._voice_out_text()
        self._update_wake_btn_text()
        self._update_auto_mic_btn_text()
        self._update_startup_btn_text()
        self._update_tray_btn_text()

        self.glass_btn = self.button('', self.cycle_glass); pv.addWidget(self.glass_btn)
        tl = QLabel('Glass tint — left is clearest, right is easier to read'); tl.setObjectName('muted'); pv.addWidget(tl)
        self.tint_slider = QSlider(Qt.Horizontal); self.tint_slider.setRange(145, 252); self.tint_slider.setValue(cl(self.tint, 145, 252)); self.tint_slider.valueChanged.connect(self.set_tint); pv.addWidget(self.tint_slider)

        # Microphone Sensitivity & AUTO NEAREST HUD section
        self.mic_sens_settings = self._create_mic_sensitivity_widget()
        pv.addWidget(self.mic_sens_settings)

        # Settings -> Voice -> Owner Voice Lock section (local neural ECAPA-TDNN ONNX speaker verification)
        ovl_box, ovl_v = self.panel(
            '🔒  Owner Voice Lock',
            'Respond only to your enrolled voice in crowded places. Runs 100% locally on CPU (never uploads voiceprints).',
        )
        ovl_top = QHBoxLayout(); ovl_top.setSpacing(10)
        self.ovl_toggle = QCheckBox('Enable Owner Voice Lock')
        self.ovl_toggle.toggled.connect(self._on_owner_voice_lock_toggled)
        self.ovl_status_lbl = QLabel('Status: Not Enrolled')
        self.ovl_status_lbl.setObjectName('muted')
        ovl_top.addWidget(self.ovl_toggle)
        ovl_top.addStretch(1)
        ovl_top.addWidget(self.ovl_status_lbl)
        ovl_v.addLayout(ovl_top)

        ovl_thr_row = QHBoxLayout(); ovl_thr_row.setSpacing(10)
        ovl_thr_lbl = QLabel('Recognition Threshold:'); ovl_thr_lbl.setObjectName('muted')
        self.ovl_threshold_combo = QComboBox()
        self.ovl_threshold_combo.addItem('Strict (crowded / highest security)', 'strict')
        self.ovl_threshold_combo.addItem('Balanced (Recommended)', 'balanced')
        self.ovl_threshold_combo.addItem('Relaxed (forgiving)', 'relaxed')
        self.ovl_threshold_combo.currentIndexChanged.connect(self._on_owner_voice_threshold_changed)
        ovl_thr_row.addWidget(ovl_thr_lbl)
        ovl_thr_row.addWidget(self.ovl_threshold_combo, 1)
        ovl_v.addLayout(ovl_thr_row)

        ovl_btn_row = QHBoxLayout(); ovl_btn_row.setSpacing(8)
        self.ovl_enroll_btn = self.button('🎙  Enroll My Voice', lambda: self._open_owner_voice_enrollment(reenroll=False), name='primary')
        self.ovl_reenroll_btn = self.button('🔄  Re-enroll My Voice', lambda: self._open_owner_voice_enrollment(reenroll=True))
        self.ovl_delete_btn = self.button('🗑  Delete Voice Profile', self._delete_owner_voice_profile)
        ovl_btn_row.addWidget(self.ovl_enroll_btn)
        ovl_btn_row.addWidget(self.ovl_reenroll_btn)
        ovl_btn_row.addWidget(self.ovl_delete_btn)
        ovl_v.addLayout(ovl_btn_row)
        pv.addWidget(ovl_box)
        self._sync_owner_voice_lock_ui()

        # Offline AI (Ollama) & Local Knowledge section
        off_box, off_v = self.panel(
            'Offline AI & Local Knowledge',
            'Choose local Ollama models, GPU/CPU mode, and opt-in folders for offline semantic search.',
        )
        chat_row = QHBoxLayout()
        chat_lbl = QLabel('Ollama Chat Model:'); chat_lbl.setObjectName('muted')
        self.ollama_chat_combo = QComboBox(); self.ollama_chat_combo.setEditable(True)
        chat_row.addWidget(chat_lbl); chat_row.addWidget(self.ollama_chat_combo, 1)
        off_v.addLayout(chat_row)

        vis_row = QHBoxLayout()
        vis_lbl = QLabel('Ollama Vision Model:'); vis_lbl.setObjectName('muted')
        self.ollama_vision_combo = QComboBox(); self.ollama_vision_combo.setEditable(True)
        vis_row.addWidget(vis_lbl); vis_row.addWidget(self.ollama_vision_combo, 1)
        off_v.addLayout(vis_row)

        model_btns = QHBoxLayout()
        self.ollama_apply_btn = self.button('Apply Models', self._apply_offline_models)
        self.ollama_refresh_btn = self.button('Refresh Installed', self._refresh_offline_settings)
        self.ollama_gpu_btn = self.button('', self._toggle_ollama_cpu_only)
        model_btns.addWidget(self.ollama_apply_btn); model_btns.addWidget(self.ollama_refresh_btn); model_btns.addWidget(self.ollama_gpu_btn)
        off_v.addLayout(model_btns)

        kb_lbl = QLabel('Opt-In Local Knowledge Folders:'); kb_lbl.setObjectName('muted')
        off_v.addWidget(kb_lbl)
        self.kb_folders_list = QListWidget(); self.kb_folders_list.setMaximumHeight(96)
        off_v.addWidget(self.kb_folders_list)

        kb_btns = QHBoxLayout()
        self.kb_add_btn = self.button('+ Add Folder…', self._kb_add_folder)
        self.kb_remove_btn = self.button('Remove Selected', self._kb_remove_folder)
        self.kb_reindex_btn = self.button('Re-index All', self._kb_reindex_all)
        kb_btns.addWidget(self.kb_add_btn); kb_btns.addWidget(self.kb_remove_btn); kb_btns.addWidget(self.kb_reindex_btn)
        off_v.addLayout(kb_btns)

        self.offline_settings_lbl = QLabel(''); self.offline_settings_lbl.setObjectName('muted'); self.offline_settings_lbl.setWordWrap(True)
        off_v.addWidget(self.offline_settings_lbl)
        pv.addWidget(off_box)
        self._refresh_offline_settings(probe_ollama=False)

        # Google Calendar Read-Only Feed (.ics) for Smart Daily Briefing
        cal_box, cal_v = self.panel(
            'Google Calendar & Mail Integration',
            'Optional: paste your read-only Google Calendar secret .ics link so Daily Briefing shows today\'s real classes & meetings (zero OAuth needed).',
        )
        cal_row = QHBoxLayout(); cal_row.setSpacing(8)
        self.cal_ics_input = QLineEdit()
        self.cal_ics_input.setEchoMode(QLineEdit.Password)
        self.cal_ics_input.setPlaceholderText('https://calendar.google.com/calendar/ical/.../basic.ics')
        self.cal_ics_input.setText(load_calendar_ics_url())
        self.cal_ics_save_btn = self.button('Save Calendar Link', self._ui_save_calendar_ics)
        cal_row.addWidget(self.cal_ics_input, 1)
        cal_row.addWidget(self.cal_ics_save_btn)
        cal_v.addLayout(cal_row)
        self.cal_ics_status_lbl = QLabel('No calendar link set yet (Daily Briefing still works with your Tasks & PC Health).' if not self.cal_ics_input.text().strip() else 'Google Calendar .ics link saved.')
        self.cal_ics_status_lbl.setObjectName('muted')
        self.cal_ics_status_lbl.setWordWrap(True)
        cal_v.addWidget(self.cal_ics_status_lbl)
        pv.addWidget(cal_box)

        # Security & Permissions section
        sec_box, sec_v = self.panel('Security & Permissions', 'Manage active session permissions for visual screen and desktop controls.')
        self.perm_status_lbl = QLabel(self._get_permissions_summary()); self.perm_status_lbl.setObjectName('muted'); self.perm_status_lbl.setWordWrap(True)
        sec_v.addWidget(self.perm_status_lbl)
        perm_btn_row = QHBoxLayout(); perm_btn_row.setSpacing(8)
        self.grant_all_btn = self.button('🔓  Grant All Session Permissions', self.grant_all_permissions)
        self.revoke_btn = self.button('🔒  Revoke All Active Permissions', self.revoke_all_permissions)
        perm_btn_row.addWidget(self.grant_all_btn, 1)
        perm_btn_row.addWidget(self.revoke_btn, 1)
        sec_v.addLayout(perm_btn_row)
        pv.addWidget(sec_box)

        # SkyCore Ultra Mode & Local MCP Settings section
        sc_box, sc_v = self.panel(
            'SkyCore Ultra Mode & MCP',
            'Configure autonomous Ultra Mode AI provider, global shortcut (Ctrl + Shift + U), and optional local MCP server (disabled by default).',
        )
        self.skycore_settings_status_lbl = QLabel('Shortcut: Ctrl + Shift + U (Toggle Ultra Mode) • Double-Esc (Emergency Stop)')
        self.skycore_settings_status_lbl.setObjectName('muted')
        self.skycore_settings_status_lbl.setWordWrap(True)
        sc_v.addWidget(self.skycore_settings_status_lbl)

        sc_prov_row = QHBoxLayout(); sc_prov_row.setSpacing(8)
        sc_prov_lbl = QLabel('Default AI Provider:'); sc_prov_lbl.setObjectName('muted')
        self.skycore_provider_combo = QComboBox()
        self.skycore_provider_combo.addItem('Google Gemini (gemini)', 'gemini')
        self.skycore_provider_combo.addItem('Local Ollama (ollama)', 'ollama')
        self.skycore_provider_combo.addItem('OpenAI-Compatible (openai_compat)', 'openai_compat')
        self.skycore_provider_combo.addItem('Anthropic Claude (anthropic)', 'anthropic')
        self.skycore_provider_save_btn = self.button('Save Provider', self._save_skycore_provider_setting)
        self.skycore_refresh_btn = self.button('Refresh', self._refresh_skycore_settings)
        sc_prov_row.addWidget(sc_prov_lbl)
        sc_prov_row.addWidget(self.skycore_provider_combo, 1)
        sc_prov_row.addWidget(self.skycore_provider_save_btn)
        sc_prov_row.addWidget(self.skycore_refresh_btn)
        sc_v.addLayout(sc_prov_row)

        self.skycore_mcp_toggle = QCheckBox('Enable Optional Local MCP Server (stdio, disabled by default)')
        self.skycore_mcp_toggle.setChecked(False)
        self.skycore_mcp_toggle.toggled.connect(self._on_skycore_mcp_toggled)
        sc_v.addWidget(self.skycore_mcp_toggle)

        self.skycore_mcp_tools_lbl = QLabel('MCP Status: Disabled • Exposed tools load on Refresh.')
        self.skycore_mcp_tools_lbl.setObjectName('muted')
        self.skycore_mcp_tools_lbl.setWordWrap(True)
        sc_v.addWidget(self.skycore_mcp_tools_lbl)
        pv.addWidget(sc_box)

        # Software Updates section (verified one-click GitHub Releases updater)
        upd_box, upd_v = self.panel(
            'Software Updates',
            'Checks official Glass-Nova GitHub Releases, verifies SHA-256 integrity, and installs only with your approval.',
        )
        self._latest_update_url = RELEASES_PAGE_URL
        self._latest_update_result = None
        self._verified_download = None
        self._download_worker = None
        self._download_cancel_evt = None
        self._active_download_resp = None
        self._active_download_resp_lock = threading.Lock()
        self._retired_workers = []

        self.update_version_lbl = QLabel(f'Installed Version: v{APP_VERSION.lstrip("vV")}')
        self.update_version_lbl.setStyleSheet('font-weight: 600; color: #a5f1ff;')
        upd_v.addWidget(self.update_version_lbl)

        self.update_status_lbl = QLabel('Click "Check for Updates" to check GitHub Releases.')
        self.update_status_lbl.setObjectName('muted')
        self.update_status_lbl.setWordWrap(True)
        upd_v.addWidget(self.update_status_lbl)

        self.update_progress_bar = QProgressBar()
        self.update_progress_bar.setRange(0, 100)
        self.update_progress_bar.setValue(0)
        self.update_progress_bar.setTextVisible(True)
        self.update_progress_bar.setStyleSheet(
            'QProgressBar{background:rgba(4,18,34,210);border:1px solid rgba(81,190,238,145);border-radius:8px;height:18px;text-align:center;color:#eaf8ff;font-size:8.5pt}'
            'QProgressBar::chunk{background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #38e8ff,stop:1 #7c6bff);border-radius:7px}'
        )
        self.update_progress_bar.setVisible(False)
        upd_v.addWidget(self.update_progress_bar)

        upd_btns1 = QHBoxLayout(); upd_btns1.setSpacing(8)
        self.update_check_btn = self.button('↻  Check for Updates', self._ui_check_for_updates)
        self.update_download_btn = self.button('⬇  Download Update', self._ui_download_update)
        self.update_download_btn.setEnabled(False)
        self.update_cancel_btn = self.button('✕  Cancel', self._ui_cancel_download)
        self.update_cancel_btn.setVisible(False)
        upd_btns1.addWidget(self.update_check_btn)
        upd_btns1.addWidget(self.update_download_btn)
        upd_btns1.addWidget(self.update_cancel_btn)
        upd_v.addLayout(upd_btns1)

        upd_btns2 = QHBoxLayout(); upd_btns2.setSpacing(8)
        self.update_install_btn = self.button('⚡  Install Update', self._ui_install_downloaded_update, 'primary')
        self.update_install_btn.setEnabled(False)
        self.update_open_btn = self.button('↗  Open Releases Page', self._ui_open_release_page)
        upd_btns2.addWidget(self.update_install_btn)
        upd_btns2.addWidget(self.update_open_btn)
        upd_v.addLayout(upd_btns2)

        self.update_notes_box = self.textbox('Release notes will appear here after checking for updates.')
        self.update_notes_box.setMinimumHeight(76)
        self.update_notes_box.setMaximumHeight(130)
        upd_v.addWidget(self.update_notes_box)
        pv.addWidget(upd_box)

        info = QLabel(f'Version: v{APP_VERSION.lstrip("vV")}\nAPI key: %APPDATA%\\PC_Complete_Assistant\\.env or local .env\nVoice engine: Gemini Live & Offline Local Mode'); info.setObjectName('muted'); pv.addWidget(info)
        self.log = self.textbox('Backend logs…')
        self.log.setMinimumHeight(110)
        pv.addWidget(self.log, 1)
        v.addWidget(p, 1)
        scroll.setWidget(container)
        outer.addWidget(scroll, 1)
        return w
    def change_page(self, i):
        self.stack.setCurrentIndex(i)
        for j, b in enumerate(self.nav_buttons): b.setChecked(i == j)
        if i == 2 and hasattr(self, 'tasks_view'):
            self._refresh_tasks_and_memory()
        self._move_pill(True)
    def _move_pill(self, animate=True):
        if not hasattr(self, 'pill_anim'): return
        r = self.nav_buttons[self.stack.currentIndex()].geometry(); a = self.pill_anim
        if r.width() <= 100: return                                                          # layout not ready yet
        if not animate:
            if a.state() != QAbstractAnimation.Running: self.pill.setGeometry(r); self.pill.show()
        elif self.pill.isVisible():
            a.stop(); a.setStartValue(self.pill.geometry()); a.setEndValue(r); a.start(); self.boost_anim.stop(); self.boost_anim.start()
        else: self.pill.setGeometry(r); self.pill.show()
    def showEvent(self, e):
        super().showEvent(e)
        for ms in (0, 150): QTimer.singleShot(ms, lambda: self._move_pill(False))
    def _place_grip(self): self.grip.move(self.width() - 22 - self.root.inset, self.height() - 22 - self.root.inset); self.grip.raise_()
    def _layout_mode(self):                      # frosted/maximized: glass fills the whole window, so the blur has no stray frame around it
        m = self.isMaximized(); flat = m or self.glass_mode == 'frost'; self.root.set_flat(flat, 0 if m else 10)
        self.lay.setContentsMargins(*((18, 12, 18, 18) if flat else (32, 26, 32, 32))); self.grip.setVisible(not m); self._place_grip()

    # -- window behaviour
    def _toggle_max(self): self.showNormal() if self.isMaximized() else self.showMaximized()
    def _in_titlebar(self, e): return e.position().y() <= self.root.inset + 46
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self._in_titlebar(e) and not self.isMaximized() and self.windowHandle() and self.windowHandle().startSystemMove(): return e.accept()
        super().mousePressEvent(e)
    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.LeftButton and self._in_titlebar(e): return self._toggle_max()
        super().mouseDoubleClickEvent(e)
    def resizeEvent(self, e):
        super().resizeEvent(e)
        if hasattr(self, 'grip'): self._place_grip()
        if self.glass_mode == 'frost' and self.isVisible(): apply_backdrop(self, True)           # keep blur region matched
    def changeEvent(self, e):
        if e.type() == QEvent.WindowStateChange and hasattr(self, 'grip'):
            self._layout_mode()
            if self.glass_mode == 'frost': apply_backdrop(self, True)
        super().changeEvent(e)
    def open_main_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def open_chat_page(self):
        self.open_main_window()
        self.change_page(1)
        if hasattr(self, 'chat_input') and self.chat_input is not None:
            self.chat_input.setFocus()

    def _sync_spotlight_status(self):
        if hasattr(self, 'spotlight') and self.spotlight is not None:
            self.spotlight.set_status(
                ai_mode=getattr(self, 'ai_mode', 'hybrid'),
                ai_provider=getattr(self, 'ai_provider', 'Local'),
                mic_on=bool(self.mic_on or self.mic_starting),
                assistant_state=getattr(self, 'assistant_state', 'idle'),
                shortcut_label=getattr(self, '_spotlight_hotkey_label', 'Alt + Space'),
                spoken_on=bool(getattr(self, 'voice_output', True)),
            )

    def toggle_spotlight(self):
        if not hasattr(self, 'spotlight') or self.spotlight is None:
            return
        if not self.spotlight.isVisible():
            self.spotlight.clear_clipboard_context()
            win_title = get_foreground_window_title()
            self.spotlight.set_app_context(detect_active_app_context(win_title))
        self._sync_spotlight_status()
        self.spotlight.toggle_spotlight()

    def _on_spotlight_context_action(self, kind: str, payload: str, window_title: str = ''):
        if kind == 'fix_error':
            if hasattr(self, 'spotlight') and self.spotlight is not None:
                self.spotlight.begin_prompt('Fix Error on Screen')
            self.run_error_doctor(window_title=window_title, from_spotlight=True)
        elif kind == 'snap_solve':
            self.start_snap_to_solve()
        elif kind == 'skip_ad':
            if hasattr(self, 'spotlight') and self.spotlight is not None:
                self.spotlight.begin_prompt('Skip YouTube Ad')
            self.send_text_message('skip youtube ad', from_spotlight=True)
        elif kind == 'clipboard':
            self.open_smart_clipboard_ai()
            if payload and hasattr(self, 'spotlight') and self.spotlight is not None and getattr(self.spotlight, '_clipboard_text', ''):
                clip_txt = self.spotlight._clipboard_text
                self.spotlight.clear_clipboard_context()
                self.spotlight.begin_prompt(f"[📋 {payload}]")
                self._on_spotlight_clipboard_action(payload, clip_txt)
        elif payload:
            if hasattr(self, 'spotlight') and self.spotlight is not None:
                self.spotlight.begin_prompt(payload)
            self.send_text_message(payload, from_spotlight=True)

    def activate_workspace_mode(self, mode_id: str, launch_apps: bool = True):
        mid = str(mode_id or '').strip().lower()
        mode = self.workspace_modes.get(mid)
        if mode is None:
            return False
        launched = launch_workspace_targets(mode) if launch_apps else []
        if mode.theme_key and mode.theme_key in THEMES:
            self.apply_ui_theme(mode.theme_key, persist=False)
        if mode.focus_minutes > 0:
            self.focus_timer.start(mode)
            self._focus_tick_count = 0
            self.focus_badge.setText(self.focus_timer.format_badge())
            self.focus_badge.show()
            self._focus_tick_timer.start(1000)
        else:
            self.stop_workspace_focus()
        summary = f"⚡ Activated {mode.label}"
        if mode.focus_minutes > 0:
            summary += f" ({mode.focus_minutes} min Focus Timer started)."
        if launched:
            summary += f" Opened: {', '.join(launched)}."
        self.append_log(summary)
        self.chat_entries.append({'role': 'model', 'text': summary, 'open': False}); del self.chat_entries[:-300]
        self._chat_dirty()
        if hasattr(self, 'spotlight') and self.spotlight is not None and self.spotlight.isVisible():
            self.spotlight.show_reply(summary)
        return True

    def stop_workspace_focus(self):
        self.focus_timer.stop()
        if hasattr(self, '_focus_tick_timer') and self._focus_tick_timer:
            self._focus_tick_timer.stop()
        if hasattr(self, 'focus_badge') and self.focus_badge is not None:
            self.focus_badge.hide()

    def _on_focus_timer_tick(self):
        finished = self.focus_timer.tick()
        if finished:
            label = self.focus_timer.mode_label or 'Focus'
            self.stop_workspace_focus()
            msg = f"🎉 {label} session complete! Great work — take a short break."
            self.append_log(msg)
            self.chat_entries.append({'role': 'model', 'text': msg, 'open': False}); del self.chat_entries[:-300]
            self._chat_dirty()
            if hasattr(self, 'tray_icon') and self.tray_icon is not None:
                self.tray_icon.showMessage('Glass Nova Focus Complete', msg, QSystemTrayIcon.Information, 5000)
            return
        if self.focus_timer.active and hasattr(self, 'focus_badge') and self.focus_badge is not None:
            self.focus_badge.setText(self.focus_timer.format_badge())
        self._focus_tick_count += 1
        if self._focus_tick_count % 5 == 0:
            nudge = self.focus_timer.check_distraction(get_foreground_window_title())
            if nudge:
                self.append_log(f'[Focus Guard] {nudge}')
                if hasattr(self, 'tray_icon') and self.tray_icon is not None:
                    self.tray_icon.showMessage('Glass Nova Focus Guard', nudge, QSystemTrayIcon.Information, 4500)

    def run_error_doctor(self, window_title: str = '', from_spotlight: bool = False):
        wt = window_title or get_foreground_window_title()
        prompt = build_error_doctor_prompt(wt)
        if from_spotlight:
            self.send_text_message(prompt, from_spotlight=True)
        else:
            self.open_chat_page()
            self.send_text_message(prompt)

    def start_snap_to_solve(self, hint: str = ''):
        if hasattr(self, 'spotlight') and self.spotlight is not None and self.spotlight.isVisible():
            self.spotlight.hide()
        prompt = build_snap_solve_prompt(hint)
        self.start_screen_pointing_ui(question=prompt)

    def toggle_lecture_copilot(self):
        if not self.lecture_session.active:
            self.lecture_session.start('Live Lecture / Meeting')
            if hasattr(self, 'lecture_mode_btn') and self.lecture_mode_btn is not None:
                self.lecture_mode_btn.setText('■  Stop Lecture Notes')
                self.lecture_mode_btn.setObjectName('primary')
                if hasattr(self.lecture_mode_btn, '_glow_filter') and self.lecture_mode_btn._glow_filter is not None:
                    self.lecture_mode_btn._glow_filter.set_primary(True)
                self.lecture_mode_btn.style().unpolish(self.lecture_mode_btn)
                self.lecture_mode_btn.style().polish(self.lecture_mode_btn)
            self.append_log('🎙 Live Lecture Co-Pilot started — speak or chat and click Stop when done to extract notes & tasks.')
        else:
            res = self.lecture_session.stop()
            if hasattr(self, 'lecture_mode_btn') and self.lecture_mode_btn is not None:
                self.lecture_mode_btn.setText('🎙  Live Lecture Notes')
                self.lecture_mode_btn.setObjectName('')
                if hasattr(self.lecture_mode_btn, '_glow_filter') and self.lecture_mode_btn._glow_filter is not None:
                    self.lecture_mode_btn._glow_filter.set_primary(False)
                self.lecture_mode_btn.style().unpolish(self.lecture_mode_btn)
                self.lecture_mode_btn.style().polish(self.lecture_mode_btn)
            self._last_notes_result = res
            lines = [f"📝 **{res.title}**"]
            if res.summary_bullets:
                lines.append('\n'.join(f"• {b}" for b in res.summary_bullets[:6]))
            if res.action_items:
                lines.append("\n✅ **Action Tasks Extracted:**\n" + '\n'.join(f"- {t}" for t in res.action_items))
            if not res.summary_bullets and not res.action_items:
                lines.append('No transcript captured during this session. Turn on Voice or type notes while Live Lecture Notes is active.')
            summary_txt = '\n'.join(lines)
            self.chat_entries.append({'role': 'model', 'text': summary_txt, 'open': False}); del self.chat_entries[:-300]
            self._chat_dirty()
            self.open_chat_page()
            self.append_log(f'[Lecture Co-Pilot] Finished: {len(res.summary_bullets)} notes, {len(res.action_items)} tasks.')

    def handle_nova_ui_voice_command(self, text: str, silent_chat: bool = False) -> bool:
        """Execute a natural voice/chat command that controls Glass Nova's own theme, tab, bot, glass, or Co-Pilot."""
        hit = match_nova_ui_voice_command(text)
        if hit is None:
            return False
        action, arg = hit
        reply = ''
        if action == 'theme':
            self.apply_ui_theme(arg, persist=True)
            reply = f"🎨 Switched Glass Nova theme to {THEMES[arg]['label']}."
        elif action == 'page':
            idx_map = {'overview': 0, 'chat': 1, 'tasks': 2, 'tools': 3, 'settings': 4}
            idx = idx_map.get(arg, 0)
            self.open_main_window()
            self.change_page(idx)
            reply = f"📂 Opened {arg.title()}."
        elif action == 'bot_show':
            if not self.orb.isVisible():
                self.toggle_orb()
            reply = '🤖 Floating Companion Bot is now visible.'
        elif action == 'bot_hide':
            if self.orb.isVisible():
                self.toggle_orb()
            reply = '🤖 Floating Companion Bot is now hidden.'
        elif action == 'bot_kind':
            self.set_bot(arg)
            reply = f"🤖 Switched Companion Bot to {BOT_NAMES.get(arg, arg)}."
        elif action == 'glass':
            if self.glass_mode != arg:
                self.cycle_glass()
            reply = f"✨ Switched glass style to {'Frosted blur' if arg == 'frost' else 'Clear'}."
        elif action == 'error_doctor':
            self.run_error_doctor()
            return True
        elif action == 'snap_solve':
            self.start_snap_to_solve()
            return True
        elif action == 'lecture_start':
            if not self.lecture_session.active:
                self.toggle_lecture_copilot()
            reply = '🎙 Live Lecture Notes started.'
        elif action == 'lecture_stop':
            if self.lecture_session.active:
                self.toggle_lecture_copilot()
                return True
            reply = '🎙 Live Lecture Notes is already off.'
        if reply:
            self.append_log(reply)
            if not silent_chat:
                self.chat_entries.append({'role': 'model', 'text': reply, 'open': False}); del self.chat_entries[:-300]
                self._chat_dirty()
            if hasattr(self, 'spotlight') and self.spotlight is not None and self.spotlight.isVisible():
                self.spotlight.show_reply(reply)
        return True

    def _on_spotlight_submitted(self, msg: str):
        self.send_text_message(msg, from_spotlight=True)

    def open_smart_clipboard_ai(self):
        if not hasattr(self, 'spotlight') or self.spotlight is None:
            return
        cb = QApplication.clipboard()
        raw = cb.text() if cb is not None else ''
        prep = prepare_clipboard_text(raw)
        self._sync_spotlight_status()
        if prep.ok:
            self.spotlight.set_clipboard_context(prep.text, prep.preview, prep.char_count, redacted=prep.redacted)
            self.spotlight.show_spotlight()
            return
        # Also support screenshots / images on the clipboard (e.g., Win + Shift + S)
        if cb is not None:
            qimg = cb.image()
            if qimg is not None and not qimg.isNull():
                img_b64, iw, ih = prepare_clipboard_qimage_jpeg_b64(qimg)
                if img_b64:
                    self.spotlight.set_clipboard_image_context(img_b64, iw, ih)
                    self.spotlight.show_spotlight()
                    return
        self.spotlight.clear_clipboard_context()
        self.spotlight.show_spotlight()
        self.spotlight.show_error(prep.error)

    def _on_spotlight_clipboard_image(self, image_b64: str, prompt: str = ''):
        if not self.ensure_backend():
            self._spotlight_turn_active = False
            return
        clean_p = str(prompt or '').strip() or 'Describe and explain what is shown in this image.'
        display_txt = f'[🖼 Clipboard Image] {clean_p}'
        self._chat_close('voice'); self._chat_close('model')
        self.chat_entries.append({'role': 'you', 'text': display_txt, 'open': False}); del self.chat_entries[:-300]
        self._awaiting_reply = True; self._chat_dirty(); self.set_orb_state('thinking')
        self._save_chat_history()
        self._spotlight_turn_active = True
        self.send_cmd(cmd='text_with_image', text=clean_p, image_b64=image_b64, mime_type='image/jpeg')

    def _on_spotlight_clipboard_action(self, action_key: str, clip_text: str, custom_instruction: str = ''):
        if not self.ensure_backend():
            self._spotlight_turn_active = False
            return
        display_txt, backend_txt = build_clipboard_prompt(action_key, clip_text, custom_instruction)
        self._chat_close('voice'); self._chat_close('model')
        self.chat_entries.append({'role': 'you', 'text': display_txt, 'open': False}); del self.chat_entries[:-300]
        self._awaiting_reply = True; self._chat_dirty(); self.set_orb_state('thinking')
        self._save_chat_history()
        self._spotlight_turn_active = True
        self.send_cmd(cmd='text', text=backend_txt)

    def _spotlight_point_at_screen(self, question: str = ''):
        self.start_screen_pointing_ui(question=question or None)

    def _register_win32_global_hotkeys(self):
        """Register OS-wide Windows hotkeys via user32.RegisterHotKey on Nova's HWND (no background polling thread)."""
        if sys.platform != 'win32' or self._global_hotkeys_registered:
            return
        try:
            import ctypes
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            # MOD_CONTROL (0x0002) | MOD_SHIFT (0x0004) | MOD_NOREPEAT (0x4000) = 0x4006
            # 0x4E = 'N' (ID 9001: Toggle Floating Companion), 0x50 = 'P' (ID 9002: Point at Screen)
            r1 = bool(user32.RegisterHotKey(hwnd, 9001, 0x4006, 0x4E))
            r2 = bool(user32.RegisterHotKey(hwnd, 9002, 0x4006, 0x50))
            # ID 9003: Quick-Ask Spotlight — Alt + Space (0x4001, 0x20), fallback Ctrl + Alt + Space (0x4003, 0x20)
            r3 = bool(user32.RegisterHotKey(hwnd, 9003, 0x4001, 0x20))
            if r3:
                self._spotlight_hotkey_label = 'Alt + Space'
            else:
                r3 = bool(user32.RegisterHotKey(hwnd, 9003, 0x4003, 0x20))
                if r3:
                    self._spotlight_hotkey_label = 'Ctrl + Alt + Space'
                    if hasattr(self, 'spotlight') and self.spotlight is not None:
                        self.spotlight.set_shortcut_label(self._spotlight_hotkey_label)
                    if hasattr(self, 'tray_spotlight_act') and self.tray_spotlight_act is not None:
                        self.tray_spotlight_act.setText('⚡ Quick-Ask Spotlight (Ctrl + Alt + Space)')
                    if hasattr(self, 'spotlight_btn') and self.spotlight_btn is not None:
                        self.spotlight_btn.setText('⚡  Open Quick-Ask Spotlight (Ctrl + Alt + Space)')
            # ID 9004: Smart Clipboard AI — Alt + Shift + C (0x4005, 0x43), fallback Ctrl + Alt + C (0x4003, 0x43)
            r4 = bool(user32.RegisterHotKey(hwnd, 9004, 0x4005, 0x43))
            if r4:
                self._clipboard_hotkey_label = 'Alt + Shift + C'
            else:
                r4 = bool(user32.RegisterHotKey(hwnd, 9004, 0x4003, 0x43))
                if r4:
                    self._clipboard_hotkey_label = 'Ctrl + Alt + C'
                    if hasattr(self, 'tray_clipboard_act') and self.tray_clipboard_act is not None:
                        self.tray_clipboard_act.setText('📋 Smart Clipboard AI (Ctrl + Alt + C)')
                    if hasattr(self, 'clipboard_ai_btn') and self.clipboard_ai_btn is not None:
                        self.clipboard_ai_btn.setText('📋  Smart Clipboard AI (Ctrl + Alt + C)')
            # ID 9005: Toggle SkyCore Ultra Mode — Ctrl + Shift + U (0x4006, 0x55)
            r5 = bool(user32.RegisterHotKey(hwnd, 9005, 0x4006, 0x55))
            # Prevent double-triggering when the main window is focused and Win32 global hotkeys are active
            if hasattr(self, '_companion_shortcut') and self._companion_shortcut is not None:
                self._companion_shortcut.setEnabled(not r1)
            if hasattr(self, '_point_shortcut') and self._point_shortcut is not None:
                self._point_shortcut.setEnabled(not r2)
            if hasattr(self, '_spotlight_shortcut') and self._spotlight_shortcut is not None:
                self._spotlight_shortcut.setEnabled(not r3)
            if hasattr(self, '_clipboard_shortcut') and self._clipboard_shortcut is not None:
                self._clipboard_shortcut.setEnabled(not r4)
            if hasattr(self, '_ultra_shortcut') and self._ultra_shortcut is not None:
                self._ultra_shortcut.setEnabled(not r5)
            self._global_hotkeys_registered = r1 or r2 or r3 or r4 or r5
        except Exception:
            pass

    def _unregister_win32_global_hotkeys(self):
        if sys.platform != 'win32' or not getattr(self, '_global_hotkeys_registered', False):
            return
        try:
            import ctypes
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            user32.UnregisterHotKey(hwnd, 9001)
            user32.UnregisterHotKey(hwnd, 9002)
            user32.UnregisterHotKey(hwnd, 9003)
            user32.UnregisterHotKey(hwnd, 9004)
            user32.UnregisterHotKey(hwnd, 9005)
        except Exception:
            pass
        self._global_hotkeys_registered = False

    def nativeEvent(self, eventType, message):
        if sys.platform == 'win32':
            try:
                import ctypes
                from ctypes import wintypes
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == 0x0312:  # WM_HOTKEY
                    hk_id = int(msg.wParam)
                    if hk_id == 9001:
                        QTimer.singleShot(0, self.toggle_orb)
                        return True, 0
                    elif hk_id == 9002:
                        QTimer.singleShot(0, self.start_screen_pointing_ui)
                        return True, 0
                    elif hk_id == 9003:
                        QTimer.singleShot(0, self.toggle_spotlight)
                        return True, 0
                    elif hk_id == 9004:
                        QTimer.singleShot(0, self.open_smart_clipboard_ai)
                        return True, 0
                    elif hk_id == 9005:
                        QTimer.singleShot(0, self.toggle_skycore_ultra_mode)
                        return True, 0
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def closeEvent(self, e):
        if self.minimize_to_tray and not self._force_quit:
            e.ignore()
            self.hide()
            if hasattr(self, 'tray_icon') and self.tray_icon.isVisible():
                self.tray_icon.showMessage(
                    APP_NAME,
                    'Nova is running in the background. Say "Hey Nova" or click this icon to open.',
                    QSystemTrayIcon.Information,
                    2500
                )
            return
        self.quit_app()
        e.accept()

    def quit_app(self):
        if getattr(self, '_quitting', False):
            return
        self._quitting = True
        self._force_quit = True
        try:
            self._close_skycore_visuals()
        except Exception:
            pass
        try:
            self.hide()
        except Exception:
            pass
        if hasattr(self, 'lifecycle') and self.lifecycle:
            self.lifecycle.shutdown_all()
        try:
            self._stop_update_worker()
            self._stop_download_worker()
            for w in list(getattr(self, '_retired_workers', []) or []):
                try:
                    w.requestInterruption()
                    if w.isRunning():
                        w.wait(1500)
                except Exception:
                    pass
        except Exception:
            pass
        QApplication.quit()

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.open_main_window()

    def _handle_wake_word_qt(self):
        # Issue #4: Atomically consume trailing command from background wake-word thread
        if self.wake_listener and hasattr(self.wake_listener, 'consume_last_command'):
            trailing_cmd = self.wake_listener.consume_last_command()
        else:
            trailing_cmd = getattr(self.wake_listener, 'last_command', '') if self.wake_listener else ''
            if self.wake_listener:
                self.wake_listener.last_command = ''

        # Strict Text Mode lock: never auto-reactivate Nova bot, conversational mic, or voice mode
        if getattr(self, 'text_mode_active', False):
            if self.wake_listener:
                self.wake_listener.pause()
            self._update_wake_badge(paused=True)
            self.append_log('[Text Mode] Ignored wake-word trigger while Text Mode is active.')
            return

        self.append_log(f'[Wake Word] "Hey Nova" detected!{(" (" + trailing_cmd + ")") if trailing_cmd else ""}')
        # Only react if the floating bot is already visible — never force-enable the bot on wake word
        if hasattr(self, 'orb') and self.orb and self.orb.isVisible() and hasattr(self.orb, 'react'):
            self.orb.react(2.0)

        # If the user spoke a direct voice-control command while conversational listening is OFF
        # (e.g., "Nova, mute your voice", "Nova, stop speaking", "Nova, switch to text mode"),
        # execute it without secretly activating full conversational listening!
        vc_hit = match_voice_control_command(trailing_cmd) if trailing_cmd else None
        if vc_hit is not None and vc_hit['control'] not in ('start_listening', 'voice_mode'):
            if self.ensure_backend():
                self.send_cmd(cmd='voice_control', control=vc_hit['control'], from_voice=True)
            if self.wake_enabled and self.wake_listener and not (self.mic_on or self.mic_starting):
                self.wake_listener.resume()
                self._update_wake_badge(paused=False)
            return

        # Wake word turns the microphone ON without forcing the Floating Companion Bot back on
        if self.wake_listener:
            self.wake_listener.pause()
        self._update_wake_badge(paused=True)
        if not (self.mic_on or self.mic_starting):
            if self.ensure_backend():
                self.mic_starting = True
                self._voice_btn_text()
                QTimer.singleShot(150, lambda c=trailing_cmd: self.send_cmd(cmd='wake_greet', command=c))
            elif self.wake_enabled and self.wake_listener and not getattr(self, 'text_mode_active', False):
                # Issue #3: Recover wake-word listening if backend failed to start
                self.wake_listener.resume()
                self._update_wake_badge(paused=False)
        elif trailing_cmd and self.backend_running():
            self.send_cmd(cmd='text', text=trailing_cmd)

    def _handle_wake_status_qt(self, status):
        self._update_wake_badge(status=status)

    def _update_wake_badge(self, paused=False, status=None):
        st = status or (self.wake_listener.status if hasattr(self, 'wake_listener') and self.wake_listener else 'stopped')
        in_text_mode = bool(getattr(self, 'text_mode_active', False))
        wake_active_now = bool(self.wake_enabled and not paused and not in_text_mode and st == 'listening' and not (self.mic_on or self.mic_starting))
        if hasattr(self, 'voice_state'):
            self.voice_state.set_wake_word(enabled=self.wake_enabled, active=wake_active_now)
        if hasattr(self, 'wake_badge') and self.wake_badge is not None:
            th = get_theme(getattr(self, 'theme_key', 'cyan'))
            ar, ag, ab = th['acc_rgb']
            is_light = bool(th['light'])
            if not self.wake_enabled:
                self.wake_badge.setText('👂 Wake Word: Off')
                bg = 'rgba(15,23,42,20)' if is_light else 'rgba(40,50,60,90)'
                bd = 'rgba(15,23,42,75)' if is_light else 'rgba(120,130,140,100)'
                col = '#334155' if is_light else '#9cb5c6'
                self.wake_badge.setStyleSheet(f'padding:3px 10px;background:{bg};border:1px solid {bd};border-radius:10px;font-size:9pt;font-weight:600;color:{col}')
                self.wake_badge.setToolTip('Wake-word monitoring is OFF. Use the Mic button to start listening.')
            elif in_text_mode:
                self.wake_badge.setText('👂 Wake Word: Paused (Text Mode)')
                bg = 'rgba(99,102,241,28)' if is_light else 'rgba(95,70,155,105)'
                bd = '#6366f1' if is_light else '#b59bff'
                col = '#312e81' if is_light else '#efe6ff'
                self.wake_badge.setStyleSheet(f'padding:3px 10px;background:{bg};border:1px solid {bd};border-radius:10px;font-size:9pt;font-weight:600;color:{col}')
                self.wake_badge.setToolTip('Wake-word reactivation is paused while Text Mode is active. Switch back to Voice Mode or click Mic ON manually to re-enable.')
            elif paused or st == 'paused' or self.mic_on or self.mic_starting:
                self.wake_badge.setText('👂 Wake Word: Paused (Mic Active)')
                bg = 'rgba(217,119,6,28)' if is_light else 'rgba(180,120,30,90)'
                bd = '#d97706' if is_light else 'rgba(255,180,60,140)'
                col = '#78350f' if is_light else '#ffe4a0'
                self.wake_badge.setStyleSheet(f'padding:3px 10px;background:{bg};border:1px solid {bd};border-radius:10px;font-size:9pt;font-weight:600;color:{col}')
                self.wake_badge.setToolTip('Wake-word listener is paused while conversational microphone listening is active.')
            elif st == 'error':
                self.wake_badge.setText('👂 Wake Word: Error')
                bg = 'rgba(220,38,38,24)' if is_light else 'rgba(180,40,40,90)'
                bd = '#dc2626' if is_light else 'rgba(255,80,80,140)'
                col = '#991b1b' if is_light else '#ffa0a0'
                self.wake_badge.setStyleSheet(f'padding:3px 10px;background:{bg};border:1px solid {bd};border-radius:10px;font-size:9pt;font-weight:600;color:{col}')
            else:
                self.wake_badge.setText('👂 Wake Word: Active (Local)')
                bg = f'rgba({ar},{ag},{ab},32)' if is_light else 'rgba(30,120,180,90)'
                bd = f'rgba({ar},{ag},{ab},140)'
                col = '#0f172a' if is_light else th['brand']
                self.wake_badge.setStyleSheet(f'padding:3px 10px;background:{bg};border:1px solid {bd};border-radius:10px;font-size:9pt;font-weight:600;color:{col}')
                self.wake_badge.setToolTip('Local offline wake-word monitoring is active even when conversational mic is OFF. Say "Nova, start listening" to activate full listening.')
        if self.backend_running():
            self.send_cmd(cmd='wake_state', enabled=self.wake_enabled, active=wake_active_now)
        self._update_wake_btn_text()
        self._sync_voice_control_ui()

    def _update_wake_btn_text(self):
        txt = 'Wake Word ("Hey Nova"): Active   (click to pause)' if self.wake_enabled else 'Wake Word ("Hey Nova"): Paused   (click to resume)'
        if hasattr(self, 'wake_btn'):
            self.wake_btn.setText(txt)
        if hasattr(self, 'tray_wake_act'):
            self.tray_wake_act.setText('Wake Word: Active' if self.wake_enabled else 'Wake Word: Paused')
        self._sync_setting_switch('wake', self.wake_enabled)

    def toggle_wake_word(self):
        self.wake_enabled = not self.wake_enabled
        self.settings.setValue('wake_enabled', 'true' if self.wake_enabled else 'false')
        if self.wake_enabled:
            if self.wake_listener:
                if getattr(self, 'text_mode_active', False) or getattr(self, 'mic_on', False) or getattr(self, 'mic_starting', False):
                    self.wake_listener.pause()
                else:
                    self.wake_listener.start()
                    self.wake_listener.resume()
            self.append_log('Wake word "Hey Nova" enabled.')
        else:
            if self.wake_listener:
                self.wake_listener.pause()
            self.append_log('Wake word "Hey Nova" paused.')
        self._update_wake_badge()

    def toggle_startup(self):
        now = is_run_at_startup()
        set_run_at_startup(not now)
        self._update_startup_btn_text()

    # -- Offline AI (Ollama) & Local Knowledge Settings
    def _update_ollama_gpu_btn(self):
        if hasattr(self, 'ollama_gpu_btn'):
            self.ollama_gpu_btn.setText('Mode: CPU-Only' if _UI_OLLAMA.cpu_only else 'Mode: GPU + CPU')

    def _refresh_offline_settings(self, probe_ollama=True):
        installed_chat, installed_vision = [], []
        if probe_ollama:
            try:
                for m in _UI_OLLAMA.list_models(timeout=1.2, force_refresh=True):
                    name = m.get('name', '')
                    if not name:
                        continue
                    if m.get('is_vision'):
                        installed_vision.append(name)
                    else:
                        installed_chat.append(name)
            except Exception:
                pass
        chat_choices = list(dict.fromkeys(
            ([_UI_OLLAMA.preferred_model] if _UI_OLLAMA.preferred_model else [])
            + installed_chat
            + list(RECOMMENDED_4GB_TEXT_MODELS)
        ))
        vision_choices = list(dict.fromkeys(
            ([_UI_OLLAMA.preferred_vision_model] if _UI_OLLAMA.preferred_vision_model else [])
            + installed_vision
            + list(RECOMMENDED_4GB_VISION_MODELS)
        ))
        if hasattr(self, 'ollama_chat_combo'):
            self.ollama_chat_combo.clear()
            self.ollama_chat_combo.addItem('(Auto-select best installed)', '')
            for name in chat_choices:
                self.ollama_chat_combo.addItem(name, name)
            self.ollama_chat_combo.setCurrentText(_UI_OLLAMA.preferred_model or '(Auto-select best installed)')
        if hasattr(self, 'ollama_vision_combo'):
            self.ollama_vision_combo.clear()
            self.ollama_vision_combo.addItem('(Auto-select best vision)', '')
            for name in vision_choices:
                self.ollama_vision_combo.addItem(name, name)
            self.ollama_vision_combo.setCurrentText(_UI_OLLAMA.preferred_vision_model or '(Auto-select best vision)')
        self._update_ollama_gpu_btn()
        if hasattr(self, 'kb_folders_list'):
            self.kb_folders_list.clear()
            for folder in knowledge_store.list_folders():
                self.kb_folders_list.addItem(QListWidgetItem(folder))
        if hasattr(self, 'offline_settings_lbl'):
            if probe_ollama:
                total_inst = len(installed_chat) + len(installed_vision)
                self.offline_settings_lbl.setText(
                    f'Ollama models detected: {total_inst} · Indexed folders: {len(knowledge_store.list_folders())} · Local storage: DPAPI encrypted'
                )
            else:
                self.offline_settings_lbl.setText(
                    f'Indexed folders: {len(knowledge_store.list_folders())} · Click "Refresh Installed" to query local Ollama models.'
                )

    def _apply_offline_models(self):
        chat_val = self.ollama_chat_combo.currentText().strip()
        if chat_val.startswith('(Auto-select'):
            chat_val = ''
        vis_val = self.ollama_vision_combo.currentText().strip()
        if vis_val.startswith('(Auto-select'):
            vis_val = ''
        _UI_OLLAMA.preferred_model = chat_val
        _UI_OLLAMA.preferred_vision_model = vis_val
        _UI_OLLAMA.save_config()
        if self.backend_running():
            self.send_cmd(
                cmd='offline_config',
                model=chat_val,
                vision_model=vis_val,
                cpu_only=_UI_OLLAMA.cpu_only,
            )
        if hasattr(self, 'offline_settings_lbl'):
            self.offline_settings_lbl.setText(
                f"Saved Ollama preferences: chat='{chat_val or 'auto'}', vision='{vis_val or 'auto'}'."
            )

    def _toggle_ollama_cpu_only(self):
        _UI_OLLAMA.cpu_only = not _UI_OLLAMA.cpu_only
        _UI_OLLAMA.save_config()
        self._update_ollama_gpu_btn()
        if self.backend_running():
            self.send_cmd(
                cmd='offline_config',
                model=_UI_OLLAMA.preferred_model,
                vision_model=_UI_OLLAMA.preferred_vision_model,
                cpu_only=_UI_OLLAMA.cpu_only,
            )
        if hasattr(self, 'offline_settings_lbl'):
            self.offline_settings_lbl.setText(
                'Switched Ollama to CPU-only mode (0 VRAM).' if _UI_OLLAMA.cpu_only
                else 'Switched Ollama to GPU acceleration with automatic CPU fallback.'
            )

    def _kb_add_folder(self):
        folder = QFileDialog.getExistingDirectory(self, 'Select Folder for Local Knowledge Indexing')
        if not folder:
            return
        res = knowledge_store.add_folder(folder)
        msg = res.get('message', 'Folder added.' if res.get('ok') else 'Could not add folder.')
        self._refresh_offline_settings(probe_ollama=False)
        if hasattr(self, 'offline_settings_lbl'):
            self.offline_settings_lbl.setText(msg)

    def _kb_remove_folder(self):
        item = self.kb_folders_list.currentItem() if hasattr(self, 'kb_folders_list') else None
        if not item:
            if hasattr(self, 'offline_settings_lbl'):
                self.offline_settings_lbl.setText('Select a folder from the list first to remove it.')
            return
        res = knowledge_store.remove_folder(item.text())
        self._refresh_offline_settings(probe_ollama=False)
        if hasattr(self, 'offline_settings_lbl'):
            self.offline_settings_lbl.setText(res.get('message', 'Folder removed.'))

    def _kb_reindex_all(self):
        folders = knowledge_store.list_folders()
        if not folders:
            if hasattr(self, 'offline_settings_lbl'):
                self.offline_settings_lbl.setText('No opt-in folders configured yet. Click "+ Add Folder…" first.')
            return
        res = knowledge_store.reindex()
        if hasattr(self, 'offline_settings_lbl'):
            self.offline_settings_lbl.setText(res.get('message', f'Re-indexed {len(folders)} local knowledge folder(s).'))

    def _update_startup_btn_text(self):
        active = is_run_at_startup()
        txt = 'Start with Windows: Enabled   (click to disable)' if active else 'Start with Windows: Disabled   (click to enable)'
        if hasattr(self, 'startup_btn'):
            self.startup_btn.setText(txt)
        if hasattr(self, 'tray_startup_act'):
            self.tray_startup_act.setChecked(active)
        self._sync_setting_switch('startup', active)

    def toggle_minimize_to_tray(self):
        self.minimize_to_tray = not self.minimize_to_tray
        self.settings.setValue('close_to_tray', 'true' if self.minimize_to_tray else 'false')
        self._update_tray_btn_text()

    def _update_tray_btn_text(self):
        txt = (
            'Close Button (×): Minimize to Tray   (click to make × exit Nova)'
            if self.minimize_to_tray
            else 'Close Button (×): Exit Nova Completely   (click to minimize to tray instead)'
        )
        if hasattr(self, 'tray_toggle_btn'):
            self.tray_toggle_btn.setText(txt)
        self._sync_setting_switch('tray', self.minimize_to_tray)
        if hasattr(self, 'close_btn') and self.close_btn is not None:
            self.close_btn.setToolTip(
                'Minimize Glass Nova to System Tray (use Tray → Exit Glass Nova to quit)'
                if self.minimize_to_tray
                else 'Close & Exit Glass Nova'
            )

    def _prompt_permission(self, req_id: str, cat: str, details: str) -> str:
        spotlight_mode = bool(
            getattr(self, '_spotlight_turn_active', False)
            or (hasattr(self, 'spotlight') and self.spotlight is not None and self.spotlight.isVisible())
        )
        main_visible = bool(self.isVisible() and not self.isMinimized())
        standalone_popup = spotlight_mode or not main_visible
        if not standalone_popup:
            self.open_main_window()
        was_wake_listening = bool(
            hasattr(self, 'wake_listener') and self.wake_listener and self.wake_listener.status == 'listening'
        )
        if was_wake_listening:
            self.wake_listener.pause()
        dlg = PermissionDialog(cat, details, None if standalone_popup else self)
        dlg.setWindowModality(Qt.ApplicationModal)
        if standalone_popup:
            dlg.setWindowFlag(Qt.WindowStaysOnTopHint, True)
            screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
            if screen is not None:
                dlg.adjustSize()
                geo = screen.availableGeometry()
                dlg.move(
                    geo.x() + (geo.width() - dlg.width()) // 2,
                    geo.y() + (geo.height() - dlg.height()) // 2,
                )
        self._active_perm_dialogs[req_id] = dlg
        try:
            if standalone_popup:
                def _focus_perm_popup(d=dlg):
                    d.raise_()
                    d.activateWindow()
                    if sys.platform == 'win32' and os.environ.get('QT_QPA_PLATFORM', '').strip().lower() != 'offscreen':
                        try:
                            import ctypes
                            ctypes.windll.user32.SetForegroundWindow(int(d.winId()))
                        except Exception:
                            pass
                QTimer.singleShot(0, _focus_perm_popup)
            dlg.exec()
        finally:
            self._active_perm_dialogs.pop(req_id, None)
            if was_wake_listening and self.wake_enabled and not self.text_mode_active and not (self.mic_on or self.mic_starting):
                self.wake_listener.resume()
        decision = dlg.selected_decision
        if decision in ('session', 'allow_session'):
            PermissionManager().grant_session(cat)
        self.append_log(f'[Permission] {cat} -> {decision}')
        self._refresh_perms_ui()
        return decision

    def grant_all_permissions(self):
        from nova.permissions import ALWAYS_PROMPT_CATEGORIES
        self.send_cmd(cmd='perm_grant', category='all')
        pm = PermissionManager()
        granted = []
        for cat in CATEGORIES.keys():
            if cat not in ALWAYS_PROMPT_CATEGORIES:
                pm.grant_session(cat)
                granted.append(cat)
        self.append_log(f'[Permission] Granted all standard session permissions ({len(granted)} categories). High-risk actions still confirm per action.')
        self._refresh_perms_ui()

    def revoke_all_permissions(self):
        self.send_cmd(cmd='perm_revoke', category='all')
        PermissionManager().revoke_all()
        self.append_log('[Permission] Revoked all active session permissions.')
        self._refresh_perms_ui()

    def _get_permissions_summary(self) -> str:
        grants = PermissionManager().get_status()
        active_grants = [k for k, v in grants.items() if v]
        if not active_grants:
            return 'No session permissions currently granted. Nova will prompt when needed.'
        lines = ['Active Session Permissions:']
        for k in active_grants:
            info = CATEGORIES.get(k, {})
            title = info.get('title', k)
            lines.append(f'  • {title} ({k})')
        return '\n'.join(lines)

    def _refresh_perms_ui(self):
        if hasattr(self, 'perm_status_lbl'):
            self.perm_status_lbl.setText(self._get_permissions_summary())

    # -- glass + orb settings
    def apply_backdrop(self):
        msg = apply_backdrop(self, self.glass_mode == 'frost')
        if msg: self.append_log(msg)
    def apply_ui_theme(self, theme_key: str = 'cyan', persist: bool = True):
        key = str(theme_key or 'cyan').strip().lower()
        if key not in THEMES:
            key = 'cyan'
        self.theme_key = key
        if persist:
            self.settings.setValue('ui_theme', key)
        self.setStyleSheet(build_theme_stylesheet(key))
        if hasattr(self, 'root') and self.root is not None:
            self.root.set_theme(key)
        if hasattr(self, 'pill') and self.pill is not None:
            self.pill.set_theme(key)
        if hasattr(self, 'spotlight') and self.spotlight is not None:
            self.spotlight.apply_theme(key)
        th = get_theme(key)
        ar, ag, ab = th['acc_rgb']
        if hasattr(self, 'top_brand_lbl') and self.top_brand_lbl is not None:
            self.top_brand_lbl.setStyleSheet(f"font-weight:700;color:{th['brand']}")
        if hasattr(self, 'update_version_lbl') and self.update_version_lbl is not None:
            self.update_version_lbl.setStyleSheet(f"font-weight:600;color:{th['brand']}")
        if hasattr(self, 'chat_attach_bar') and self.chat_attach_bar is not None:
            abg = f"rgba({ar},{ag},{ab},28)" if th['light'] else 'rgba(20,52,86,155)'
            self.chat_attach_bar.setStyleSheet(f"QFrame{{background:{abg};border:1px solid rgba({ar},{ag},{ab},135);border-radius:10px}}")
        if hasattr(self, 'chat_attach_lbl') and self.chat_attach_lbl is not None:
            self.chat_attach_lbl.setStyleSheet(f"color:{th['text']};font-size:9pt;font-weight:600")
        if hasattr(self, 'chat_status_bar') and self.chat_status_bar is not None:
            bar_bg = f"rgba({ar},{ag},{ab},28)" if th['light'] else f"rgba({ar},{ag},{ab},24)"
            bar_bd = f"rgba({ar},{ag},{ab},110)"
            self.chat_status_bar.setStyleSheet(f"font-size:8.5pt;padding:4px 8px;background:{bar_bg};border:1px solid {bar_bd};border-radius:8px;color:{th['text']}")
        if hasattr(self, 'wake_badge') and self.wake_badge is not None:
            self._update_wake_badge()
        for sw in getattr(self, '_theme_toggles', []):
            sw.set_theme(key)
        for gf in getattr(self, '_hover_glows', []):
            gf.set_theme(key)
        for k, btn in getattr(self, '_theme_buttons', {}).items():
            btn.setObjectName('primary' if k == key else '')
            if hasattr(btn, '_glow_filter') and btn._glow_filter is not None:
                btn._glow_filter.set_primary(k == key)
            btn.style().unpolish(btn); btn.style().polish(btn)
        if hasattr(self, 'chatlog') and self.chatlog is not None:
            self._render_chat()

    def _sync_setting_switch(self, key: str, checked: bool):
        sw = getattr(self, '_setting_switches', {}).get(key)
        if sw is not None:
            sw.setChecked(bool(checked))

    def _glass_text(self): self.glass_btn.setText('Glass: Clear — 100% see-through   (click for Frosted blur)' if self.glass_mode == 'clear' else 'Glass: Frosted blur   (click for Clear)')
    def cycle_glass(self):
        self.glass_mode = 'frost' if self.glass_mode == 'clear' else 'clear'; self.settings.setValue('glass_mode', self.glass_mode); self._glass_text(); self._layout_mode(); self.apply_backdrop()
    def set_tint(self, v): self.tint = cl(int(v), 145, 252); self.root.set_tint(self.tint); self.settings.setValue('tint', self.tint)
    def set_orb_state(self, s):
        self.assistant_state = s
        self.hero_orb.set_state(s)
        self.orb.set_assistant_state(s)
        if hasattr(self, 'state_badge') and self.state_badge is not None:
            labels = {
                'idle': ('● Idle', 'rgba(25,95,145,110)', 'rgba(90,210,255,130)', '#b8f4ff'),
                'listening': ('🎙 Listening', 'rgba(20,145,195,140)', '#45e6ff', '#ffffff'),
                'thinking': ('✦ Thinking', 'rgba(85,95,215,145)', '#a8b8ff', '#ffffff'),
                'speaking': ('🔊 Speaking', 'rgba(25,175,175,145)', '#65fff0', '#ffffff'),
                'waiting_approval': ('⏳ Waiting Approval', 'rgba(195,130,20,165)', '#ffd060', '#fff8e0'),
                'executing': ('⚙ Executing', 'rgba(30,170,105,165)', '#60ffaa', '#ffffff'),
                'paused': ('⏸ Paused', 'rgba(70,85,105,135)', 'rgba(150,175,200,130)', '#d0e2f2'),
                'error': ('⚠ Error', 'rgba(185,40,50,165)', '#ff8088', '#ffe6e8'),
            }
            txt, bg, border, col = labels.get(s, labels['idle'])
            self.state_badge.setText(txt)
            self.state_badge.setStyleSheet(f'padding:3px 10px;background:{bg};border:1px solid {border};border-radius:10px;font-size:9pt;font-weight:700;color:{col}')
        self._sync_spotlight_status()

    def _show_companion_only(self):
        if hasattr(self, 'orb') and self.orb:
            self.orb.show_bot()
            self._sync_setting_switch('orb', True)

    def _hide_companion_only(self):
        if hasattr(self, 'orb') and self.orb:
            self.orb.hide()
            self._sync_setting_switch('orb', False)
    def _make_bot(self, kind):                   # bots are created once (Ghost only when first chosen) and reused
        if kind in self.bots: return self.bots[kind]
        try:
            if kind == 'ghost':
                from ghost import GhostWidget
                b = GhostWidget(self.settings)
            elif kind == 'pet':
                from pet_engine import PetWidget
                b = PetWidget(self.settings)
            elif kind == 'cloudy':
                from cloudy import CloudyWidget
                b = CloudyWidget(self.settings)
            else: b = DesktopBot(self.settings)
        except Exception as e: self._bot_error = f'{type(e).__name__}: {e}'; return None
        if hasattr(b, 'open_requested'): b.open_requested.connect(self.open_main_window)
        if hasattr(b, 'exit_requested'): b.exit_requested.connect(self.quit_app)
        if hasattr(b, 'hidden'): b.hidden.connect(self._on_orb_hidden_by_user)
        self.bots[kind] = b; return b
    def _on_orb_hidden_by_user(self):
        self.show_companion = False
        self.settings.setValue('show_companion', 'false')
        self._sync_setting_switch('orb', False)
    def _bot_text(self):
        self.bot_btn.setText(f"{BOT_NAMES[self.bot_kind]}  ▾")
    def choose_bot(self):
        m = QMenu(self); m.setStyleSheet(MENU_CSS)
        for kind, name in BOT_NAMES.items(): m.addAction(('●   ' if kind == self.bot_kind else '      ') + name).setData(kind)
        a = m.exec(self.bot_btn.mapToGlobal(QPoint(0, self.bot_btn.height())))
        if a is not None: self.set_bot(a.data())
    def set_bot(self, kind):
        if kind not in BOT_NAMES or kind == self.bot_kind: return
        old = self.orb
        was_visible = bool(old.isVisible())
        centre = old.pos() + QPoint(old.width() // 2, old.height() // 2)
        new = self._make_bot(kind)
        if new is None:
            self.append_log(f'Could not load the {kind} bot: {self._bot_error}')
            return
        old.hide()
        self.orb, self.bot_kind = new, kind
        self.settings.setValue('bot_kind', kind)
        new.set_assistant_state(self.assistant_state)
        if was_visible:
            new.show_bot()
            if centre: new.move(centre - QPoint(new.width() // 2, new.height() // 2))
            if hasattr(new, 'ensure_on_screen'): new.ensure_on_screen()
        else:
            new.hide()
        self._sync_setting_switch('orb', was_visible)
        self._bot_text()

    def toggle_orb(self):
        on = not self.orb.isVisible()
        self.show_companion = on
        self.settings.setValue('show_companion', 'true' if on else 'false')
        if hasattr(self, 'companion_bridge') and self.companion_bridge:
            self.companion_bridge.show() if on else self.companion_bridge.hide()
        else:
            self.orb.show_bot() if on else self.orb.hide()
        self._sync_setting_switch('orb', on)

    # -- assistant backend: pc_assistant.py runs ONE Gemini Live session; voice and typed chat both talk to it
    MARK = '@@NOVA@@'
    def backend_running(self): return self.process.state() != QProcess.NotRunning
    def ensure_backend(self):
        """Start the single backend process if it is not running (supports both dev Python and packaged GlassNova.exe)."""
        if self.backend_running(): return True
        self._out_raw = self._err_raw = b''; self._stopping = self._fatal_shown = False; self.backend_state = 'connecting'
        self.process.setProgram(sys.executable)
        if getattr(sys, 'frozen', False):
            self.process.setArguments(['--backend'])
        else:
            self.process.setArguments(['-u', str(ROOT / 'pc_assistant.py')])
        try:
            from PySide6.QtCore import QProcessEnvironment
            env = QProcessEnvironment.systemEnvironment()
            env.insert('PYTHONIOENCODING', 'utf-8')
            env.insert('PYTHONUTF8', '1')
            env.insert('PYTHONUNBUFFERED', '1')
            env.insert('NOVA_AI_MODE', str(getattr(self, 'ai_mode', 'hybrid') or 'hybrid'))
            self.process.setProcessEnvironment(env)
        except Exception:
            pass
        self.process.start()
        self._refresh_status(); self.set_orb_state('thinking'); self.append_log('Starting assistant…')
        return True
    def send_cmd(self, **cmd):
        data = (json.dumps(cmd, ensure_ascii=False) + '\n').encode('utf-8')
        if self.process.state() == QProcess.Running: self.process.write(data)
        elif self.process.state() == QProcess.Starting: self._pending.append(data)        # sent as soon as the process is up
    def _backend_started(self):
        self.process.write((json.dumps({'cmd': 'voice_output', 'on': self.voice_output}) + '\n').encode('utf-8'))
        if getattr(self, 'ai_mode', 'hybrid') != 'hybrid':
            self.process.write((json.dumps({'cmd': 'set_ai_mode', 'mode': self.ai_mode}) + '\n').encode('utf-8'))
        if self.text_mode_active:
            self.process.write((json.dumps({'cmd': 'text_mode_sync', 'active': True}) + '\n').encode('utf-8'))
        self.process.write((json.dumps({
            'cmd': 'mic_sensitivity',
            'sensitivity': self.mic_sensitivity,
            'auto_nearest': self.mic_auto_nearest,
            'calibrate_now': False,
        }) + '\n').encode('utf-8'))
        for data in self._pending: self.process.write(data)
        self._pending.clear()
    def shutdown_backend(self):
        """Ask the backend to close its session, mic and speaker; force-stop it only if it does not exit."""
        if self.process.state() == QProcess.NotRunning: return
        self._stopping = True
        if self.process.state() == QProcess.Starting and not self.process.waitForStarted(2000): self.process.kill(); self.process.waitForFinished(1500); return
        self.process.write(b'{"cmd": "shutdown"}\n'); self.process.closeWriteChannel()
        if not self.process.waitForFinished(3500): self.process.kill(); self.process.waitForFinished(1500)

    def toggle_voice(self):                       # Start/Stop VOICE only: the Live session and typed chat stay alive
        if self.mic_on or self.mic_starting:
            self.mic_starting = False
            if self.backend_running():
                self.send_cmd(cmd='mic_stop')
            else:
                self.mic_on = False
                if self.wake_enabled and not self.text_mode_active and self.wake_listener:
                    self.wake_listener.resume()
                    self._update_wake_badge(paused=False)
            self._voice_btn_text()
            return
        # Manual Mic ON explicitly exits Text Mode
        if self.text_mode_active:
            self.text_mode_active = False
            self.settings.setValue('text_mode_active', 'false')
        if not self.ensure_backend(): return
        if self.wake_listener:
            self.wake_listener.pause()
            self._update_wake_badge(paused=True)
        self.mic_starting = True; self._voice_btn_text(); self.send_cmd(cmd='mic_start')
    def _voice_btn_text(self):
        txt = '■  Stop voice assistant' if (self.mic_on or self.mic_starting) else '▶  Start voice assistant'
        self.voice_btn.setText(txt)
        if hasattr(self, 'overview_voice_btn'): self.overview_voice_btn.setText(txt)
        self._sync_voice_control_ui()
    def _auto_start_backend(self):
        self.ensure_backend()
    def _refresh_status(self):
        if not self.backend_running(): s, b = '●  Assistant stopped', 'Ready when you are'
        elif self.backend_state == 'offline':
            s = '●  Offline Mode (voice on)' if self.mic_on else '●  Offline Mode (local commands)'
            b = 'Offline Local Mode — local voice & chat commands ready'
        elif self.backend_state == 'reconnecting': s, b = '●  Reconnecting…', 'Reconnecting to Gemini Live (offline commands active)…'
        elif self.backend_state != 'ready': s, b = '●  Connecting…', 'Connecting to Gemini Live…'
        elif self.mic_on: s, b = '●  Assistant running', 'Listening and ready'
        else: s, b = '●  Connected (voice off)', 'Connected — type a message or start voice'
        self.status_dot.setText(s); self.big_status.setText(b)
    def _read_stdout(self):
        self._out_raw += bytes(self.process.readAllStandardOutput().data())
        while b'\n' in self._out_raw:
            line, self._out_raw = self._out_raw.split(b'\n', 1); self._handle_line(line.decode('utf-8', 'replace').rstrip('\r'))
    def _read_stderr(self):
        self._err_raw += bytes(self.process.readAllStandardError().data())
        while b'\n' in self._err_raw:
            line, self._err_raw = self._err_raw.split(b'\n', 1); line = line.decode('utf-8', 'replace').rstrip('\r')
            if line.strip(): self._err_tail = (self._err_tail + [line])[-6:]; self.append_log(line)
    def _handle_line(self, line):
        if not line.strip(): return
        if line.startswith(self.MARK):
            try: ev = json.loads(line[len(self.MARK):])
            except ValueError: return self.append_log(line)
            if isinstance(ev, dict): return self._on_event(ev)
        self.append_log(line)
    def _on_event(self, ev):
        t, text = ev.get('t'), str(ev.get('text', ''))
        if t == 'user':
            self._chat_stream('voice', text)
            prev_buf = getattr(self, '_live_voice_buf', '')
            if (
                prev_buf
                and text
                and not prev_buf.endswith(' ')
                and not text.startswith(' ')
                and text[0] not in ("'", "’", ",", ".", "!", "?", ";", ":")
            ):
                self._live_voice_buf = prev_buf + ' ' + text
            else:
                self._live_voice_buf = prev_buf + text
            wf_dlg = getattr(self, '_active_wf_confirm_dlg', None)
            if wf_dlg is not None and wf_dlg.isVisible() and not getattr(self, '_active_perm_dialogs', None):
                decision = parse_voice_confirmation(self._live_voice_buf)
                if decision == 'cancel':
                    self._live_voice_buf = ''
                    wf_dlg._on_cancel()
                elif decision == 'approve':
                    self._live_voice_buf = ''
                    wf_dlg._on_approve()
            if hasattr(self, 'spotlight') and self.spotlight is not None and self.spotlight.isVisible():
                self.spotlight.append_voice_prompt_chunk(text)
        elif t == 'model':
            self._awaiting_reply = False; self._chat_stream('model', text)
            if hasattr(self, 'spotlight') and self.spotlight is not None and (self.spotlight.isVisible() or getattr(self, '_spotlight_turn_active', False)):
                self.spotlight.append_reply_chunk(text)
        elif t == 'turn_end':
            spoken_line = str(getattr(self, '_live_voice_buf', '') or '').strip()
            self._live_voice_buf = ''
            if spoken_line:
                if hasattr(self, 'lecture_session') and self.lecture_session.active:
                    self.lecture_session.add_chunk(spoken_line)
                ws_cmd = match_workspace_voice_command(spoken_line)
                if ws_cmd is not None:
                    act, target = ws_cmd
                    if act == 'activate':
                        self.activate_workspace_mode(target)
                    else:
                        self.stop_workspace_focus()
                else:
                    self.handle_nova_ui_voice_command(spoken_line, silent_chat=True)
            self._awaiting_reply = False; self._chat_close('voice'); self._chat_close('model'); self._chat_dirty()
            self._save_chat_history()
            self._spotlight_turn_active = False
            if hasattr(self, 'spotlight') and self.spotlight is not None:
                self.spotlight.finish_reply()
        elif t == 'state': self.set_orb_state(str(ev.get('v', 'idle')))
        elif t == 'status':
            self.backend_state = str(ev.get('v', '')); self._refresh_status()
            if self.backend_state == 'ready': self.append_log('Connected to Gemini Live.')
        elif t == 'mic':
            v = ev.get('v'); self.mic_on = v == 'on'; self.mic_starting = v == 'starting'
            if hasattr(self, 'voice_state'):
                self.voice_state.set_mic_listening(self.mic_on or self.mic_starting)
            if v == 'error': self._chat_error(text or 'The microphone could not be started.')
            self._voice_btn_text(); self._refresh_status(); self._sync_voice_control_ui()
            if not self.mic_on and not self.mic_starting:
                if self.text_mode_active:
                    if self.wake_listener:
                        self.wake_listener.pause()
                    self._update_wake_badge(paused=True)
                elif self.wake_enabled and self.wake_listener and not getattr(self, '_enrolling_owner_voice', False):
                    self.wake_listener.resume()
                    self._update_wake_badge(paused=False)
        elif t == 'voice_state':
            if 'text_mode_locked' in ev:
                self.text_mode_active = bool(ev['text_mode_locked'])
                self.settings.setValue('text_mode_active', 'true' if self.text_mode_active else 'false')
                if self.text_mode_active:
                    self.voice_state.enter_text_mode()
                    if self.wake_listener:
                        self.wake_listener.pause()
                    self._update_wake_badge(paused=True)
            if 'spoken_replies' in ev:
                self.voice_output = bool(ev['spoken_replies'])
                self.settings.setValue('voice_output', 'true' if self.voice_output else 'false')
                self.voice_state.set_spoken_replies(self.voice_output)
            if 'mic_listening' in ev:
                self.voice_state.set_mic_listening(bool(ev['mic_listening']))
            if 'ai_mode' in ev or 'ai_provider' in ev:
                self.ai_mode = str(ev.get('ai_mode', self.ai_mode))
                self.ai_provider = str(ev.get('ai_provider', self.ai_provider))
                self.voice_state.set_ai_backend(self.ai_mode, self.ai_provider)
                try:
                    import screen_agent
                    screen_agent.set_offline_mode(self.ai_mode == 'offline')
                except Exception:
                    pass
            self._voice_out_text()
            self._sync_voice_control_ui()
        elif t == 'mic_level':
            rms = float(ev.get('rms', 0.0) or 0.0)
            gate = float(ev.get('gate', 120.0) or 120.0)
            act = bool(ev.get('active', False))
            sens = ev.get('sensitivity')
            auto_n = ev.get('auto_nearest')
            if sens is not None and auto_n is not None and (int(sens) != self.mic_sensitivity or bool(auto_n) != self.mic_auto_nearest):
                self.mic_sensitivity = max(0, min(100, int(sens)))
                self.mic_auto_nearest = bool(auto_n)
                self.settings.setValue('mic_sensitivity', self.mic_sensitivity)
                self.settings.setValue('mic_auto_nearest', 'true' if self.mic_auto_nearest else 'false')
                for w in self._mic_sens_widgets:
                    w.sync_state(self.mic_sensitivity, self.mic_auto_nearest)
            for w in self._mic_sens_widgets:
                w.push_audio_level(rms, gate, act)
        elif t == 'mic_sensitivity':
            sens = int(ev.get('sensitivity', self.mic_sensitivity))
            auto_n = bool(ev.get('auto_nearest', self.mic_auto_nearest))
            self.mic_sensitivity = max(0, min(100, sens))
            self.mic_auto_nearest = auto_n
            self.settings.setValue('mic_sensitivity', self.mic_sensitivity)
            self.settings.setValue('mic_auto_nearest', 'true' if self.mic_auto_nearest else 'false')
            for w in self._mic_sens_widgets:
                w.sync_state(self.mic_sensitivity, self.mic_auto_nearest)
        elif t == 'indicator':
            kind = ev.get('kind')
            active = bool(ev.get('active', False))
            if kind == 'screen': self.screen_badge.setVisible(active)
            elif kind == 'control': self.control_badge.setVisible(active)
            elif kind == 'gesture': self._update_gesture_ui(active=active)
        elif t == 'gesture':
            st = str(ev.get('status', 'stopped'))
            self._update_gesture_ui(status=st)
        elif t == 'ui_cmd':
            act = ev.get('action')
            if act in ('close', 'exit', 'quit'):
                QTimer.singleShot(100, self.quit_app)
            elif act == 'minimize':
                self.showMinimized()
            elif act == 'toggle_floating_bot':
                self.toggle_orb()
            elif act == 'show_floating_bot':
                if hasattr(self, 'orb') and self.orb and not self.orb.isVisible():
                    self.toggle_orb()
            elif act == 'hide_floating_bot':
                if hasattr(self, 'orb') and self.orb and self.orb.isVisible():
                    self.toggle_orb()
            elif act == 'switch_bot':
                target_bot = str(ev.get('bot', '')).strip()
                if target_bot in BOT_NAMES:
                    self.set_bot(target_bot)
        elif t == 'perm_sync':
            active = ev.get('active', {})
            for k, v in active.items():
                if v:
                    PermissionManager().grant_session(k)
                else:
                    PermissionManager().revoke(k)
            self._refresh_perms_ui()
        elif t == 'perm_notification':
            cat = ev.get('category', '')
            desc = ev.get('desc', '')
            dec = str(ev.get('decision', '') or '').strip().lower()
            tag = "Voice Permission Denied" if dec == "deny" else "Voice Permission"
            self.append_log(f"[{tag}] {cat}: {desc}")
            self._refresh_perms_ui()
        elif t == 'perm_voice_resolved':
            req_id = ev.get('id')
            decision = ev.get('decision', 'allow_session')
            cat = ev.get('category', '')
            if decision in ('session', 'allow_session') and cat:
                PermissionManager().grant_session(cat)
            dlg = self._active_perm_dialogs.get(req_id)
            if dlg is not None:
                dlg._choose(decision)
            self._refresh_perms_ui()
        elif t == 'perm_timeout':
            req_id = ev.get('id')
            dlg = self._active_perm_dialogs.get(req_id)
            if dlg is not None:
                dlg._choose('deny')
        elif t == 'perm_request':
            req_id = ev.get('id')
            cat = ev.get('category', '')
            details = ev.get('desc') or ev.get('details') or ''
            if isinstance(details, dict):
                details = ', '.join(f"{k}: {v}" for k, v in details.items())
            def _run_perm_dialog(r=req_id, c=cat, d=str(details)):
                decision = self._prompt_permission(r, c, d)
                self.send_cmd(cmd='perm_response', id=r, decision=decision)
            QTimer.singleShot(0, _run_perm_dialog)
        elif t == 'tool':
            self._chat_close('voice')
            t_name = ev.get('name')
            self.append_log(f"[tool] {t_name}: {ev.get('result')}")
            if t_name in ('task_control', 'memory_control') and hasattr(self, 'tasks_view'):
                self._refresh_tasks_and_memory()
            if t_name == 'workflow_control':
                self._ui_refresh_workflows()
        elif t == 'point_at_screen':
            q = str(ev.get('question', '') or 'What is this region on my screen and how do I use it?')
            QTimer.singleShot(0, lambda q=q: self.start_screen_pointing_ui(question=q))
        elif t == 'walkthrough_state':
            self._on_walkthrough_state_event(ev)
        elif t == 'workflow_state':
            self._on_workflow_state_event(ev)
        elif t == 'workflow_step_request':
            QTimer.singleShot(0, lambda e=dict(ev): self._on_workflow_step_request(e))
        elif t == 'workflow_step_closed':
            rid = ev.get('id')
            dlg = getattr(self, '_active_wf_confirm_dlg', None)
            if dlg is not None and (rid is None or rid == getattr(self, '_active_wf_confirm_id', None)):
                try:
                    dlg.reject()
                except Exception:
                    pass
        elif t == 'workflow_replay_status':
            st = ev.get('status')
            wf_name = ev.get('name', 'Workflow')
            if st == 'started':
                self.append_log(f"[Workflow Replay] Started '{wf_name}' ({ev.get('total', 0)} steps).")
            elif st == 'finished':
                outcome = ev.get('outcome', {})
                self.append_log(f"[Workflow Replay] Finished '{wf_name}': {outcome}")
                self._ui_refresh_workflows()
        elif t == 'skycore_state':
            self._on_skycore_state_event(ev)
        elif t == 'skycore_overlay':
            self._on_skycore_overlay_event(ev)
        elif t == 'skycore_providers':
            self._on_skycore_providers_event(ev)
        elif t == 'skycore_mcp_status':
            self._on_skycore_mcp_status_event(ev)
        elif t == 'owner_voice_lock_status':
            self._sync_owner_voice_lock_ui(ev)
        elif t == 'log': self.append_log(text)
        elif t == 'error':
            self.append_log(text); self._chat_error(text)
            if hasattr(self, 'spotlight') and self.spotlight is not None and (self.spotlight.isVisible() or getattr(self, '_spotlight_turn_active', False)):
                self.spotlight.show_error(text)
            self._spotlight_turn_active = False
        elif t == 'fatal':
            self.append_log(text); self._fatal_shown = True; self._chat_error(text)
            if hasattr(self, 'spotlight') and self.spotlight is not None and (self.spotlight.isVisible() or getattr(self, '_spotlight_turn_active', False)):
                self.spotlight.show_error(text)
            self._spotlight_turn_active = False
    def _ensure_skycore_visuals(self):
        """Lazily create the native PySide6 SkyCore annotation overlay and floating working pill."""
        if getattr(self, '_skycore_overlay', None) is None:
            try:
                from nova.skycore.ui_overlay import SkyCoreAnnotationOverlay
                self._skycore_overlay = SkyCoreAnnotationOverlay()
            except Exception:
                self._skycore_overlay = None
        if getattr(self, '_skycore_pill', None) is None:
            try:
                from nova.skycore.ui_pill import SkyCoreWorkingPill
                pill = SkyCoreWorkingPill()
                pill.pause_requested.connect(lambda: self.skycore_pause('Paused from Floating Pill.'))
                pill.resume_requested.connect(lambda instr: self.skycore_resume(instr))
                pill.steer_requested.connect(lambda instr: self.skycore_steer(instr))
                pill.abort_requested.connect(lambda: self.skycore_abort('Stopped from Floating Pill.'))
                self._skycore_pill = pill
            except Exception:
                self._skycore_pill = None

    def _close_skycore_visuals(self):
        if getattr(self, '_skycore_overlay', None) is not None:
            try:
                self._skycore_overlay.clear_and_hide()
                self._skycore_overlay.close()
            except Exception:
                pass
        if getattr(self, '_skycore_pill', None) is not None:
            try:
                if getattr(self._skycore_pill, '_hide_timer', None) is not None:
                    self._skycore_pill._hide_timer.stop()
                self._skycore_pill.hide()
                self._skycore_pill.close()
            except Exception:
                pass

    def _on_skycore_overlay_event(self, ev: dict):
        """Handle @@NOVA@@ skycore_overlay IPC updates for Set-of-Mark highlights."""
        if getattr(self, '_quitting', False):
            return
        self._ensure_skycore_visuals()
        if getattr(self, '_skycore_overlay', None) is not None:
            try:
                self._skycore_overlay.handle_overlay_event(ev)
            except Exception:
                pass

    def _on_skycore_state_event(self, ev: dict):
        """Handle @@NOVA@@ skycore_state IPC updates from pc_assistant.py."""
        if getattr(self, '_quitting', False):
            return
        self._skycore_state = dict(ev)
        st = str(ev.get('state') or 'IDLE').upper()
        msg = str(ev.get('last_message') or '').strip()
        if st in ('PLANNING', 'OBSERVING', 'VERIFYING'):
            self.set_orb_state('thinking')
        elif st == 'ACTING':
            self.set_orb_state('executing')
        elif st == 'PAUSED':
            self.set_orb_state('paused')
        elif st in ('COMPLETED', 'ABORTED', 'IDLE'):
            self.set_orb_state('listening' if self.mic_on else 'idle')
        if st != 'IDLE' or getattr(self, '_skycore_pill', None) is not None or getattr(self, '_skycore_overlay', None) is not None:
            self._ensure_skycore_visuals()
            if getattr(self, '_skycore_overlay', None) is not None:
                try:
                    self._skycore_overlay.handle_skycore_state(ev)
                except Exception:
                    pass
            if getattr(self, '_skycore_pill', None) is not None:
                try:
                    self._skycore_pill.update_state(ev)
                except Exception:
                    pass
        if msg:
            self.append_log(f"[SkyCore • {st}] {msg}")
        # H6: Use explicit skycore_active flag when present so ABORTED/COMPLETED don't leave Ultra Mode stuck ON
        is_ultra_on = (
            bool(ev['skycore_active'])
            if 'skycore_active' in ev
            else (st not in ('IDLE', 'COMPLETED', 'ABORTED'))
        )
        self._sync_ultra_mode_button(is_ultra_on)

    def _sync_ultra_mode_button(self, active: bool):
        btn = getattr(self, 'chat_ultra_btn', None)
        if btn is not None:
            btn.setText('⚡  Ultra Mode: ON' if active else '⚡  Ultra Mode: OFF')

    def _refresh_skycore_settings(self):
        if self.ensure_backend():
            self.send_cmd(cmd='skycore_providers')
            self.send_cmd(cmd='skycore_mcp_status')

    def _save_skycore_provider_setting(self):
        combo = getattr(self, 'skycore_provider_combo', None)
        if combo is None:
            return
        prov_id = str(combo.currentData() or 'gemini').strip()
        if self.ensure_backend():
            self.send_cmd(cmd='skycore_provider_config', default_provider=prov_id)
            self.append_log(f'[SkyCore] Default AI provider set to {prov_id}.')

    def _on_skycore_mcp_toggled(self, checked: bool):
        if getattr(self, '_syncing_skycore_mcp_ui', False):
            return
        if self.ensure_backend():
            self.send_cmd(cmd='skycore_mcp_config', enabled=bool(checked))

    def _on_skycore_providers_event(self, ev: dict):
        default_p = str(ev.get('default_provider') or 'gemini').strip()
        mode = str(ev.get('mode') or 'hybrid').strip()
        providers = ev.get('providers') or []
        combo = getattr(self, 'skycore_provider_combo', None)
        if combo is not None:
            idx = combo.findData(default_p)
            if idx >= 0:
                combo.setCurrentIndex(idx)
        lbl = getattr(self, 'skycore_settings_status_lbl', None)
        if lbl is not None:
            names = [str(p.get('provider_id') or '') for p in providers if isinstance(p, dict)]
            lbl.setText(
                f"Mode: {mode.capitalize()} • Default: {default_p} • Registered: {', '.join(names) or 'none'} "
                f"• Shortcut: Ctrl + Shift + U"
            )

    def _on_skycore_mcp_status_event(self, ev: dict):
        enabled = bool(ev.get('enabled', False))
        exposed = list(ev.get('exposed_tools') or [])
        chk = getattr(self, 'skycore_mcp_toggle', None)
        if chk is not None:
            self._syncing_skycore_mcp_ui = True
            try:
                chk.setChecked(enabled)
            finally:
                self._syncing_skycore_mcp_ui = False
        lbl = getattr(self, 'skycore_mcp_tools_lbl', None)
        if lbl is not None:
            state_txt = 'Enabled (local stdio)' if enabled else 'Disabled (default)'
            tools_txt = ', '.join(exposed) if exposed else 'none'
            lbl.setText(f'MCP Status: {state_txt} • Exposed tools ({len(exposed)}): {tools_txt}')

    # -- Settings -> Voice -> Owner Voice Lock helpers
    def _sync_owner_voice_lock_ui(self, status: dict | None = None):
        try:
            from nova.audio.owner_voice_lock import get_owner_voice_lock
            ovl = get_owner_voice_lock()
            if status is None:
                ovl.reload_from_disk()
                st = ovl.get_status()
            else:
                st = dict(status)
        except Exception:
            st = {'enabled': False, 'enrolled': False, 'threshold_mode': 'balanced', 'num_samples': 0, 'model_ready': False}

        enrolled = bool(st.get('enrolled', False))
        enabled = bool(st.get('enabled', False)) and enrolled
        mode = str(st.get('threshold_mode') or 'balanced').lower()
        n_samp = int(st.get('num_samples') or 0)
        model_ok = bool(st.get('model_ready', False))

        self._syncing_ovl_ui = True
        try:
            chk = getattr(self, 'ovl_toggle', None)
            if chk is not None:
                chk.setChecked(enabled)
            combo = getattr(self, 'ovl_threshold_combo', None)
            if combo is not None:
                idx = combo.findData(mode)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            lbl = getattr(self, 'ovl_status_lbl', None)
            if lbl is not None:
                if enrolled:
                    lock_txt = 'ON' if enabled else 'OFF'
                    lbl.setText(f'Status: Enrolled ({n_samp} samples) • Lock: {lock_txt}')
                else:
                    mdl_note = '' if model_ok else ' (model missing)'
                    lbl.setText(f'Status: Not Enrolled{mdl_note}')
            re_btn = getattr(self, 'ovl_reenroll_btn', None)
            if re_btn is not None:
                re_btn.setEnabled(enrolled)
            del_btn = getattr(self, 'ovl_delete_btn', None)
            if del_btn is not None:
                del_btn.setEnabled(enrolled)
        finally:
            self._syncing_ovl_ui = False

    def _on_owner_voice_lock_toggled(self, checked: bool):
        if getattr(self, '_syncing_ovl_ui', False):
            return
        from nova.audio.owner_voice_lock import get_owner_voice_lock
        ovl = get_owner_voice_lock()
        ovl.reload_from_disk()
        if checked and not ovl.is_enrolled:
            self._sync_owner_voice_lock_ui()
            ans = QMessageBox.question(
                self,
                'Voice Enrollment Required',
                'No owner voice profile is enrolled yet.\n\nWould you like to enroll your voice now?',
                QMessageBox.Yes | QMessageBox.No,
            )
            if ans == QMessageBox.Yes:
                self._open_owner_voice_enrollment(reenroll=False)
            return
        ok, msg = ovl.set_enabled(bool(checked))
        self.append_log(f'[Owner Voice Lock] {msg}')
        if self.backend_running():
            # ui.py already persisted the profile; ask backend to reload from disk (avoids dual-process concurrent writes)
            self.send_cmd(cmd='owner_voice_lock_status')
        self._sync_owner_voice_lock_ui()

    def _on_owner_voice_threshold_changed(self):
        if getattr(self, '_syncing_ovl_ui', False):
            return
        combo = getattr(self, 'ovl_threshold_combo', None)
        if combo is None:
            return
        mode = str(combo.currentData() or 'balanced').strip().lower()
        from nova.audio.owner_voice_lock import get_owner_voice_lock
        ovl = get_owner_voice_lock()
        _ok, msg = ovl.set_threshold_mode(mode)
        self.append_log(f'[Owner Voice Lock] {msg}')
        if self.backend_running():
            self.send_cmd(cmd='owner_voice_lock_status')
        self._sync_owner_voice_lock_ui()

    def _delete_owner_voice_profile(self):
        ans = QMessageBox.question(
            self,
            'Delete Owner Voice Profile',
            'Delete your stored owner voice profile and turn Owner Voice Lock OFF?',
            QMessageBox.Yes | QMessageBox.No,
        )
        if ans != QMessageBox.Yes:
            return
        from nova.audio.owner_voice_lock import get_owner_voice_lock
        ovl = get_owner_voice_lock()
        _ok, msg = ovl.delete_profile()
        self.append_log(f'[Owner Voice Lock] {msg}')
        if self.backend_running():
            self.send_cmd(cmd='owner_voice_lock_status')
        self._sync_owner_voice_lock_ui()

    def _open_owner_voice_enrollment(self, reenroll: bool = False):
        """Guided 4-phrase local voice enrollment dialog (pauses wake-word/backend mic while recording)."""
        from nova.audio.owner_voice_lock import ENROLLMENT_PHRASES, DEFAULT_SAMPLE_RATE, get_owner_voice_lock
        ovl = get_owner_voice_lock()
        if not ovl.is_model_ready():
            QMessageBox.warning(
                self,
                'Speaker Model Unavailable',
                'The local ECAPA-TDNN ONNX speaker model was not found in assets/models/.',
            )
            return

        was_wake_active = bool(self.wake_enabled and getattr(self, 'wake_listener', None) is not None)
        was_mic_on = bool(getattr(self, 'mic_on', False))
        self._enrolling_owner_voice = True
        if was_wake_active and self.wake_listener:
            self.wake_listener.pause()
        if was_mic_on and self.backend_running():
            self.send_cmd(cmd='mic_stop')

        dlg = QDialog(self)
        dlg.setWindowTitle('Re-enroll Owner Voice' if reenroll else 'Enroll Owner Voice')
        dlg.setMinimumWidth(460)
        lay = QVBoxLayout(dlg); lay.setSpacing(12)
        intro = QLabel(
            'Read each phrase clearly in your normal speaking voice (about 2.5 seconds per phrase).\n'
            'Your voiceprint is computed locally on CPU and stored encrypted on this PC.'
        )
        intro.setWordWrap(True)
        lay.addWidget(intro)

        step_lbl = QLabel(f'Phrase 1 of {len(ENROLLMENT_PHRASES)}:')
        step_lbl.setStyleSheet('font-weight:700;')
        lay.addWidget(step_lbl)

        phrase_lbl = QLabel(f'"{ENROLLMENT_PHRASES[0]}"')
        phrase_lbl.setWordWrap(True)
        phrase_lbl.setStyleSheet('font-size:12pt;padding:10px;border:1px solid rgba(140,170,210,90);border-radius:8px;')
        lay.addWidget(phrase_lbl)

        status_lbl = QLabel('Click Record Phrase when ready.')
        status_lbl.setObjectName('muted')
        lay.addWidget(status_lbl)

        btn_row = QHBoxLayout()
        rec_btn = QPushButton('🎙  Record Phrase (2.8s)')
        cancel_btn = QPushButton('Cancel')
        btn_row.addWidget(rec_btn)
        btn_row.addWidget(cancel_btn)
        lay.addLayout(btn_row)

        samples: list[bytes] = []
        state_box = {'idx': 0, 'recording': False, 'closed': False}

        def _do_record():
            if state_box['recording'] or state_box['closed']:
                return
            state_box['recording'] = True
            rec_btn.setEnabled(False)
            idx = state_box['idx']
            status_lbl.setText('Recording... please read the phrase aloud now.')

            def _worker():
                try:
                    import sounddevice as sd
                    if idx == 0 and was_mic_on:
                        time.sleep(0.22)
                    n_frames = int(DEFAULT_SAMPLE_RATE * 2.8)
                    audio = sd.rec(n_frames, samplerate=DEFAULT_SAMPLE_RATE, channels=1, dtype='int16')
                    sd.wait()
                    pcm_bytes = bytes(audio.tobytes())
                    if state_box['closed']:
                        return
                    samples.append(pcm_bytes)
                    nxt = idx + 1
                    if nxt < len(ENROLLMENT_PHRASES):
                        def _on_next():
                            if state_box['closed']:
                                return
                            state_box['idx'] = nxt
                            step_lbl.setText(f'Phrase {nxt + 1} of {len(ENROLLMENT_PHRASES)}:')
                            phrase_lbl.setText(f'"{ENROLLMENT_PHRASES[nxt]}"')
                            status_lbl.setText(f'Phrase {idx + 1} captured! Click Record Phrase for the next one.')
                            rec_btn.setEnabled(True)
                            state_box['recording'] = False
                        QTimer.singleShot(0, _on_next)
                    else:
                        QTimer.singleShot(0, lambda: (not state_box['closed']) and status_lbl.setText('Generating local speaker embedding...'))
                        res = ovl.enroll_samples(list(samples), sample_rate=DEFAULT_SAMPLE_RATE)
                        def _on_done():
                            state_box['recording'] = False
                            if state_box['closed']:
                                return
                            if res.ok:
                                QMessageBox.information(dlg, 'Enrollment Complete', res.message)
                                dlg.accept()
                            else:
                                samples.clear()
                                state_box['idx'] = 0
                                step_lbl.setText(f'Phrase 1 of {len(ENROLLMENT_PHRASES)}:')
                                phrase_lbl.setText(f'"{ENROLLMENT_PHRASES[0]}"')
                                status_lbl.setText(f'Enrollment retry needed: {res.message}')
                                rec_btn.setEnabled(True)
                        QTimer.singleShot(0, _on_done)
                except Exception as exc:
                    err_msg = str(exc)
                    def _on_err():
                        state_box['recording'] = False
                        if state_box['closed']:
                            return
                        status_lbl.setText(f'Recording failed: {err_msg}')
                        rec_btn.setEnabled(True)
                    QTimer.singleShot(0, _on_err)

            threading.Thread(target=_worker, daemon=True, name='nova-ovl-enroll').start()

        rec_btn.clicked.connect(_do_record)
        cancel_btn.clicked.connect(dlg.reject)
        try:
            accepted = dlg.exec() == QDialog.Accepted
        finally:
            state_box['closed'] = True
            self._enrolling_owner_voice = False
            if was_mic_on and self.backend_running():
                self.send_cmd(cmd='mic_start')
            elif was_wake_active and self.wake_listener and not getattr(self, 'text_mode_active', False):
                self.wake_listener.resume()

        if accepted:
            if self.backend_running():
                self.send_cmd(cmd='owner_voice_lock_status')
            self._sync_owner_voice_lock_ui()

    def toggle_skycore_ultra_mode(self):
        """One-click toggle between Basic Nova and SkyCore Ultra Mode."""
        sc_ev = getattr(self, '_skycore_state', {}) or {}
        st = str(sc_ev.get('state') or 'IDLE').upper()
        is_ultra_on = (
            bool(sc_ev['skycore_active'])
            if 'skycore_active' in sc_ev
            else (st not in ('IDLE', 'COMPLETED', 'ABORTED'))
        )
        want_on = not is_ultra_on
        if self.ensure_backend():
            self.send_cmd(cmd='skycore_toggle_mode', active=want_on)

    def skycore_start(self, goal: str, actions: list | None = None, max_steps: int = 15):
        if self.ensure_backend():
            act_list = list(actions or [])
            self.send_cmd(
                cmd='skycore_start',
                goal=str(goal or ''),
                actions=act_list,
                max_steps=int(max_steps),
                use_model_planner=not bool(act_list),
            )

    def skycore_pause(self, reason: str = 'Paused by user.'):
        if self.backend_running():
            self.send_cmd(cmd='skycore_pause', reason=str(reason or ''))

    def skycore_resume(self, instruction: str = ''):
        if self.backend_running():
            self.send_cmd(cmd='skycore_resume', instruction=str(instruction or ''))

    def skycore_steer(self, instruction: str):
        if self.backend_running() and str(instruction or '').strip():
            self.send_cmd(cmd='skycore_steer', instruction=str(instruction).strip())

    def skycore_abort(self, reason: str = 'Aborted by user.'):
        if self.backend_running():
            self.send_cmd(cmd='skycore_abort', reason=str(reason or ''))

    def append_log(self, text): self.activity.append(text.rstrip()); self.log.append(text.rstrip())
    def _backend_error(self, err):
        if err == QProcess.FailedToStart:
            self._chat_error('The assistant process could not be started. Check that Python and the packages from requirements.txt are installed.')
            self.backend_finished(1)
    def backend_finished(self, code=0, *_):
        self._read_stdout(); self._read_stderr()
        if self._out_raw.strip(): self._handle_line(self._out_raw.decode('utf-8', 'replace').strip()); self._out_raw = b''
        crashed = not self._stopping and not self._fatal_shown and code not in (0, None)
        self.backend_state, self.mic_on, self.mic_starting, self._awaiting_reply = 'stopped', False, False, False; self._pending.clear()
        self._skycore_state = {'state': 'IDLE', 'active': False}
        self._sync_ultra_mode_button(False)
        if getattr(self, '_skycore_overlay', None) is not None:
            try:
                self._skycore_overlay.clear_and_hide()
            except Exception:
                pass
        if getattr(self, '_skycore_pill', None) is not None:
            try:
                if hasattr(self._skycore_pill, '_hide_timer'):
                    self._skycore_pill._hide_timer.stop()
                self._skycore_pill.update_state(self._skycore_state)
            except Exception:
                pass
        if getattr(self, '_active_wf_confirm_dlg', None) is not None:
            try:
                self._active_wf_confirm_dlg.reject()
            except Exception:
                pass
        for dlg in list(getattr(self, '_active_perm_dialogs', {}).values()):
            try:
                dlg.reject()
            except Exception:
                pass
        self._voice_btn_text(); self._refresh_status(); self.set_orb_state('idle'); self.append_log('Assistant stopped.')
        if not getattr(self, '_quitting', False) and not getattr(self, '_stopping', False) and self.wake_enabled and not getattr(self, 'text_mode_active', False) and getattr(self, 'wake_listener', None) is not None:
            try:
                self.wake_listener.resume()
            except Exception:
                pass
            if hasattr(self, '_update_wake_badge'):
                self._update_wake_badge(paused=False)
        self._spotlight_turn_active = False
        if hasattr(self, 'spotlight') and self.spotlight is not None:
            if crashed:
                self.spotlight.show_error(f'Assistant stopped unexpectedly (exit code {code}).')
            else:
                self.spotlight.finish_reply()
        if crashed: self._chat_error(f'The assistant stopped unexpectedly (exit code {code}). Your next message will start it again. See Settings → logs for details.')
        else: self._chat_dirty()

    # -- shared transcript (voice transcripts, typed messages and replies all live here, so nothing is shown twice)
    def _chat_stream(self, role, text):
        self._chat_close('model' if role == 'voice' else 'voice')
        last = self.chat_entries[-1] if self.chat_entries else None
        if last and last['role'] == role and last['open']: last['text'] += text
        else: self.chat_entries.append({'role': role, 'text': text, 'open': True}); del self.chat_entries[:-300]
        self._chat_dirty()
    def _chat_close(self, role):
        if self.chat_entries and self.chat_entries[-1]['role'] == role: self.chat_entries[-1]['open'] = False
    def _chat_error(self, text):
        self._awaiting_reply = False; self._chat_close('model'); self._chat_close('voice')
        self.chat_entries.append({'role': 'error', 'text': text, 'open': False}); del self.chat_entries[:-300]; self._chat_dirty()
        self._save_chat_history()
    def _chat_dirty(self):
        if not self._chat_timer.isActive(): self._chat_timer.start(40)
    def _save_chat_history(self):
        if hasattr(self, 'chat_history') and self.chat_history is not None:
            self.chat_history.update_active_entries(self.chat_entries, persist=True)
            self._refresh_chat_history_combo()
    def _refresh_chat_history_combo(self):
        if not hasattr(self, 'chat_history_combo') or self.chat_history_combo is None:
            return
        q = getattr(self, '_chat_search_query', '')
        sessions = self.chat_history.search_sessions(q)
        active_id = self.chat_history.active_session_id
        self.chat_history_combo.blockSignals(True)
        try:
            self.chat_history_combo.clear()
            sel_idx = 0
            for idx, s in enumerate(sessions):
                count = len(s.get('messages', []))
                title = s.get('title') or 'New Chat'
                label = f"💬 {title} ({count})" if count else f"💬 {title}"
                self.chat_history_combo.addItem(label, s['id'])
                if s['id'] == active_id:
                    sel_idx = idx
            if self.chat_history_combo.count() > 0:
                self.chat_history_combo.setCurrentIndex(sel_idx)
        finally:
            self.chat_history_combo.blockSignals(False)
    def _on_chat_history_selected(self, idx: int):
        if idx < 0 or not hasattr(self, 'chat_history_combo'):
            return
        sid = self.chat_history_combo.itemData(idx)
        if not sid or sid == self.chat_history.active_session_id:
            return
        self.chat_history.update_active_entries(self.chat_entries, persist=True)
        self.chat_entries = self.chat_history.select_session(str(sid), persist=True)
        self._clear_pending_attachment()
        self._awaiting_reply = False
        self._render_chat()
    def _on_chat_search_changed(self, text: str):
        self._chat_search_query = str(text or '').strip()
        self._refresh_chat_history_combo()
        self._render_chat()
    def _ui_new_chat(self):
        self.chat_history.update_active_entries(self.chat_entries, persist=True)
        self.chat_history.create_session(persist=True)
        self.chat_entries = []
        self._awaiting_reply = False
        if hasattr(self, 'chat_search_input') and self.chat_search_input is not None:
            self.chat_search_input.clear()
        self._refresh_chat_history_combo()
        self._render_chat()
        if self.backend_running():
            self.send_cmd(cmd='clear_context')
        if hasattr(self, 'chat_input') and self.chat_input is not None:
            self.chat_input.setFocus()
    def _ui_clear_chat_history(self):
        ans = QMessageBox.question(
            self,
            'Clear Chat History',
            'Clear ALL saved conversations?\n\n• Yes — delete all saved chat history\n• No — clear only the current chat',
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if ans == QMessageBox.Cancel:
            return
        if ans == QMessageBox.Yes:
            self.chat_history.clear_all(persist=True)
        else:
            self.chat_history.clear_active_session(persist=True)
        self.chat_entries = []
        self._awaiting_reply = False
        self._refresh_chat_history_combo()
        self._render_chat()
        if self.backend_running():
            self.send_cmd(cmd='clear_context')
    def _render_chat(self):
        out = []
        q = getattr(self, '_chat_search_query', '').lower()
        th = get_theme(getattr(self, 'theme_key', 'cyan'))
        u_bg = th['user_bubble_bg']
        b_bg = th['bot_bubble_bg']
        b_txt = th['bubble_txt']
        acc = th['acc']
        for e in self.chat_entries:
            raw_txt = e['text'].strip()
            if not raw_txt:
                continue
            if q and q not in raw_txt.lower():
                continue
            txt = html.escape(raw_txt).replace('\n', '<br>')
            r = e['role']
            if r == 'error':
                out.append(
                    f'<table width="100%" cellspacing="0" cellpadding="0" style="margin:0 0 8px 0">'
                    f'<tr><td style="background:#3a121e;color:#ff9aa8;padding:8px 12px;border-radius:10px">{txt}</td></tr></table>'
                )
            elif r in ('you', 'voice'):
                lbl = 'You (voice):' if r == 'voice' else 'You:'
                out.append(
                    f'<table width="100%" cellspacing="0" cellpadding="0" style="margin:0 0 8px 0">'
                    f'<tr><td width="18%"></td>'
                    f'<td style="background:{u_bg};color:{b_txt};padding:9px 13px;border-radius:12px">'
                    f'<b style="color:{acc}">{lbl}</b> {txt}</td></tr></table>'
                )
            else:
                out.append(
                    f'<table width="100%" cellspacing="0" cellpadding="0" style="margin:0 0 8px 0">'
                    f'<tr><td style="background:{b_bg};color:{b_txt};padding:9px 13px;border-radius:12px">'
                    f'<b style="color:{acc}">✦ {APP_NAME}:</b> {txt}</td><td width="14%"></td></tr></table>'
                )
        if q and not out:
            out.append(f'<p style="color:{th["muted"]}"><i>No messages in this chat matching "{html.escape(q)}".</i></p>')
        if self._awaiting_reply:
            out.append(
                f'<table width="100%" cellspacing="0" cellpadding="0" style="margin:0 0 8px 0">'
                f'<tr><td style="background:{b_bg};color:{th["muted"]};padding:8px 12px;border-radius:12px">'
                f'<i>{APP_NAME} is thinking…</i></td><td width="30%"></td></tr></table>'
            )
        self.chatlog.setHtml(''.join(out))
        bar = self.chatlog.verticalScrollBar(); bar.setValue(bar.maximum())

    # -- typed chat: sent into the SAME live session the microphone uses
    def send_text_message(self, msg: str, from_spotlight: bool = False):
        msg = str(msg or '').strip()
        if not msg:
            if from_spotlight:
                self._spotlight_turn_active = False
            return False
        if hasattr(self, 'lecture_session') and self.lecture_session.active:
            self.lecture_session.add_chunk(msg)
        ws_cmd = match_workspace_voice_command(msg)
        if ws_cmd is not None:
            act, target = ws_cmd
            if act == 'activate':
                self.activate_workspace_mode(target)
            else:
                self.stop_workspace_focus()
                done_msg = '⏹ Stopped Focus Mode timer.'
                self.chat_entries.append({'role': 'model', 'text': done_msg, 'open': False}); del self.chat_entries[:-300]
                self._chat_dirty()
                if hasattr(self, 'spotlight') and self.spotlight is not None and self.spotlight.isVisible():
                    self.spotlight.show_reply(done_msg)
            self._spotlight_turn_active = False
            return True
        if self.handle_nova_ui_voice_command(msg):
            self._spotlight_turn_active = False
            return True
        if not self.ensure_backend():
            if from_spotlight:
                self._spotlight_turn_active = False
            return False
        self._chat_close('voice'); self._chat_close('model')
        self.chat_entries.append({'role': 'you', 'text': msg, 'open': False}); del self.chat_entries[:-300]
        self._awaiting_reply = True; self._chat_dirty(); self.set_orb_state('thinking')
        if from_spotlight:
            self._spotlight_turn_active = True
        self._save_chat_history()
        self.send_cmd(cmd='text', text=msg)
        return True

    def dragEnterEvent(self, event):
        if event.mimeData() and event.mimeData().hasUrls():
            for u in event.mimeData().urls():
                if u.isLocalFile():
                    event.acceptProposedAction()
                    return
        super().dragEnterEvent(event)

    def dropEvent(self, event):
        if event.mimeData() and event.mimeData().hasUrls():
            for u in event.mimeData().urls():
                if u.isLocalFile():
                    self.stage_chat_attachment(u.toLocalFile())
                    event.acceptProposedAction()
                    return
        super().dropEvent(event)

    def _ui_pick_attachment(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            'Attach File or Image to Chat',
            '',
            'Supported Files (*.png *.jpg *.jpeg *.webp *.bmp *.gif *.pdf *.txt *.md *.py *.js *.ts *.json *.csv *.html *.css *.log);;All Files (*.*)',
        )
        if path:
            self.stage_chat_attachment(path)

    def stage_chat_attachment(self, file_path: str) -> bool:
        att = prepare_attachment(file_path)
        if not att.ok:
            self._chat_error(att.error or 'Could not attach file.')
            self.change_page(1)
            return False
        self._pending_attachment = att
        icon = '🖼' if att.kind == 'image' else '📎'
        if hasattr(self, 'chat_attach_lbl') and self.chat_attach_lbl is not None:
            self.chat_attach_lbl.setText(f'{icon}  {att.filename} ({format_attachment_size(att.size_bytes)}) — ready to send')
        if hasattr(self, 'chat_attach_bar') and self.chat_attach_bar is not None:
            self.chat_attach_bar.setVisible(True)
        self.change_page(1)
        if hasattr(self, 'chat_input') and self.chat_input is not None:
            self.chat_input.setFocus()
        return True

    def _clear_pending_attachment(self):
        self._pending_attachment = None
        if hasattr(self, 'chat_attach_bar') and self.chat_attach_bar is not None:
            self.chat_attach_bar.setVisible(False)
        if hasattr(self, 'chat_attach_lbl') and self.chat_attach_lbl is not None:
            self.chat_attach_lbl.setText('')

    def send_chat(self):
        msg = self.chat_input.text().strip()
        att = getattr(self, '_pending_attachment', None)
        if att is not None and att.ok:
            if not self.ensure_backend():
                return
            display_txt, backend_txt = build_attachment_prompt(msg, att)
            self._clear_pending_attachment()
            self.chat_input.clear()
            self._chat_close('voice'); self._chat_close('model')
            self.chat_entries.append({'role': 'you', 'text': display_txt, 'open': False}); del self.chat_entries[:-300]
            self._awaiting_reply = True; self._chat_dirty(); self.set_orb_state('thinking')
            self._save_chat_history()
            if att.kind == 'image':
                self.send_cmd(cmd='text_with_image', text=backend_txt, image_b64=att.image_b64, mime_type=att.mime_type)
            else:
                self.send_cmd(cmd='text', text=backend_txt)
            self.chat_input.setFocus()
            return
        if not msg:
            return
        if self.send_text_message(msg):
            self.chat_input.clear()
            self.chat_input.setFocus()
    def set_ai_mode(self, mode: str):
        """Switch Glass Nova's AI mode ('hybrid', 'online', or 'offline'), persist it, and notify the backend."""
        clean = str(mode or 'hybrid').strip().lower()
        if clean not in ('hybrid', 'online', 'offline'):
            return
        self.ai_mode = clean
        self.settings.setValue('ai_mode', clean)
        try:
            import screen_agent
            screen_agent.set_offline_mode(clean == 'offline')
        except Exception:
            pass
        if clean == 'offline':
            self.ai_provider = 'Local'
        elif clean == 'online':
            self.ai_provider = 'Gemini Cloud'
        else:
            self.ai_provider = 'Auto'
        if hasattr(self, 'voice_state'):
            self.voice_state.set_ai_backend(self.ai_mode, self.ai_provider)
        self._sync_voice_control_ui()
        if self.process.state() == QProcess.Running:
            self.send_cmd(cmd='set_ai_mode', mode=clean)
        self.append_log(f'[AI Mode] Switched to {clean.capitalize()} mode.')

    def cycle_ai_mode(self):
        order = ('hybrid', 'online', 'offline')
        cur = str(getattr(self, 'ai_mode', 'hybrid') or 'hybrid').strip().lower()
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else 'hybrid'
        self.set_ai_mode(nxt)

    def _voice_out_text(self):
        txt = 'Spoken replies: On   (click to turn off)' if self.voice_output else 'Spoken replies: Off   (click to turn on)'
        if hasattr(self, 'voice_out_btn'): self.voice_out_btn.setText(txt)
        if hasattr(self, 'tray_voice_out_act'): self.tray_voice_out_act.setText('Spoken Replies: On' if self.voice_output else 'Spoken Replies: Off')
        self._sync_setting_switch('voice_out', self.voice_output)
        self._sync_voice_control_ui()

    def _sync_voice_control_ui(self):
        """Synchronize Chat quick-access controls and top AI mode/provider badges with current independent states."""
        mic_active = bool(self.mic_on or self.mic_starting)
        spoken_on = bool(self.voice_output)
        wake_on = bool(self.wake_enabled)
        mode_lbl = (getattr(self, 'ai_mode', 'hybrid') or 'hybrid').capitalize()
        prov_lbl = getattr(self, 'ai_provider', 'Local') or 'Local'

        if hasattr(self, 'mode_badge') and self.mode_badge is not None:
            self.mode_badge.setText(f'⚡ {mode_lbl} • {prov_lbl}')
            if mode_lbl == 'Online':
                self.mode_badge.setStyleSheet('padding:3px 10px;background:rgba(20,135,105,120);border:1px solid #55f0b8;border-radius:10px;font-size:9pt;font-weight:600;color:#e6fff6')
            elif mode_lbl == 'Offline':
                self.mode_badge.setStyleSheet('padding:3px 10px;background:rgba(95,70,155,120);border:1px solid #b59bff;border-radius:10px;font-size:9pt;font-weight:600;color:#f0e8ff')
            else:
                self.mode_badge.setStyleSheet('padding:3px 10px;background:rgba(45,75,145,110);border:1px solid rgba(110,180,255,135);border-radius:10px;font-size:9pt;font-weight:600;color:#cde8ff')

        if hasattr(self, 'chat_mic_btn') and self.chat_mic_btn is not None:
            self.chat_mic_btn.setText('🎙  Mic: ON' if mic_active else '🎙  Mic: OFF')
            self.chat_mic_btn.setObjectName('primary' if mic_active else '')
            self.chat_mic_btn.style().unpolish(self.chat_mic_btn); self.chat_mic_btn.style().polish(self.chat_mic_btn)
            if mic_active:
                self.chat_mic_btn.setToolTip('Conversational microphone listening is ON. Click to turn OFF (keeps chat & AI session open).')
            elif wake_on:
                self.chat_mic_btn.setToolTip('Conversational microphone listening is OFF. Local "Hey Nova" wake-word monitoring is still active. Click to start full listening.')
            else:
                self.chat_mic_btn.setToolTip('All microphone monitoring is OFF. Click to start conversational listening.')

        if hasattr(self, 'chat_voice_btn') and self.chat_voice_btn is not None:
            self.chat_voice_btn.setText('🔊  Spoken Replies: ON' if spoken_on else '🔇  Spoken Replies: OFF')
            self.chat_voice_btn.setObjectName('primary' if spoken_on else '')
            self.chat_voice_btn.style().unpolish(self.chat_voice_btn); self.chat_voice_btn.style().polish(self.chat_voice_btn)

        if hasattr(self, 'chat_mode_btn') and self.chat_mode_btn is not None:
            if mic_active or spoken_on:
                self.chat_mode_btn.setText('💬  Text Mode')
                self.chat_mode_btn.setToolTip('Switch to Text-Only Mode (Mic OFF + Spoken Replies OFF)')
            else:
                self.chat_mode_btn.setText('🎙  Voice Mode')
                self.chat_mode_btn.setToolTip('Switch to Voice Mode (Mic ON + Spoken Replies ON)')

        if hasattr(self, 'chat_status_bar') and self.chat_status_bar is not None:
            in_tm = bool(getattr(self, 'text_mode_active', False))
            if in_tm:
                wake_txt = 'Paused (Text Mode)'
            elif wake_on and mic_active:
                wake_txt = 'Paused (Mic ON)'
            elif wake_on:
                wake_txt = 'ON (Local)'
            else:
                wake_txt = 'OFF'
            self.chat_status_bar.setText(
                f"Mic Listening: {'ON' if mic_active else 'OFF'}   •   "
                f"Spoken Replies: {'ON' if spoken_on else 'OFF'}   •   "
                f"Wake Word: {wake_txt}   •   "
                f"AI: {mode_lbl} ({prov_lbl})"
            )
        self._sync_spotlight_status()

    def stop_speaking_ui(self):
        """Immediately stop Nova from speaking right now without disabling future spoken replies."""
        if self.backend_running():
            self.send_cmd(cmd='stop_speaking')
        if self.assistant_state == 'speaking':
            self.set_orb_state('listening' if self.mic_on else 'idle')
        self.append_log('[Voice] Stopped current speech output.')

    def toggle_text_voice_mode(self):
        """One-click toggle between Text-Only Mode (Mic OFF, Spoken OFF, Wake-Word paused) and Voice Mode (Mic ON, Spoken ON)."""
        if self.mic_on or self.mic_starting or self.voice_output:
            # Enter locked Text-Only Mode: stays in Text Mode indefinitely until user manually switches back
            self.text_mode_active = True
            self.settings.setValue('text_mode_active', 'true')
            self.voice_output = False
            self.settings.setValue('voice_output', 'false')
            self.voice_state.enter_text_mode()
            self.mic_starting = False
            if self.wake_listener:
                self.wake_listener.pause()
            if self.backend_running():
                self.send_cmd(cmd='voice_control', control='text_mode')
            else:
                self.mic_on = False
            self._update_wake_badge(paused=True)
            self._voice_out_text()
            self._voice_btn_text()
        else:
            # Manually exit Text Mode and switch to Voice Mode
            self.text_mode_active = False
            self.settings.setValue('text_mode_active', 'false')
            self.voice_output = True
            self.settings.setValue('voice_output', 'true')
            self.voice_state.exit_text_mode(mic_on=True, spoken_on=True)
            if self.ensure_backend():
                if self.wake_listener:
                    self.wake_listener.pause()
                    self._update_wake_badge(paused=True)
                self.mic_starting = True
                self._voice_btn_text()
                self.send_cmd(cmd='voice_control', control='voice_mode')
            self._voice_out_text()

    def toggle_voice_output(self):
        self.voice_output = not self.voice_output; self.settings.setValue('voice_output', 'true' if self.voice_output else 'false')
        if self.voice_output and self.text_mode_active:
            self.text_mode_active = False
            self.settings.setValue('text_mode_active', 'false')
            if self.wake_enabled and self.wake_listener and not (self.mic_on or self.mic_starting):
                self.wake_listener.start()
                self.wake_listener.resume()
                self._update_wake_badge(paused=False)
        self.voice_state.set_spoken_replies(self.voice_output)
        self._voice_out_text()
        if self.backend_running(): self.send_cmd(cmd='voice_output', on=self.voice_output)

    def toggle_hand_gesture(self):
        if self.ensure_backend():
            self.send_cmd(cmd='gesture_control', action='toggle')

    def _update_gesture_ui(self, status=None, active=None):
        if status is not None:
            self.gesture_active = status in ('starting', 'running', 'paused')
            paused = (status == 'paused')
        elif active is not None:
            self.gesture_active = bool(active)
            paused = False
        else:
            paused = False

        if hasattr(self, 'gesture_badge') and self.gesture_badge is not None:
            if paused:
                self.gesture_badge.setText('🖐 Gesture Paused')
            else:
                self.gesture_badge.setText('🖐 Gesture Active')
            self.gesture_badge.setVisible(self.gesture_active)
        if hasattr(self, 'sidebar_gesture_btn'):
            self.sidebar_gesture_btn.setText('🖐  Hand Gesture: Active' if self.gesture_active else '🖐  Hand Gesture: Off')
        if hasattr(self, 'gesture_btn'):
            self.gesture_btn.setText(
                'Hand Gesture Mouse Control: Active   (click to stop)'
                if self.gesture_active
                else 'Hand Gesture Mouse Control: Off   (click to start)'
            )
        if hasattr(self, 'tray_gesture_act'):
            self.tray_gesture_act.setText('Hand Gesture Mouse: Active' if self.gesture_active else 'Hand Gesture Mouse: Off')
        self._sync_setting_switch('gesture', self.gesture_active)

    # -- Feature 2: Screen Pointing (user-selected region only, permission-gated, guidance only)
    def _request_local_screen_permission(self, description: str) -> bool:
        pm = PermissionManager()
        if pm.is_granted('screen_view'):
            return True
        decision = self._prompt_permission('point_screen_req', 'screen_view', description)
        return decision in ('session', 'allow_session', 'once', 'allow_once')

    def _capture_selected_region_jpeg(self, rect):
        from screen_agent import capture_region_jpeg
        self.screen_badge.setVisible(True)
        try:
            return capture_region_jpeg(rect)
        finally:
            QTimer.singleShot(800, lambda: self.screen_badge.setVisible(False))

    def _analyze_selected_region(self, image_bytes: bytes, question: str, rect) -> str:
        from screen_agent import analyze_region_bytes
        self._orb_state_sig.emit('thinking')
        try:
            # ScreenPointingService already obtained explicit user screen_view permission before capture
            return analyze_region_bytes(image_bytes, question, rect, check_permission=False)
        finally:
            self._orb_state_sig.emit('idle')

    def start_screen_pointing_ui(self, question: str = None):
        q = (question if isinstance(question, str) and question.strip() else None)
        if not q and hasattr(self, 'point_question_input'):
            q = self.point_question_input.text().strip()
        if not q:
            q = 'Explain what is in this selected screen region and identify key controls or messages.'

        def _on_point_result(answer: str):
            if hasattr(self, 'point_result_view'):
                self.point_result_view.setHtml(f"<b>Region Analysis:</b><br>{html.escape(answer).replace(chr(10), '<br>')}")
            self.append_log(f"[Point at Screen] {answer}")
            self.chat_entries.append({'role': 'model', 'text': f"[Point at Screen] {answer}", 'open': False})
            self._chat_dirty()
            self._save_chat_history()
            self.open_chat_page()

        self._active_region_selector = self.screen_pointing_service.select_and_explain(q, _on_point_result)

    # -- Feature 3: Guided Walkthroughs (manual Next / Back / Pause / Stop, guidance only)
    def _ui_start_walkthrough(self):
        goal = self.walkthrough_goal_input.text().strip() if hasattr(self, 'walkthrough_goal_input') else ''
        if not goal:
            goal, ok = QInputDialog.getText(self, 'Guided Walkthrough', 'What would you like a step-by-step walkthrough for?')
            if not ok or not goal.strip():
                return
            goal = goal.strip()
        if hasattr(self, 'walkthrough_goal_input'):
            self.walkthrough_goal_input.clear()
        if self.ensure_backend():
            self.send_cmd(cmd='walkthrough_cmd', action='start', goal=goal)

    def _ui_walkthrough_nav(self, action: str):
        if self.backend_running():
            self.send_cmd(cmd='walkthrough_cmd', action=action)
        elif action == 'stop' and hasattr(self, 'walkthrough_overlay'):
            self.walkthrough_overlay.hide_target()

    def _ui_walkthrough_toggle_pause(self):
        paused = getattr(self, '_walkthrough_paused', False)
        act = 'resume' if paused else 'pause'
        if self.backend_running():
            self.send_cmd(cmd='walkthrough_cmd', action=act)

    def _on_walkthrough_state_event(self, ev: dict):
        active = bool(ev.get('active', False))
        paused = bool(ev.get('paused', False))
        self._walkthrough_paused = paused
        if not active or not ev.get('step'):
            if hasattr(self, 'walkthrough_overlay'):
                self.walkthrough_overlay.hide_target()
            if hasattr(self, 'walkthrough_view'):
                self.walkthrough_view.setHtml('<i style="color:#9cb5c6">Walkthrough finished or stopped.</i>')
            if self.assistant_state == 'paused':
                self.set_orb_state('idle')
            return
        if paused:
            self.set_orb_state('paused')
        step = ev.get('step') or {}
        idx = ev.get('index', 1)
        total = ev.get('total', 1)
        title = html.escape(str(step.get('title', 'Step')))
        inst = html.escape(str(step.get('instruction', '')))
        target_lbl = step.get('target_label')
        target_rect = step.get('target_rect')
        caution = step.get('caution')
        pause_badge = ' <span style="color:#ffd060">[PAUSED]</span>' if paused else ''
        target_html = f'<br><span style="color:#5efaff">🎯 UI Target: {html.escape(str(target_lbl))}</span>' if target_lbl else ''
        caution_html = f'<br><span style="color:#ffb366">⚠ Caution: {html.escape(str(caution))}</span>' if caution else ''
        if hasattr(self, 'walkthrough_view'):
            self.walkthrough_view.setHtml(
                f"<b>Step {idx} of {total}: {title}</b>{pause_badge}<br>{inst}{target_html}{caution_html}"
                f"<br><small style='color:#9cb5c6'>Guidance only — perform the step yourself, then click Next.</small>"
            )
        if target_rect and not paused and hasattr(self, 'walkthrough_overlay'):
            self.walkthrough_overlay.show_target(target_rect, str(target_lbl or title))
        elif hasattr(self, 'walkthrough_overlay'):
            self.walkthrough_overlay.hide_target()

    # -- Feature 4: Reusable Semantic Workflows (Record / Review / Edit / Delete / Replay with per-step confirmation)
    def _ui_toggle_workflow_recording(self):
        if not self.ensure_backend():
            return
        if self._workflow_recording:
            name, ok = QInputDialog.getText(self, 'Save Recorded Workflow', 'Enter a name for this workflow:')
            if not ok:
                return
            self.send_cmd(cmd='workflow_cmd', action='stop_recording', name=name.strip() or 'Saved Workflow')
        else:
            self.send_cmd(cmd='workflow_cmd', action='start_recording')

    def _ui_refresh_workflows(self):
        if self.backend_running():
            self.send_cmd(cmd='workflow_cmd', action='list')
            return
        try:
            wf_dir = Path(os.environ.get('APPDATA') or Path.home()) / 'PC_Complete_Assistant' / 'workflows'
            store = WorkflowStore(wf_dir)
            items = []
            for wf in store.list_workflows():
                items.append({
                    'workflow_id': wf.workflow_id,
                    'name': wf.name,
                    'created_at': wf.created_at,
                    'steps': [{'action': s.action, 'arguments': s.arguments, 'description': s.description, 'created_at': s.created_at} for s in wf.steps],
                })
            self._on_workflow_state_event({'recording': False, 'recorded_steps': 0, 'workflows': items})
        except Exception:
            pass

    def _on_workflow_state_event(self, ev: dict):
        self._workflow_recording = bool(ev.get('recording', False))
        rec_steps = int(ev.get('recorded_steps', 0))
        self._saved_workflows_cache = list(ev.get('workflows') or [])
        if getattr(self, 'wf_rec_btn', None) is not None:
            self.wf_rec_btn.setText(f'■  Stop & Save ({rec_steps} steps)' if self._workflow_recording else '●  Start Recording')
        if getattr(self, 'workflow_view', None) is None:
            return
        lines = []
        if self._workflow_recording:
            lines.append(f"<p style='margin:0 0 6px 0;color:#5efaff'><b>● Recording active</b> ({rec_steps} approved semantic steps captured)</p>")
        if not self._saved_workflows_cache:
            lines.append('<i style="color:#9cb5c6">No saved workflows yet.</i>')
        else:
            for wf in self._saved_workflows_cache:
                wid = html.escape(str(wf.get('workflow_id', ''))[:8])
                wname = html.escape(str(wf.get('name', 'Untitled')))
                steps = wf.get('steps') or []
                step_names = ', '.join(html.escape(str(s.get('action', ''))) for s in steps[:5])
                lines.append(f"<p style='margin:0 0 6px 0'><b>[{wid}] {wname}</b> ({len(steps)} steps): <span style='color:#b8e2f8'>{step_names}</span></p>")
        self.workflow_view.setHtml(''.join(lines))

    def _pick_workflow_from_cache(self, title: str):
        if not self._saved_workflows_cache:
            QMessageBox.information(self, title, 'No saved workflows available.')
            return None
        choices = [f"{w.get('name', 'Untitled')} [{str(w.get('workflow_id', ''))[:8]}] ({len(w.get('steps') or [])} steps)" for w in self._saved_workflows_cache]
        choice, ok = QInputDialog.getItem(self, title, 'Select workflow:', choices, 0, False)
        if not ok or not choice:
            return None
        idx = choices.index(choice)
        return self._saved_workflows_cache[idx]

    def _ui_replay_workflow(self):
        wf = self._pick_workflow_from_cache('Replay Workflow')
        if not wf:
            return
        steps = wf.get('steps') or []
        step_lines = '\n'.join(f"  {i}. {s.get('action')} — {s.get('description', '')}" for i, s in enumerate(steps, 1))
        ans = QMessageBox.question(
            self,
            'Confirm Workflow Replay',
            f"Workflow: {wf.get('name')}\n\nSteps to replay:\n{step_lines or '  (no steps)'}\n\nEach step will also ask for your confirmation before executing. Start replay?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if ans == QMessageBox.Yes and self.ensure_backend():
            self.send_cmd(cmd='workflow_cmd', action='replay', workflow_id=wf.get('workflow_id'))

    def _ui_cancel_workflow_replay(self):
        if self.backend_running():
            self.send_cmd(cmd='workflow_cmd', action='cancel_replay')
            self.append_log('[Workflow] Requested replay cancellation.')

    def _ui_edit_workflow(self):
        wf = self._pick_workflow_from_cache('Review / Edit Workflow')
        if not wf:
            return
        dlg = WorkflowEditorDialog(wf, self)
        if dlg.exec() == QDialog.Accepted and self.ensure_backend():
            self.send_cmd(
                cmd='workflow_cmd',
                action='update_steps',
                workflow_id=wf.get('workflow_id'),
                name=dlg.workflow_name,
                steps=dlg.steps,
            )

    def _ui_delete_workflow(self):
        wf = self._pick_workflow_from_cache('Delete Workflow')
        if not wf:
            return
        ans = QMessageBox.question(
            self,
            'Delete Workflow',
            f"Delete saved workflow '{wf.get('name')}'?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if ans == QMessageBox.Yes and self.ensure_backend():
            self.send_cmd(cmd='workflow_cmd', action='delete', workflow_id=wf.get('workflow_id'))

    def _ui_open_workflow_templates(self):
        dlg = WorkflowTemplatesDialog(list_workflow_templates(), self)
        if dlg.exec() == QDialog.Accepted and dlg.selected_template_id:
            if self.backend_running():
                self.send_cmd(
                    cmd='workflow_cmd',
                    action='install_template',
                    template_id=dlg.selected_template_id,
                    name=dlg.custom_name,
                )
            else:
                try:
                    wf_dir = Path(os.environ.get('APPDATA') or Path.home()) / 'PC_Complete_Assistant' / 'workflows'
                    store = WorkflowStore(wf_dir)
                    wf_obj = instantiate_template(dlg.selected_template_id, custom_name=dlg.custom_name or None)
                    store.save(wf_obj)
                    self.append_log(f"[Workflow] Installed template '{wf_obj.name}'.")
                    self._ui_refresh_workflows()
                except Exception as exc:
                    QMessageBox.warning(self, 'Template Install Error', str(exc))

    def _ui_debug_workflow(self):
        wf = self._pick_workflow_from_cache('Visual Workflow Debugger')
        if not wf:
            return
        dlg = WorkflowDebuggerDialog(wf, WorkflowDebugger, self)
        if dlg.exec() == QDialog.Accepted and dlg.request_live_replay:
            steps = wf.get('steps') or []
            step_lines = '\n'.join(f"  {i}. {s.get('action')} — {s.get('description', '')}" for i, s in enumerate(steps, 1))
            ans = QMessageBox.question(
                self,
                'Confirm Workflow Replay',
                f"Workflow: {wf.get('name')}\n\nSteps to replay:\n{step_lines or '  (no steps)'}\n\nEach step will also ask for your confirmation before executing. Start replay?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if ans == QMessageBox.Yes and self.ensure_backend():
                self.send_cmd(cmd='workflow_cmd', action='replay', workflow_id=wf.get('workflow_id'))

    # -- Safe In-App Update Checker (background thread, never auto-executes)
    def _ui_check_for_updates(self):
        existing = getattr(self, '_update_worker', None)
        if existing is not None and existing.isRunning():
            return
        self.update_check_btn.setEnabled(False)
        self.update_status_lbl.setStyleSheet('color: #a5f1ff;')
        self.update_status_lbl.setText('Checking official Glass-Nova GitHub Releases…')

        class _UpdateWorker(QThread):
            finished_result = Signal(object)

            def run(self):
                res = check_for_updates(APP_VERSION)
                if not self.isInterruptionRequested():
                    self.finished_result.emit(res)

        worker = _UpdateWorker()
        self._update_worker = worker
        worker.finished_result.connect(self._apply_update_check_result)
        worker.finished.connect(lambda w=worker: self._on_update_worker_finished(w))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_update_worker_finished(self, worker):
        if getattr(self, '_update_worker', None) is worker:
            self._update_worker = None

    def _retire_running_worker(self, worker):
        """Retain a reference to any still-running QThread until it finishes so Qt never destroys it mid-run."""
        if worker is None:
            return
        retired = getattr(self, '_retired_workers', None)
        if retired is None:
            retired = []
            self._retired_workers = retired
        if worker not in retired:
            retired.append(worker)
            def _cleanup(w=worker):
                try:
                    if w in retired:
                        retired.remove(w)
                except Exception:
                    pass
            try:
                worker.finished.connect(_cleanup)
            except Exception:
                pass

    def _set_active_download_resp(self, resp):
        lock = getattr(self, '_active_download_resp_lock', None)
        if lock is not None:
            with lock:
                self._active_download_resp = resp
        else:
            self._active_download_resp = resp

    def _close_active_download_resp(self):
        lock = getattr(self, '_active_download_resp_lock', None)
        if lock is not None:
            with lock:
                resp = getattr(self, '_active_download_resp', None)
                self._active_download_resp = None
        else:
            resp = getattr(self, '_active_download_resp', None)
            self._active_download_resp = None
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass

    def _stop_update_worker(self):
        worker = getattr(self, '_update_worker', None)
        if worker is None:
            return
        self._update_worker = None
        try:
            worker.finished_result.disconnect(self._apply_update_check_result)
        except Exception:
            pass
        try:
            worker.requestInterruption()
            if worker.isRunning():
                worker.wait(500)
            if worker.isRunning():
                self._retire_running_worker(worker)
        except Exception:
            pass

    def _apply_update_check_result(self, result: UpdateCheckResult):
        self.update_check_btn.setEnabled(True)
        self._latest_update_result = result
        self._verified_download = None
        if hasattr(self, 'update_install_btn'):
            self.update_install_btn.setEnabled(False)
        if hasattr(self, 'update_progress_bar'):
            self.update_progress_bar.setVisible(False)
            self.update_progress_bar.setValue(0)
        safe_url = result.release_url if is_trusted_release_url(result.release_url) else RELEASES_PAGE_URL
        self._latest_update_url = safe_url

        if result.status == 'update_available':
            size_txt = f' ({format_size_mb(result.asset_size)})' if result.asset_size > 0 else ''
            if hasattr(self, 'update_version_lbl'):
                self.update_version_lbl.setText(f'Installed: v{result.current_version.lstrip("vV")}  ·  Latest: {result.latest_version}{size_txt}')
            self.update_status_lbl.setStyleSheet('color: #5efaff; font-weight: 700;')
            if result.has_downloadable_installer and result.asset_sha256:
                self.update_status_lbl.setText(f'✦ Update available: {result.latest_version}{size_txt} · Official SHA-256 digest ready.')
                if hasattr(self, 'update_download_btn'):
                    self.update_download_btn.setEnabled(True)
                    self.update_download_btn.setText(f'⬇  Download {result.latest_version}')
            elif result.has_downloadable_installer:
                self.update_status_lbl.setText(f'✦ Update available: {result.latest_version}{size_txt} (no official SHA-256 digest published — use Open Releases Page).')
                if hasattr(self, 'update_download_btn'):
                    self.update_download_btn.setEnabled(False)
            else:
                self.update_status_lbl.setText(f'✦ Update available: {result.latest_version} (open GitHub Releases to download).')
                if hasattr(self, 'update_download_btn'):
                    self.update_download_btn.setEnabled(False)
            self.update_open_btn.setText(f'↗  Open {result.latest_version} Page')
        elif result.status == 'up_to_date':
            if hasattr(self, 'update_version_lbl'):
                self.update_version_lbl.setText(f'Installed Version: v{result.current_version.lstrip("vV")} (Up to date)')
            self.update_status_lbl.setStyleSheet('color: #6ee7b7; font-weight: 600;')
            self.update_status_lbl.setText(result.message)
            if hasattr(self, 'update_download_btn'):
                self.update_download_btn.setEnabled(False)
            self.update_open_btn.setText('↗  Open Releases Page')
        elif result.status in ('offline', 'rate_limited'):
            self.update_status_lbl.setStyleSheet('color: #fbbf24;')
            self.update_status_lbl.setText(result.message)
            if hasattr(self, 'update_download_btn'):
                self.update_download_btn.setEnabled(False)
        else:
            self.update_status_lbl.setStyleSheet('color: #fda4af;')
            self.update_status_lbl.setText(result.message or 'Update check failed.')
            if hasattr(self, 'update_download_btn'):
                self.update_download_btn.setEnabled(False)

        if result.release_notes:
            header = f"{result.release_name or result.latest_version}\n" + ("─" * 32) + "\n"
            self.update_notes_box.setPlainText(header + result.release_notes)

    def _ui_download_update(self):
        res = getattr(self, '_latest_update_result', None)
        if not res or not res.has_downloadable_installer:
            return
        existing = getattr(self, '_download_worker', None)
        if existing is not None and existing.isRunning():
            return

        cancel_evt = threading.Event()
        self._download_cancel_evt = cancel_evt
        self._verified_download = None
        self.update_download_btn.setEnabled(False)
        self.update_check_btn.setEnabled(False)
        self.update_install_btn.setEnabled(False)
        self.update_cancel_btn.setVisible(True)
        self.update_cancel_btn.setEnabled(True)
        self.update_progress_bar.setValue(0)
        self.update_progress_bar.setVisible(True)
        self.update_status_lbl.setStyleSheet('color: #a5f1ff;')
        self.update_status_lbl.setText(f'Downloading {res.asset_name}…')

        class _DownloadWorker(QThread):
            progress = Signal(int, int, int)
            completed = Signal(object)

            def run(self):
                dl = download_update_installer(
                    res,
                    on_progress=lambda done, tot, pct: self.progress.emit(done, tot, pct) if not cancel_evt.is_set() else None,
                    is_cancelled=lambda: cancel_evt.is_set() or self.isInterruptionRequested(),
                    on_response_open=self_host._set_active_download_resp,
                )
                if not self.isInterruptionRequested():
                    self.completed.emit(dl)

        self_host = self
        worker = _DownloadWorker()
        self._download_worker = worker
        worker.progress.connect(self._on_download_progress)
        worker.completed.connect(self._apply_download_result)
        worker.finished.connect(lambda w=worker: self._on_download_worker_finished(w))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_download_progress(self, downloaded: int, total: int, pct: int):
        self.update_progress_bar.setValue(max(0, min(100, int(pct))))
        if total > 0:
            self.update_status_lbl.setText(f'Downloading update… {pct}% ({format_size_mb(downloaded)} / {format_size_mb(total)})')
        else:
            self.update_status_lbl.setText(f'Downloading update… {format_size_mb(downloaded)}')

    def _ui_cancel_download(self):
        evt = getattr(self, '_download_cancel_evt', None)
        if evt is not None:
            evt.set()
        self._close_active_download_resp()
        if hasattr(self, 'update_cancel_btn'):
            self.update_cancel_btn.setEnabled(False)
        self.update_status_lbl.setStyleSheet('color: #fbbf24;')
        self.update_status_lbl.setText('Cancelling download…')

    def _on_download_worker_finished(self, worker):
        self._set_active_download_resp(None)
        if getattr(self, '_download_worker', None) is worker:
            self._download_worker = None

    def _stop_download_worker(self):
        evt = getattr(self, '_download_cancel_evt', None)
        if evt is not None:
            evt.set()
        self._close_active_download_resp()
        worker = getattr(self, '_download_worker', None)
        if worker is None:
            return
        self._download_worker = None
        try:
            worker.progress.disconnect(self._on_download_progress)
        except Exception:
            pass
        try:
            worker.completed.disconnect(self._apply_download_result)
        except Exception:
            pass
        try:
            worker.requestInterruption()
            if worker.isRunning():
                worker.wait(500)
            if worker.isRunning():
                self._retire_running_worker(worker)
        except Exception:
            pass

    def _apply_download_result(self, dl: DownloadResult):
        self.update_check_btn.setEnabled(True)
        self.update_cancel_btn.setVisible(False)
        can_retry = bool(
            self._latest_update_result
            and self._latest_update_result.has_downloadable_installer
            and self._latest_update_result.asset_sha256
        )
        if dl.status == 'verified' and dl.verified:
            self._verified_download = dl
            self.update_progress_bar.setValue(100)
            self.update_status_lbl.setStyleSheet('color: #6ee7b7; font-weight: 700;')
            self.update_status_lbl.setText(f'✓ {dl.message} — Ready to install.')
            self.update_install_btn.setEnabled(True)
            self.update_download_btn.setEnabled(False)
        elif dl.status == 'cancelled':
            self._verified_download = None
            self.update_progress_bar.setVisible(False)
            self.update_status_lbl.setStyleSheet('color: #fbbf24;')
            self.update_status_lbl.setText('Download cancelled. Click Download Update to retry anytime.')
            self.update_install_btn.setEnabled(False)
            self.update_download_btn.setEnabled(can_retry)
        else:
            self._verified_download = None
            self.update_progress_bar.setVisible(False)
            self.update_status_lbl.setStyleSheet('color: #fda4af;')
            self.update_status_lbl.setText(dl.message or 'Download failed. You can retry or use Open Releases Page.')
            self.update_install_btn.setEnabled(False)
            self.update_download_btn.setEnabled(can_retry)
            if can_retry:
                self.update_download_btn.setText('↻  Retry Download')

    def _ui_install_downloaded_update(self):
        dl = getattr(self, '_verified_download', None)
        if not dl or not dl.verified or dl.status != 'verified':
            QMessageBox.warning(self, 'Unverified Update', 'No verified installer is ready. Please download and verify the update first.')
            return

        fname = Path(dl.file_path).name
        is_zip = is_source_zip_asset(fname)
        prompt_body = (
            f'Verified update package ready:\n  {fname}\n  SHA-256: {dl.sha256[:16]}…\n\n'
            'Glass Nova will safely update its app files and restart automatically.\n'
            '• Your .env API key, Python .venv, settings, and workflows will be preserved.\n\n'
            'Apply update and restart Glass Nova now?'
            if is_zip
            else
            f'Verified installer ready:\n  {fname}\n  SHA-256: {dl.sha256[:16]}…\n\n'
            'Glass Nova will close cleanly and launch the Windows installer so you can complete the update.\n'
            '• Your settings, API key, and workflows in %APPDATA%\\PC_Complete_Assistant will be preserved.\n'
            '• If Glass Nova does not reopen automatically after installation, launch it from your Start Menu or Desktop shortcut.\n\n'
            'Close Glass Nova and launch the installer now?'
        )
        ans = QMessageBox.question(
            self,
            'Install Verified Glass Nova Update',
            prompt_body,
            QMessageBox.Yes | QMessageBox.No,
        )
        if ans != QMessageBox.Yes:
            return

        self.update_install_btn.setEnabled(False)
        self.update_status_lbl.setStyleSheet('color: #5efaff; font-weight: 600;')
        if is_zip:
            self.update_status_lbl.setText('Stopping backend, applying verified update, and restarting Glass Nova…')
            self.shutdown_backend()
            ok, msg = apply_verified_source_zip_update(dl, target_dir=ROOT)
        else:
            self.update_status_lbl.setText('Launching verified Windows installer and closing Glass Nova…')
            ok, msg = launch_verified_installer(dl)
        if not ok:
            self._verified_download = None
            self.update_check_btn.setEnabled(True)
            self.update_install_btn.setEnabled(False)
            can_retry = bool(
                getattr(self, '_latest_update_result', None)
                and self._latest_update_result.has_downloadable_installer
                and self._latest_update_result.asset_sha256
            )
            if hasattr(self, 'update_download_btn'):
                self.update_download_btn.setEnabled(can_retry)
                if can_retry:
                    self.update_download_btn.setText('↻  Retry Download')
            self.update_status_lbl.setStyleSheet('color: #fda4af;')
            self.update_status_lbl.setText(f'Launch failed: {msg}')
            QMessageBox.warning(self, 'Update Launch Failed', f'{msg}\n\nClick Retry Download or use Open Releases Page to install manually.')
            return

        self.append_log(f'[Updater] {msg}')
        QTimer.singleShot(150, self.quit_app)

    def _ui_open_release_page(self):
        target = self._latest_update_url if is_trusted_release_url(self._latest_update_url) else RELEASES_PAGE_URL
        ans = QMessageBox.question(
            self,
            'Open Official GitHub Release',
            f'Open the official Glass Nova release page in your browser?\n\n{target}\n\nGlass Nova will never run installers without your explicit confirmation.',
            QMessageBox.Yes | QMessageBox.No,
        )
        if ans == QMessageBox.Yes:
            open_trusted_release_url(target)

    def _on_workflow_step_request(self, ev: dict):
        req_id = ev.get('id')
        # Guard against stacking duplicate confirmation popups while one is already open
        if getattr(self, '_active_wf_confirm_dlg', None) is not None:
            self.send_cmd(
                cmd='workflow_step_response',
                id=req_id,
                approved=False,
                cancelled=True,
            )
            return
        step_idx = int(ev.get('step', 1))
        total = int(ev.get('total', 1))
        act = str(ev.get('action', ''))
        args = ev.get('arguments') or {}
        desc = str(ev.get('description', ''))
        dlg = WorkflowStepConfirmDialog(step_idx, total, act, args, desc, self)
        self._live_voice_buf = ''
        self._active_wf_confirm_id = req_id
        self._active_wf_confirm_dlg = dlg
        QTimer.singleShot(0, lambda d=dlg: (d.raise_(), d.activateWindow()) if d.isVisible() else None)
        try:
            dlg.exec()
        finally:
            self._active_wf_confirm_dlg = None
            self._active_wf_confirm_id = None
            self._live_voice_buf = ''
        self.send_cmd(
            cmd='workflow_step_response',
            id=req_id,
            approved=bool(dlg.approved),
            cancelled=bool(dlg.cancelled),
        )

    def quick_action(self, kind):
        try:
            import tools
            if kind == 'point_screen':
                self.start_screen_pointing_ui()
                return
            elif kind == 'gesture':
                self.toggle_hand_gesture()
                return
            elif kind == 'web':
                q, ok = QInputDialog.getText(self, 'Search the web', 'What should I search for?')
                if not ok or not q.strip(): return
                r = tools.search_web(q.strip())
            elif kind == 'downloads': r = tools.open_folder(str(Path.home() / 'Downloads'))
            elif kind == 'status': r = tools.system_status()
            else: r = tools.open_app({'calc': 'calculator', 'notepad': 'notepad', 'explorer': 'file explorer'}[kind])
            self.append_log(str(r))
        except Exception as e: self.append_log(f'Action failed: {e}')


def main():
    import multiprocessing
    multiprocessing.freeze_support()
    if '--backend' in sys.argv:
        import asyncio
        import pc_assistant
        asyncio.run(pc_assistant.amain())
        return
    app = QApplication(sys.argv); app.setApplicationName(APP_NAME); app.setQuitOnLastWindowClosed(False); app.setStyle('Fusion')
    guard = SingleInstanceGuard()
    win_holder = {}

    def _focus_existing():
        w = win_holder.get('win')
        if w is not None:
            QTimer.singleShot(0, w.open_main_window)

    if not guard.acquire(on_focus_requested=_focus_existing, use_qt_ipc=True):
        sys.exit(0)

    win = Nova()
    win._instance_guard = guard
    win_holder['win'] = win
    app.aboutToQuit.connect(win.quit_app)
    win.winId(); win.show(); win.apply_backdrop()
    try:
        sys.exit(app.exec())   # native handle must exist before DWM calls
    finally:
        guard.release()
if __name__ == '__main__':
    import multiprocessing
    multiprocessing.freeze_support()
    main()
