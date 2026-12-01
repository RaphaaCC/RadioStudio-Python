"""Main RadioStudio window shell and UI assembly."""

import hashlib
import hmac
import logging
import re
import secrets
import tempfile
import time
import uuid
from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, QSize, Qt, QTimer
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QHeaderView, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QSizePolicy, QVBoxLayout,
)

from ._shared import *
from .event_dialog import EventDialog
from .playlist_table import PlaylistTable
from ..runtime_safety import guarded
from .event_log import EventLogMixin
from .explorer import ExplorerMixin
from .playlist import PlaylistMixin
from .settings_controller import SettingsControllerMixin
from .playback import PlaybackMixin
from .recording_panel import RecordingPanel, default_recording_folder
from .scheduler import SchedulerMixin
from .cart_wall import CartWallMixin
from .audio_pipeline import AudioPipelineMixin
from .audio_inputs import AudioInputsControllerMixin
from .persistence import PersistenceMixin
from .recording_controller import RecordingControllerMixin
from .autodj_panel import AutoDJPanel
from .library_panel import LibraryPanel
from .autodj_controller import AutoDJControllerMixin
from .preview_player_dialog import PreviewPlayerDialog
from ..services.music_library import MusicLibrary
from ..services.audio_inputs import AudioInputController, INPUT_CHANNELS, INPUT_LABELS
from ..services.transition_analysis import TransitionAnalyzer
from ..services.audio_decode_fallback import AudioDecodeFallback
from ..services.discord_presence import (
    DiscordPresenceService, make_activity, playback_start_timestamp,
)
from ..services.control_api import (
    APICommandBridge, API_DEFAULT_PORT, APIError, ControlAPIServer,
    get_api_basic_credentials, get_api_token, parse_allowed_origins,
)
from ..services.mcp_server import (
    MCP_DEFAULT_PORT, MCP_GROUPS, MCP_LIBRARY_READ_TOOLS, MCPServer, get_mcp_token,
    validate_mcp_filters,
)
from ..services.audio_paths import audio_path_key, same_audio_path
from ..services.cover_art import CoverArtLoader
from ..config import (ABOUT_LOGO_FILE, APP_DIR, APP_NAME, APP_VERSION,
                      DISCORD_APPLICATION_ID, LICENSE_FILE, MUSIC_LIBRARY_FILE,
                      PROJECT_ISSUES_URL, PROJECT_REPOSITORY_URL, USER_MANUAL_FILE)
from ..i18n import current_preference, translate
from .icons import (app_icon, apply_app_icon, explorer_icon,
                    translated_icon_label, ui_icon)
from .studio_widgets import CoverArtLabel

_MCP_TRACK_ID_SALT = secrets.token_bytes(32)
_MCP_LIBRARY_WRITE_TOOLS = frozenset({
    "add_indexed_folder", "remove_indexed_folder", "update_track_metadata",
    "create_collection", "create_rotation_group", "set_track_rotation_groups",
    "save_autodj_program", "add_tracks_to_queue",
})


class RadioStudio(EventLogMixin, ExplorerMixin, PlaylistMixin, SettingsControllerMixin,
                  PlaybackMixin, SchedulerMixin, AutoDJControllerMixin, CartWallMixin, AudioPipelineMixin,
                  AudioInputsControllerMixin, RecordingControllerMixin, PersistenceMixin, QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_DISPLAY_NAME)
        self.resize(1250, 760)
        self.language_preference = current_preference()
        self.tracks = []
        self.track_sources = []
        self.events = []
        self.scheduler_started_at = datetime.now()
        self.recording_config = {
            "folder": str(default_recording_folder()), "format": "mp3",
            "bitrate": 192, "auto_on_broadcast": False,
        }
        self.recording_schedules = []
        self.recording_schedule_session = {}
        self._recording_schedule_fired = set()
        self._recording_owner = ""
        self._broadcast_recording_session_id = None
        self.backup_directory = ""
        self.backup_periodic_enabled = False
        self.backup_interval_seconds = 86400
        self.backup_retention = 10
        self.backup_last_run = 0.0
        self._backup_retry_after = 0.0
        self._backup_worker = None
        self.control_api_config = {
            "enabled": False, "port": API_DEFAULT_PORT,
            "auth_mode": "token", "allowed_origins": [],
        }
        self.mcp_config = {
            "enabled": False, "port": MCP_DEFAULT_PORT,
            "bind_host": "127.0.0.1", "groups": list(MCP_GROUPS),
        }
        self._api_queue_signature = None
        self._api_queue_revision = uuid.uuid4().int & ((1 << 52) - 1)
        self._active_settings_dialog = None
        self._skip_state_save = False
        self._pending_panel_splitter_states = {}
        self.music_library_fallback = False
        try:
            self.music_library = MusicLibrary()
        except Exception:
            # Keep playback and transmission available when the library database
            # is damaged, locked, or its profile folder is temporarily unavailable.
            logging.getLogger("radiostudio").exception(
                "Falha ao abrir a biblioteca principal; usando um banco temporário")
            fallback = Path(tempfile.gettempdir()) / f"RadioStudioPython-{uuid.uuid4().hex}.sqlite3"
            self.music_library = MusicLibrary(fallback)
            self.music_library_fallback = True
        self.autodj_config = {"enabled": False, "artist_cooldown_minutes": 60,
                              "track_cooldown_minutes": 360, "queue_ahead": 4}
        self.autodj_programs = []
        self.autodj_last_signature = None
        self.autodj_last_fill = 0.0
        # The one-second scheduler tick can fill AutoDJ before the delayed
        # startup hook. Keep the restored queue intact through that first fill.
        self.autodj_startup_pending = True
        self.carts = ["" for _ in range(25)]
        self.current_index = -1
        self.last_fired = set()
        self.main_device_key = ""
        self.preview_device_key = ""
        self.input_device_keys = {channel: "" for channel in INPUT_CHANNELS}
        self.mic_music_level_percent = 35
        self.dynamic_mic_duck = False
        self.speech_music_level_percent = 20
        self.speech_threshold_db = -38.0
        self.mic_active = False
        self.mic_speaking = False
        self.music_duck_gain = 1.0
        self.music_duck_target = 1.0
        self.local_master_enabled = True
        self.station_metadata = DEFAULT_STATION_METADATA.copy()
        self.metadata_update_mode = "current"
        self.metadata_update_interval_seconds = 30
        self.metadata_edit_default_target = "internal"
        self.explorer_folder = ""
        self.pending_track_log = None
        self.minimize_to_tray = True
        self.resume_on_startup = True
        self.auto_start_broadcast = False
        self.process_priority = "normal"
        self.broadcast_was_running = False
        self.discord_client_id = DISCORD_APPLICATION_ID
        self.discord_enabled = False
        self.discord_share_track = True
        self.discord_use_track_cover = False
        self.discord_cover_url = ""
        self._discord_cover_version = ""
        self.discord_public_url = ""
        self.discord_large_image = "radiostudio"
        self.discord_activity_name = "RadioStudio Python Sirius"
        self.discord_activity_type = 2
        self.discord_status_display_type = 0
        self.discord_details_template = "🎵 %title"
        self.discord_state_template = "%artist · %station · %status"
        self.discord_large_text = "RadioStudio Python Sirius"
        self.discord_button1_label = translate("Ouvir a rádio")
        self.discord_button2_label = ""
        self.discord_button2_url = ""
        self.discord_presence = DiscordPresenceService(self)
        self._discord_track_signature = None
        self._discord_track_started_at = 0
        self._discord_was_paused = False
        self._discord_metadata_cache = {}
        self.player_controls_position = "bottom"
        self.waveform_style = "bars"
        self.waveform_visualizers_enabled = True
        self.fade_in_ms = 0
        self.fade_out_ms = 0
        self.mix_ms = 0
        self.auto_transitions_enabled = False
        self.transition_analyses = {}
        self.transition_analyzer = TransitionAnalyzer(self)
        self.transition_analyzer.result_ready.connect(self.transition_analysis_ready)
        self.fade_in_pending_ms = 0
        self.pending_main_cue_ms = 0
        self.trim_silence = False
        self.silence_threshold_db = -42
        self.silence_hold_ms = 1200
        self.main_gain = 1.0
        self.mix_gain = 0.0
        self.master_live_volume = 1.0
        self.monitor_volume = 0.8
        self.mix_timer = None
        self.mix_target_index = -1
        self.mix_fade_duration_ms = 0
        self.mix_fade_started = False
        self.mix_cue_ms = 0
        self.mix_progress_timer = None
        self.pending_transition_action = None
        self.pending_transition_kind = None
        self._media_end_generation = 0
        self._pending_media_end = None
        self._main_source_generation = 0
        self.mix_failed_key = None
        self.silence_ms = 0
        self._silence_next_duration_path = None
        self._silence_next_duration = 0.0
        self.stop_pending = False
        self._suppress_end_recovery = False
        self.last_playback = {"path": "", "position_ms": 0, "was_playing": False}
        self.pending_resume_position = None
        self.last_position_save_at = 0.0
        self.is_quitting = False
        self.tray_icon = None
        self.audio_decode_fallback = AudioDecodeFallback(self)
        self.decoded_audio_sources = {}
        self.audio_fallback_attempts = {}
        self.player = QMediaPlayer(self)
        self.control_api_bridge = APICommandBridge(self._handle_control_api_request, self)
        self.control_api = ControlAPIServer(self.control_api_bridge.dispatch)
        self.mcp_server = MCPServer(
            self.control_api_bridge.dispatch, read_dispatch=self._dispatch_mcp_library_read)
        self.player_slot_a = self.player
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self.audio.setVolume(0.8)
        self.preview_player = QMediaPlayer(self)
        self.preview_audio = QAudioOutput(self)
        self.preview_audio.setVolume(0.8)
        self.preview_player.setAudioOutput(self.preview_audio)
        self.preview_dialog = PreviewPlayerDialog(self.preview_player, self.preview_audio, self)
        self.broadcast = BroadcastManager()
        self.broadcast.set_metadata_update_preferences(
            self.metadata_update_mode, self.metadata_update_interval_seconds)
        self.broadcast.set_master_gain(self.master_live_volume)
        self.audio_input_controller = AudioInputController(self.broadcast, self)
        self.audio_input_controller.status_changed.connect(self.audio_input_status_changed)
        self.audio_input_controller.speech_activity_changed.connect(self.microphone_speech_changed)
        self.broadcast_format = QAudioFormat()
        self.broadcast_format.setSampleRate(SAMPLE_RATE)
        self.broadcast_format.setChannelCount(CHANNELS)
        self.broadcast_format.setSampleFormat(QAudioFormat.Int16)
        self.main_buffer_output = QAudioBufferOutput(self.broadcast_format, self)
        self.main_buffer_output.audioBufferReceived.connect(self.handle_slot_a_audio_buffer)
        self.player.setAudioBufferOutput(self.main_buffer_output)
        self.player.mediaStatusChanged.connect(
            lambda status, player=self.player: self.slot_media_status_changed(player, status))
        self.player.playbackStateChanged.connect(
            lambda state, player=self.player: self.slot_playback_state_changed(player, state))
        self.player.positionChanged.connect(
            lambda value, player=self.player: self.slot_position_changed(player, value))
        self.player.durationChanged.connect(
            lambda value, player=self.player: self.slot_duration_changed(player, value))
        self.player.seekableChanged.connect(
            lambda _seekable, player=self.player: self.apply_pending_resume_position()
            if player is self.player else None)
        self.mix_player = QMediaPlayer(self)
        self.player_slot_b = self.mix_player
        self.mix_audio = QAudioOutput(self)
        self.mix_audio.setVolume(0.0)
        self.mix_player.setAudioOutput(self.mix_audio)
        self.mix_buffer_output = QAudioBufferOutput(self.broadcast_format, self)
        self.mix_buffer_output.audioBufferReceived.connect(self.handle_slot_b_audio_buffer)
        self.mix_player.setAudioBufferOutput(self.mix_buffer_output)
        self.mix_player.mediaStatusChanged.connect(
            lambda status, player=self.mix_player: self.slot_media_status_changed(player, status))
        self.mix_player.playbackStateChanged.connect(
            lambda state, player=self.mix_player: self.slot_playback_state_changed(player, state))
        self.mix_player.positionChanged.connect(
            lambda value, player=self.mix_player: self.slot_position_changed(player, value))
        self.mix_player.durationChanged.connect(
            lambda value, player=self.mix_player: self.slot_duration_changed(player, value))
        self.mix_player.seekableChanged.connect(
            lambda _seekable, player=self.mix_player: self.apply_pending_resume_position()
            if player is self.player else None)
        self.gain_ramps = {}
        self.gain_paused_at = None
        self.gain_timer = QTimer(self)
        self.gain_timer.setInterval(20)
        self.gain_timer.timeout.connect(self.update_gain_ramps)
        self.duck_timer = QTimer(self)
        self.duck_timer.setInterval(20)
        self.duck_timer.timeout.connect(self.update_music_ducking)
        self.transition_timer = QTimer(self)
        self.transition_timer.setSingleShot(True)
        self.transition_timer.timeout.connect(self.run_pending_transition_action)
        self.cart_players = []
        self.build_ui()
        self.on_air.cover_art.cover_clicked.connect(
            lambda image: self.show_cover_preview(image, "Capa da faixa no ar"))
        self.selected_cover_art.cover_clicked.connect(
            lambda image: self.show_cover_preview(image, "Capa da faixa selecionada"))
        self.cover_art_loader = CoverArtLoader(self)
        self.cover_art_loader.artwork_ready.connect(self.apply_cover_art)
        self.on_air.track_changed.connect(self.request_on_air_cover)
        self.playlist.itemSelectionChanged.connect(self.request_selected_cover)
        QApplication.instance().styleHints().colorSchemeChanged.connect(self.refresh_event_colors)
        self.load_event_log()
        self.load_state()
        self.recording_panel.apply_settings()
        self.recording_panel.refresh_schedules()
        self.request_selected_cover()
        self.discord_presence.configure(self.discord_client_id, self.discord_enabled)
        if self.music_library_fallback:
            message = "Banco de bibliotecas indisponível; AutoDJ está usando um índice temporário."
            self.log_event("error", message)
            self.statusBar().showMessage(translate(message))
        self.setup_tray()
        QTimer.singleShot(0, self.restore_playback)
        QTimer.singleShot(0, self._start_control_api_after_startup)
        QTimer.singleShot(0, self._start_mcp_after_startup)
        QTimer.singleShot(500, self.restore_broadcast)
        self.scheduler_timer = QTimer(self)
        self.scheduler_timer.timeout.connect(self.check_schedule)
        self.scheduler_timer.timeout.connect(self.check_recording_schedules)
        self.scheduler_timer.start(1000)
        self.backup_timer = QTimer(self)
        self.backup_timer.setInterval(60_000)
        self.backup_timer.timeout.connect(self.check_scheduled_backup)
        self.backup_timer.start()
        QTimer.singleShot(1200, self.start_autodj_if_needed)

    def _start_control_api_after_startup(self):
        if not self.is_quitting and self.control_api_config.get("enabled"):
            started, error = self._configure_control_api_server()
            if not started:
                logging.getLogger("radiostudio").warning(translate(
                    "A API REST não iniciou: {error}").format(
                        error=error or "falha não especificada"))

    def _start_mcp_after_startup(self):
        if not self.is_quitting and self.mcp_config.get("enabled"):
            started, error = self._configure_mcp_server()
            if not started:
                logging.getLogger("radiostudio").warning(
                    translate("O servidor MCP não iniciou (%s)"),
                    error or "falha não especificada")

    def _refresh_control_bridge_state(self):
        bridge = getattr(self, "control_api_bridge", None)
        if bridge is not None:
            api = getattr(self, "control_api", None)
            mcp = getattr(self, "mcp_server", None)
            bridge.set_active(bool(getattr(api, "running", False)
                                   or getattr(mcp, "running", False)))

    def _configure_mcp_server(self):
        bridge = getattr(self, "control_api_bridge", None)
        if bridge is not None:
            bridge.invalidate_pending()
        self.mcp_server.stop()
        RadioStudio._refresh_control_bridge_state(self)
        config = self.mcp_config
        if not config.get("enabled"):
            RadioStudio._refresh_control_bridge_state(self)
            return True, ""
        try:
            token = get_mcp_token() or ""
            if not token:
                raise RuntimeError("Token MCP não encontrado no gerenciador de credenciais.")
            groups = [group for group in config.get("groups", []) if group in MCP_GROUPS]
            self.mcp_server.start(
                host=config.get("bind_host", "127.0.0.1"),
                port=config.get("port", MCP_DEFAULT_PORT), token=token,
                enabled_groups=groups)
            RadioStudio._refresh_control_bridge_state(self)
            return True, ""
        except Exception as exc:
            self.mcp_server.stop()
            RadioStudio._refresh_control_bridge_state(self)
            logging.getLogger("radiostudio").warning(
                "Falha ao iniciar o servidor MCP (%s)", type(exc).__name__)
            return False, str(exc)

    def _configure_control_api_server(self):
        bridge = getattr(self, "control_api_bridge", None)
        if bridge is not None:
            bridge.invalidate_pending()
        self.control_api.stop()
        RadioStudio._refresh_control_bridge_state(self)
        config = self.control_api_config
        if not config.get("enabled"):
            RadioStudio._refresh_control_bridge_state(self)
            return True, ""
        try:
            auth_mode = config.get("auth_mode", "token")
            username = password = token = ""
            if auth_mode == "basic":
                credentials = get_api_basic_credentials()
                if credentials:
                    username, password = credentials
                if not username or not password:
                    return False, "Credencial de login e senha não encontrada no Gerenciador de Credenciais."
            elif auth_mode == "token":
                token = get_api_token() or ""
                if not token:
                    return False, "Token não encontrado no Gerenciador de Credenciais."
            else:
                return False, "Modo de autenticação inválido."
            self.control_api.start(
                host="0.0.0.0", port=config.get("port", API_DEFAULT_PORT),
                auth_mode=auth_mode, username=username, password=password, token=token,
                allowed_origins=config.get("allowed_origins", []))
            RadioStudio._refresh_control_bridge_state(self)
            return True, ""
        except Exception as exc:
            self.control_api.stop()
            RadioStudio._refresh_control_bridge_state(self)
            logging.getLogger("radiostudio").warning(
                "Falha ao iniciar o servidor da API REST na porta %s (%s)",
                config.get("port", API_DEFAULT_PORT), type(exc).__name__)
            return False, str(exc)

    def _control_api_queue_revision_value(self):
        signature = (tuple(self.tracks), tuple(self.track_sources),
                     int(self.current_index))
        if signature != self._api_queue_signature:
            self._api_queue_signature = signature
            self._api_queue_revision += 1
        return self._api_queue_revision

    def _control_api_queue_item(self, index):
        def cell_text(column):
            item = self.playlist.item(index, column)
            return item.text() if item is not None else ""

        return {
            "position": index,
            "title": cell_text(0),
            "artist": cell_text(1),
            "album": cell_text(2),
            "is_current": index == self.current_index,
        }

    def _control_api_status(self):
        state = self.player.playbackState()
        if state == QMediaPlayer.PlayingState:
            playback_state = "playing"
        elif state == QMediaPlayer.PausedState:
            playback_state = "paused"
        else:
            playback_state = "stopped"
        current_track = (self._control_api_queue_item(self.current_index)
                        if 0 <= self.current_index < len(self.tracks) else None)
        return {
            "playback_state": playback_state,
            "position_ms": max(0, int(self.player.position())),
            "duration_ms": max(0, int(self.player.duration())),
            "current_track": current_track,
            "queue_length": len(self.tracks),
            "queue_revision": self._control_api_queue_revision_value(),
        }

    def _control_api_broadcast(self):
        local = self.broadcast_panel.local_config() if getattr(self, "broadcast_panel", None) else {}
        server = getattr(self.broadcast, "local_server", None)
        station = getattr(self, "station_metadata", {}) or {}
        current = self._control_api_status()["current_track"]
        current_path = (self.tracks[self.current_index]
                        if 0 <= self.current_index < len(self.tracks) else "")
        metadata = self.music_library.metadata_for_track(current_path) if current_path else None
        cover_data = bytes(getattr(self.broadcast, "cover_art_data", b"") or b"")
        cover_mime = str(getattr(self.broadcast, "cover_art_mime_type", "") or "")
        cover_revision = hashlib.sha256(cover_data).hexdigest() if cover_data else ""
        position_ms = max(0, int(self.player.position()))
        return {
            "transmitting": bool(getattr(self.broadcast, "running", False)),
            "station": {
                "name": str(getattr(server, "station", "") or local.get("station") or station.get("name") or "RadioStudio Python"),
                "genre": str(getattr(server, "genre", "") or station.get("genre") or ""),
                "url": str(getattr(server, "url", "") or station.get("url") or ""),
                "description": str(getattr(server, "description", "") or station.get("description") or ""),
            },
            "current_track": ({
                "title": str((metadata.title if metadata else "") or (current or {}).get("title") or ""),
                "artist": str((metadata.artist if metadata else "") or (current or {}).get("artist") or ""),
                "album": str((metadata.album if metadata else "") or (current or {}).get("album") or ""),
                "duration_ms": max(0, int(self.player.duration())),
                "played_at": max(0, int(time.time() - position_ms / 1000)),
                "position_ms": position_ms,
            } if current else None),
            "listeners": max(0, int(getattr(server, "listeners", 0) or 0)),
            "cover_available": bool(cover_data),
            "cover_mime_type": cover_mime,
            "cover_revision": cover_revision,
            "local_stream": {
                "enabled": bool(local.get("enabled")),
                "port": int(local.get("port") or 8090),
                "tls": bool(getattr(server, "tls", False)),
                "active": bool(server),
            },
        }

    def _control_api_broadcast_cover(self):
        data = bytes(getattr(self.broadcast, "cover_art_data", b"") or b"")
        return {"data": data, "mime_type": str(
            getattr(self.broadcast, "cover_art_mime_type", "") or "")}

    def _control_api_queue(self):
        revision = self._control_api_queue_revision_value()
        items = [self._control_api_queue_item(index)
                 for index in range(len(self.tracks))]
        current_track = (items[self.current_index]
                         if 0 <= self.current_index < len(items) else None)
        return {"revision": revision, "current_track": current_track, "items": items}

    def _handle_control_api_request(self, operation, payload):
        if self.is_quitting:
            raise APIError(503, "application_shutting_down",
                           "RadioStudio is shutting down.")
        if isinstance(operation, str) and operation.startswith("mcp:"):
            return self._handle_mcp_tool(operation.partition(":")[2], payload)
        if operation == "status":
            return self._control_api_status()
        if operation == "broadcast":
            return self._control_api_broadcast()
        if operation == "broadcast_cover":
            return self._control_api_broadcast_cover()
        if operation == "queue":
            return self._control_api_queue()
        if operation == "playback":
            action = payload.get("action")
            state = self.player.playbackState()
            if action == "play":
                if state == QMediaPlayer.PausedState:
                    self.pause()
                elif state == QMediaPlayer.StoppedState:
                    row = self.current_index
                    if not 0 <= row < len(self.tracks):
                        row = self.playlist.currentRow()
                    if row < 0 and self.tracks:
                        row = 0
                    if row >= 0:
                        self.play_index(row)
            elif action == "pause":
                if state == QMediaPlayer.PlayingState:
                    self.pause()
            elif action == "stop":
                self.stop()
            elif action == "next":
                self.next_track()
            else:
                raise APIError(400, "invalid_action", "Unsupported playback action.")
            return self._control_api_status()
        if operation == "reorder_queue":
            current_revision = self._control_api_queue_revision_value()
            if payload.get("revision") != current_revision:
                raise APIError(409, "stale_queue_revision",
                               "The queue changed. Read it again before reordering.")
            order = payload.get("order")
            if (not isinstance(order, list) or len(order) != len(self.tracks)
                    or any(type(index) is not int or index < 0 for index in order)
                    or sorted(order) != list(range(len(self.tracks)))):
                raise APIError(409, "invalid_order",
                               "Order must be a complete permutation of the current queue positions.")
            ordered_tracks = [(self.tracks[index], index) for index in order]
            if not self.commit_playlist_order(ordered_tracks):
                raise APIError(409, "queue_reorder_failed",
                               "The queue could not be reordered.")
            return self._control_api_queue()
        raise APIError(404, "not_found", "Unsupported API operation.")

    @staticmethod
    def _mcp_track_id(path):
        digest = hmac.new(_MCP_TRACK_ID_SALT,
                          audio_path_key(path).encode("utf-8"), hashlib.sha256).hexdigest()
        return "track_" + digest[:40]

    def _mcp_catalog_rows(self, *, query="", sort_by="title"):
        rows = self.music_library.catalog_tracks(search=query, sort_by=sort_by)
        return rows

    def _mcp_track_index(self):
        rows = self._mcp_catalog_rows()
        return {self._mcp_track_id(row.get("path", "")): row
                for row in rows if row.get("path")}

    def _mcp_track_path(self, track_id, payload):
        resolved_paths = payload.get("_resolved_track_paths")
        if isinstance(resolved_paths, dict) and track_id in resolved_paths:
            path = resolved_paths[track_id]
            if (not isinstance(path, str) or self._mcp_track_id(path) != track_id
                    or not self.music_library.is_enabled_track_path(path)):
                raise ValueError("A faixa não existe mais no catálogo.")
            return path
        row = self._mcp_track_index().get(track_id)
        if row is None:
            raise ValueError("A faixa não existe mais no catálogo.")
        return row["path"]

    @staticmethod
    def _mcp_public_track(row):
        return {
            "track_id": RadioStudio._mcp_track_id(row.get("path", "")),
            "title": str(row.get("title", "") or ""),
            "artist": str(row.get("artist", "") or ""),
            "album": str(row.get("album", "") or ""),
            "albumartist": str(row.get("albumartist", "") or ""),
            "genre": str(row.get("genre", "") or ""),
            "year": str(row.get("year", "") or ""),
            "composer": str(row.get("composer", "") or ""),
            "duration": float(row.get("duration", 0) or 0),
            "tags": list(row.get("tags", []) or []),
            "collection_names": list(row.get("collection_names", []) or []),
            "group_names": list(row.get("group_names", []) or []),
        }

    def _dispatch_mcp_library_read(self, operation, payload):
        """Run SQLite-only MCP reads on the HTTP worker, not the Qt thread."""
        if self.is_quitting:
            raise APIError(503, "application_shutting_down",
                           "RadioStudio is shutting down.")
        if self.music_library_fallback:
            raise ValueError(
                "A biblioteca está usando um índice temporário; consulte ou altere os dados depois de reconectar o banco principal.")
        library = self.music_library
        name = operation.partition(":")[2]
        if name == "search_library":
            query = str(payload.get("query", ""))[:256]
            sort_by = payload.get("sort_by", "title")
            if sort_by not in {"title", "artist", "album", "genre", "year", "duration"}:
                raise ValueError("Campo de ordenação inválido.")
            rows = [self._mcp_public_track(row)
                    for row in self._mcp_catalog_rows(query=query, sort_by=sort_by)]
            offset = max(0, min(1_000_000, int(payload.get("offset", 0))))
            limit = max(1, min(100, int(payload.get("limit", 50))))
            return {"total": len(rows), "offset": offset, "limit": limit,
                    "next_offset": offset + limit if offset + limit < len(rows) else None,
                    "tracks": rows[offset:offset + limit]}
        if name == "list_indexed_folders":
            return {"folders": [{"library_id": str(row.get("id", "")),
                                 "name": str(row.get("name", "")),
                                 "enabled": bool(row.get("enabled")),
                                 "track_count": int(row.get("track_count", 0) or 0),
                                 "last_scan": float(row.get("last_scan", 0) or 0)}
                                for row in library.libraries()]}
        if name == "get_play_history":
            limit = max(1, min(100, int(payload.get("limit", 50))))
            after_id = payload.get("after_id")
            if after_id is not None:
                rows = library.history_after_id(max(0, int(after_id)), limit,
                                                order_by_id=True)
                initial_cursor = None
            else:
                rows, initial_cursor = library.recent_history_with_cursor(limit)
            items = [{"id": int(row.get("id", 0)),
                      "track_id": self._mcp_track_id(row.get("path", "")),
                      "title": str(row.get("title", "") or ""),
                      "artist": str(row.get("artist", "") or ""),
                      "album": str(row.get("album", "") or ""),
                      "genre": str(row.get("genre", "") or ""),
                      "played_at": float(row.get("played_at", 0) or 0),
                      "duration": float(row.get("duration", 0) or 0)}
                     for row in rows]
            next_after_id = (items[-1]["id"] if after_id is not None and items
                             else after_id if after_id is not None
                             else initial_cursor if items else None)
            return {"items": items, "next_after_id": next_after_id}
        if name == "list_collections":
            return {"collections": [{"id": str(item.get("id", "")),
                                     "name": str(item.get("name", "")),
                                     "kind": str(item.get("kind", "")),
                                     "criteria": {key: value for key, value in
                                                  (item.get("criteria") or {}).items()
                                                  if key in {"genres", "genre", "artists", "artist",
                                                             "include_keywords",
                                                             "exclude_keywords", "year_from", "year_to",
                                                             "keyword_fields"}},
                                     "track_count": int(item.get("track_count", 0) or 0)}
                                    for item in library.collections()]}
        if name == "list_rotation_groups":
            return {"groups": library.rotation_groups()}
        if name == "resolve_track_ids":
            track_ids = payload.get("track_ids", [])
            if not isinstance(track_ids, list) or len(track_ids) > 500:
                raise ValueError("A lista de IDs de faixas é inválida.")
            requested = {str(track_id) for track_id in track_ids}
            resolved = {}
            for row in self._mcp_catalog_rows():
                path = str(row.get("path", "") or "")
                track_id = self._mcp_track_id(path) if path else ""
                if track_id in requested:
                    resolved[track_id] = path
            if set(resolved) != requested:
                raise ValueError("Uma ou mais faixas não existem mais no catálogo.")
            return resolved
        raise APIError(404, "unknown_tool", "Ferramenta MCP não reconhecida.")

    def _handle_mcp_tool(self, name, payload):
        if (self.music_library_fallback
                and name in MCP_LIBRARY_READ_TOOLS | _MCP_LIBRARY_WRITE_TOOLS):
            raise ValueError(
                "A biblioteca está usando um índice temporário; consulte ou altere os dados depois de reconectar o banco principal.")
        library = self.music_library
        if name == "get_radio_status":
            return self._control_api_status()
        if name == "get_broadcast_status":
            return self._control_api_broadcast()
        if name == "get_broadcast_cover":
            cover = self._control_api_broadcast_cover()
            if not cover.get("data"):
                raise ValueError("Não há capa de transmissão disponível.")
            return {"_mcp_image": True, "data": bytes(cover["data"]),
                    "mime_type": str(cover.get("mime_type") or "application/octet-stream")}
        if name == "get_queue":
            return self._control_api_queue()
        if name == "reorder_queue":
            return self._handle_control_api_request("reorder_queue", payload)
        if name == "control_playback":
            return self._handle_control_api_request("playback", payload)
        if name == "search_library":
            query = str(payload.get("query", ""))[:256]
            sort_by = payload.get("sort_by", "title")
            if sort_by not in {"title", "artist", "album", "genre", "year", "duration"}:
                raise ValueError("Campo de ordenação inválido.")
            rows = [self._mcp_public_track(row)
                    for row in self._mcp_catalog_rows(query=query, sort_by=sort_by)]
            offset = max(0, min(1_000_000, int(payload.get("offset", 0))))
            limit = max(1, min(100, int(payload.get("limit", 50))))
            return {"total": len(rows), "offset": offset, "limit": limit,
                    "next_offset": offset + limit if offset + limit < len(rows) else None,
                    "tracks": rows[offset:offset + limit]}
        if name == "list_indexed_folders":
            return {"folders": [{"library_id": str(row.get("id", "")),
                                 "name": str(row.get("name", "")),
                                 "enabled": bool(row.get("enabled")),
                                 "track_count": int(row.get("track_count", 0) or 0),
                                 "last_scan": float(row.get("last_scan", 0) or 0)}
                                for row in library.libraries()]}
        if name == "get_play_history":
            limit = max(1, min(100, int(payload.get("limit", 50))))
            after_id = payload.get("after_id")
            if after_id is not None:
                rows = library.history_after_id(max(0, int(after_id)), limit,
                                                order_by_id=True)
                initial_cursor = None
            else:
                rows, initial_cursor = library.recent_history_with_cursor(limit)
            items = [{"id": int(row.get("id", 0)),
                      "track_id": self._mcp_track_id(row.get("path", "")),
                      "title": str(row.get("title", "") or ""),
                      "artist": str(row.get("artist", "") or ""),
                      "album": str(row.get("album", "") or ""),
                      "genre": str(row.get("genre", "") or ""),
                      "played_at": float(row.get("played_at", 0) or 0),
                      "duration": float(row.get("duration", 0) or 0)}
                     for row in rows]
            next_after_id = (items[-1]["id"] if after_id is not None and items
                             else after_id if after_id is not None
                             else initial_cursor if items else None)
            return {"items": items, "next_after_id": next_after_id}
        if name == "list_collections":
            return {"collections": [{"id": str(item.get("id", "")),
                                     "name": str(item.get("name", "")),
                                     "kind": str(item.get("kind", "")),
                                     "criteria": {key: value for key, value in
                                                  (item.get("criteria") or {}).items()
                                                  if key in {"genres", "genre", "artists", "artist",
                                                             "include_keywords",
                                                             "exclude_keywords", "year_from", "year_to",
                                                             "keyword_fields"}},
                                     "track_count": int(item.get("track_count", 0) or 0)}
                                    for item in library.collections()]}
        if name == "list_rotation_groups":
            return {"groups": library.rotation_groups()}
        if name == "add_indexed_folder":
            root = str(payload.get("folder_path", "")).strip()
            name_value = str(payload.get("name", "")).strip()
            library_id = library.add_library(name_value, root)
            actual_name = next((str(item.get("name", ""))
                                for item in library.libraries()
                                if str(item.get("id", "")) == library_id), name_value)
            panel = getattr(self, "library_panel", None)
            if panel is not None:
                panel.refresh_libraries()
                panel._start_scan(library_id)
            else:
                self.autodj_panel.refresh_libraries()
                self.autodj_panel._start_scan(library_id)
            return {"library_id": library_id, "name": actual_name, "indexing": True}
        if name == "remove_indexed_folder":
            library_id = str(payload.get("library_id", ""))
            panel = getattr(self, "library_panel", None)
            autodj_panel = getattr(self, "autodj_panel", None)
            scanning = set(getattr(panel, "_scanning", set()))
            scanning.update(getattr(autodj_panel, "scanning_libraries", set()))
            if library_id in scanning:
                raise ValueError("Aguarde a indexação terminar antes de remover esta pasta.")
            if not any(str(item.get("id")) == library_id for item in library.libraries()):
                raise ValueError("Pasta indexada não encontrada.")
            library.remove_library(library_id)
            if panel is not None:
                panel.refresh_libraries()
                panel.refresh_organization()
                panel.refresh_catalog()
            if getattr(self, "autodj_panel", None) is not None:
                self.autodj_panel.refresh_libraries()
                self.autodj_panel.refresh_programs()
            self.autodj_last_signature = None
            self.fill_autodj_queue(bypass_throttle=True)
            return {"removed": True, "audio_files_deleted": False}
        if name == "update_track_metadata":
            track_id = str(payload.get("track_id", ""))
            path = self._mcp_track_path(track_id, payload)
            fields = payload.get("fields")
            allowed = {"title", "artist", "album", "albumartist", "genre", "year",
                       "track", "composer", "comments", "lyrics"}
            if not isinstance(fields, dict) or not fields or not set(fields).issubset(allowed):
                raise ValueError("Informe campos válidos para alterar os metadados internos.")
            active = any(same_audio_path(path, self.tracks[index])
                         for index in [self.current_index] if 0 <= index < len(self.tracks))
            result = library.save_metadata(path, fields, target="internal", active=active)
            panel = getattr(self, "library_panel", None)
            if panel is not None:
                panel.refresh_catalog()
            self.refresh_playlist()
            self.autodj_last_signature = None
            self.fill_autodj_queue(bypass_throttle=True)
            return {"updated": True, "target": "internal", **result}
        if name == "create_collection":
            kind = str(payload.get("kind", "manual"))
            if kind not in {"manual", "smart"}:
                raise ValueError("O tipo de coleção precisa ser manual ou smart.")
            ids = payload.get("track_ids", [])
            if not isinstance(ids, list) or len(ids) > 500:
                raise ValueError("A lista de faixas da coleção é inválida ou muito grande.")
            paths = payload.get("_resolved_track_paths")
            if isinstance(paths, dict):
                if set(paths) != set(ids):
                    raise ValueError("Uma ou mais faixas não estão no catálogo atual.")
                collection_paths = [self._mcp_track_path(track_id, payload) for track_id in ids]
            else:
                index = self._mcp_track_index()
                if any(track_id not in index for track_id in ids):
                    raise ValueError("Uma ou mais faixas não estão no catálogo atual.")
                collection_paths = [index[track_id]["path"] for track_id in ids]
            criteria = payload.get("criteria", {})
            criteria = validate_mcp_filters(criteria, label="critérios da coleção")
            if kind == "manual" and criteria:
                raise ValueError("Critérios só podem ser informados para uma coleção inteligente.")
            if kind == "smart" and ids:
                raise ValueError("Faixas individuais só podem ser informadas em uma coleção manual.")
            collection_id = library.save_collection(
                str(payload.get("name", "")), kind=kind, criteria=criteria,
                paths=collection_paths)
            panel = getattr(self, "library_panel", None)
            if panel is not None:
                panel.refresh_organization()
                panel.refresh_catalog()
            self.autodj_panel.refresh_libraries()
            self.autodj_last_signature = None
            self.fill_autodj_queue(bypass_throttle=True)
            return {"collection_id": collection_id, "name": str(payload.get("name", "")).strip(),
                    "kind": kind}
        if name == "create_rotation_group":
            group_id = str(payload.get("group_id") or "").strip()
            if group_id and not any(
                    str(group.get("id")) == group_id
                    for group in library.rotation_groups()):
                raise ValueError("O grupo de rotação indicado não existe.")
            group_id = library.save_rotation_group(
                str(payload.get("name", "")), float(payload.get("weight", 1.0)),
                group_id=group_id or None)
            panel = getattr(self, "library_panel", None)
            if panel is not None:
                panel.refresh_organization()
            self.autodj_panel.refresh_libraries()
            self.autodj_last_signature = None
            self.fill_autodj_queue(bypass_throttle=True)
            return {"group_id": group_id, "name": str(payload.get("name", "")).strip(),
                    "weight": float(payload.get("weight", 1.0))}
        if name == "set_track_rotation_groups":
            track_id = str(payload.get("track_id", ""))
            path = self._mcp_track_path(track_id, payload)
            group_ids = payload.get("group_ids", [])
            known_groups = {str(group["id"]) for group in library.rotation_groups()}
            if not isinstance(group_ids, list) or not set(group_ids).issubset(known_groups):
                raise ValueError("Faixa ou grupo de rotação inválido.")
            library.set_track_rotation_groups(path, group_ids)
            panel = getattr(self, "library_panel", None)
            if panel is not None:
                panel.refresh_organization()
                panel.refresh_catalog()
            if getattr(self, "autodj_panel", None) is not None:
                self.autodj_panel.refresh_programs()
            self.autodj_last_signature = None
            self.fill_autodj_queue(bypass_throttle=True)
            return {"updated": True, "track_id": track_id, "group_ids": group_ids}
        if name == "list_autodj_programs":
            return {"programs": self.autodj_programs}
        if name == "save_autodj_program":
            program = payload.get("program")
            if not isinstance(program, dict):
                raise ValueError("Bloco do AutoDJ inválido.")
            program = dict(program)
            requested_id = str(program.get("id") or "").strip()
            if (not str(program.get("name", "")).strip()
                    or re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(program.get("start", ""))) is None
                    or re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(program.get("end", ""))) is None
                    or program["start"] == program["end"]):
                raise ValueError("O bloco precisa de nome e intervalo de horário válido.")
            days = program.get("days")
            if not isinstance(days, list) or not days or any(type(day) is not int or day not in range(7) for day in days):
                raise ValueError("Selecione ao menos um dia válido da semana.")
            library_ids = program.get("library_ids", [])
            known_libraries = {str(row["id"]) for row in library.libraries()}
            if not isinstance(library_ids, list) or not set(map(str, library_ids)).issubset(known_libraries):
                raise ValueError("O bloco referencia uma pasta que não está mais indexada.")
            program["library_ids"] = list(dict.fromkeys(map(str, library_ids)))
            program["days"] = sorted(set(days))
            if "enabled" in program and not isinstance(program["enabled"], bool):
                raise ValueError("O estado do bloco precisa ser verdadeiro ou falso.")
            program["name"] = str(program["name"]).strip()
            program["enabled"] = program.get("enabled", True)
            try:
                priority = int(program.get("priority", 0))
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("A prioridade do bloco é inválida.") from exc
            if not -100 <= priority <= 100:
                raise ValueError("A prioridade precisa ficar entre -100 e 100.")
            program["priority"] = priority
            known_collections = {str(item["id"]) for item in library.collections()}
            known_groups = {str(item["id"]) for item in library.rotation_groups()}
            known_tags = {str(item) for item in library.unique_tags()}
            sources = program.get("sources", [])
            if not isinstance(sources, list) or len(sources) > 100:
                raise ValueError("A lista de fontes do bloco é inválida.")
            clean_sources = []
            for source in sources:
                if not isinstance(source, dict) or source.get("type") not in {
                        "library", "collection", "group", "tag"}:
                    raise ValueError("Uma fonte do bloco é inválida.")
                source_type = source["type"]
                source_id = str(source.get("id", ""))
                available_ids = {"library": known_libraries, "collection": known_collections,
                                 "group": known_groups, "tag": known_tags}[source_type]
                if source_id not in available_ids:
                    raise ValueError("Uma fonte do bloco não existe mais.")
                clean_source = {"type": source_type, "id": source_id}
                if "weight" in source:
                    try:
                        weight = float(source["weight"])
                    except (TypeError, ValueError, OverflowError) as exc:
                        raise ValueError("O peso de uma fonte do bloco é inválido.") from exc
                    if not 0.01 <= weight <= 100:
                        raise ValueError("O peso das fontes precisa ficar entre 0,01 e 100.")
                    clean_source["weight"] = weight
                clean_sources.append(clean_source)
            program["sources"] = clean_sources
            filters = program.get("filters", {})
            program["filters"] = validate_mcp_filters(filters, label="filtros do bloco")
            program["id"] = requested_id or uuid.uuid4().hex
            existing = next((i for i, row in enumerate(self.autodj_programs)
                             if str(row.get("id")) == program["id"]), None)
            if existing is None:
                if requested_id:
                    raise ValueError("O bloco indicado para edição não existe.")
                self.autodj_programs.append(program)
            else:
                self.autodj_programs[existing] = program
            self.save_state()
            self.autodj_panel.refresh_programs()
            self.autodj_last_signature = None
            self.fill_autodj_queue(bypass_throttle=True)
            return {"program": program}
        if name == "add_tracks_to_queue":
            ids = payload.get("track_ids", [])
            paths = payload.get("_resolved_track_paths")
            if not isinstance(ids, list) or not ids or len(ids) > 100:
                raise ValueError("Uma ou mais faixas não existem no catálogo.")
            if isinstance(paths, dict):
                if set(paths) != set(ids):
                    raise ValueError("Uma ou mais faixas não existem no catálogo.")
                track_paths = [self._mcp_track_path(track_id, payload) for track_id in ids]
            else:
                index = self._mcp_track_index()
                if any(item not in index for item in ids):
                    raise ValueError("Uma ou mais faixas não existem no catálogo.")
                track_paths = [index[track_id]["path"] for track_id in ids]
            if any(not Path(path).is_file() for path in track_paths):
                raise ValueError("Uma ou mais faixas do catálogo não estão mais disponíveis no disco.")
            for path in track_paths:
                self.tracks.append(path)
                self.track_sources.append("manual")
            self.refresh_playlist()
            self.save_state()
            return {"added": len(ids), "queue": self._control_api_queue()}
        raise APIError(404, "unknown_tool", "Ferramenta MCP não reconhecida.")

    def build_ui(self):
        root = QWidget()
        self.setCentralWidget(root)
        main = QVBoxLayout(root)
        self.main_layout = main
        main.setContentsMargins(8, 8, 8, 8)
        heading = QHBoxLayout()
        self.clock = StudioClock(self)
        heading.addWidget(self.clock)
        self.on_air = OnAirPanel(self)
        heading.addWidget(self.on_air, 1)
        settings_button = QPushButton(translated_icon_label("⚙ Configurações", "⚙"))
        settings_button.setIcon(ui_icon("settings"))
        settings_button.setIconSize(QSize(24, 24))
        settings_button.clicked.connect(self.show_settings)
        heading.addWidget(settings_button, 0, Qt.AlignTop)
        main.addLayout(heading)
        self.player_controls = self.build_player_controls()

        splitter = QSplitter(Qt.Horizontal)
        self.main_splitter = splitter
        splitter.setHandleWidth(9)
        splitter.setChildrenCollapsible(False)
        main.addWidget(splitter, 1)
        explorer_panel = QWidget()
        explorer_panel.setMinimumWidth(180)
        explorer_layout = QVBoxLayout(explorer_panel)
        explorer_layout.setContentsMargins(0, 0, 0, 0)
        explorer_splitter = QSplitter(Qt.Vertical)
        self.explorer_splitter = explorer_splitter
        explorer_splitter.setHandleWidth(9)
        explorer_splitter.setChildrenCollapsible(False)
        explorer_layout.addWidget(explorer_splitter)
        browser_panel = QWidget()
        browser_panel.setMinimumHeight(180)
        browser_layout = QVBoxLayout(browser_panel)
        browser_layout.setContentsMargins(0, 0, 0, 0)
        browser_layout.setSpacing(3)
        navigation = QHBoxLayout()
        navigation.setSpacing(1)
        for icon_name, object_name, tooltip, handler in (
                ("folder_open", "explorerChooseFolderButton", "Escolher pasta de músicas",
                 self.choose_explorer_folder),
                ("computer", "explorerDrivesButton", "Mostrar unidades deste computador",
                 self.show_drives),
                ("music_folder", "explorerMusicFolderButton", "Pasta de músicas",
                 self.open_music_folder),
                ("audio_search", "explorerAudioSearchButton",
                 "Filtrar arquivos de áudio pelo nome", self.toggle_explorer_search)):
            button = QToolButton()
            button.setObjectName(object_name)
            button.setIcon(explorer_icon(icon_name))
            button.setIconSize(QSize(20, 20))
            button.setToolTip(translate(tooltip))
            button.setAccessibleName(translate(tooltip))
            button.setFixedSize(28, 25)
            button.setAutoRaise(True)
            button.clicked.connect(handler)
            navigation.addWidget(button)
        path_button = QToolButton()
        path_button.setObjectName("explorerPathButton")
        path_button.setIcon(explorer_icon("folder_path"))
        path_button.setIconSize(QSize(20, 20))
        path_tooltip = translate("Mostrar ou ocultar o caminho da pasta")
        path_button.setToolTip(path_tooltip)
        path_button.setAccessibleName(path_tooltip)
        path_button.setFixedSize(28, 25)
        path_button.setAutoRaise(True)
        path_button.clicked.connect(self.toggle_explorer_path)
        navigation.addWidget(path_button)
        navigation.addStretch()
        browser_layout.addLayout(navigation)
        self.explorer_search = QLineEdit()
        self.explorer_search.setPlaceholderText(translate("Filtrar arquivos por nome..."))
        self.explorer_search.setClearButtonEnabled(True)
        self.explorer_search.textChanged.connect(self.filter_explorer)
        self.explorer_search.hide()
        browser_layout.addWidget(self.explorer_search)
        self.explorer_filter_timer = QTimer(self)
        self.explorer_filter_timer.setSingleShot(True)
        self.explorer_filter_timer.setInterval(180)
        self.explorer_filter_timer.timeout.connect(self.apply_explorer_filter)
        self.explorer_path = QLineEdit()
        self.explorer_path.setPlaceholderText(translate("Caminho da pasta"))
        self.explorer_path.hide()
        self.explorer_path.returnPressed.connect(
            lambda: self.open_explorer_folder(self.explorer_path.text(), persist=True))
        self.file_model = QFileSystemModel(self)
        # QFileSystemModel reacts to every filesystem notification. When a
        # downloader creates many tracks in the open folder, rescanning once
        # per file can keep a CPU core busy. ExplorerMixin replaces that with
        # a debounced directory watcher and refreshes after the burst settles.
        self.file_model.setOption(QFileSystemModel.Option.DontWatchForChanges, True)
        self.file_model.setFilter(QDir.AllDirs | QDir.Files | QDir.NoDotAndDotDot)
        self.file_model.setNameFilters([f"*{extension}" for extension in sorted(AUDIO_EXTENSIONS)])
        self.file_model.setNameFilterDisables(False)
        self.file_model.setRootPath("")
        self._explorer_watcher = QFileSystemWatcher(self)
        self._explorer_watcher.directoryChanged.connect(self.queue_explorer_refresh)
        self._explorer_refresh_timer = QTimer(self)
        self._explorer_refresh_timer.setSingleShot(True)
        self._explorer_refresh_timer.setInterval(750)
        self._explorer_refresh_timer.timeout.connect(self.refresh_explorer_folder)
        self._explorer_last_refresh_at = 0.0
        self._explorer_expanded_paths = set()
        self._explorer_mode_switching = False
        self._explorer_restore_state = None
        self._explorer_restore_timer = QTimer(self)
        self._explorer_restore_timer.setSingleShot(True)
        self._explorer_restore_timer.setInterval(10000)
        self._explorer_restore_timer.timeout.connect(self.discard_explorer_restore_state)
        self.file_model.directoryLoaded.connect(self.restore_explorer_view_state)
        self.explorer = QTreeView()
        self.explorer.setModel(self.file_model)
        self.explorer.setRootIndex(QModelIndex())
        self.explorer.setHeaderHidden(True)
        self.explorer.setRootIsDecorated(True)
        self.explorer.setItemsExpandable(True)
        self.explorer.setExpandsOnDoubleClick(False)
        self.explorer.setUniformRowHeights(True)
        self.explorer.setIndentation(17)
        self.explorer.setTextElideMode(Qt.ElideNone)
        for column in (1, 2, 3):
            self.explorer.hideColumn(column)
        self.explorer.setDragEnabled(True)
        self.explorer.setDragDropMode(QTreeView.DragOnly)
        self.explorer.setSelectionMode(QTreeView.ExtendedSelection)
        self.explorer.expanded.connect(self.remember_explorer_expansion)
        self.explorer.collapsed.connect(self.forget_explorer_expansion)
        self.explorer.doubleClicked.connect(self.explorer_double_clicked)
        browser_layout.addWidget(self.explorer, 1)
        self.explorer_path.setMaximumHeight(24)
        self.explorer_path.setToolTip(translate("Pasta principal exibida no explorador; digite um caminho e pressione Enter"))
        browser_layout.addWidget(self.explorer_path)
        insert_button = QPushButton(translated_icon_label("➕ Adicionar seleção", "➕"))
        insert_button.setIcon(ui_icon("add"))
        insert_button.setToolTip(translate("Adiciona os arquivos de áudio selecionados à Now Playing"))
        insert_button.clicked.connect(self.add_explorer_selection)
        browser_layout.addWidget(insert_button)
        explorer_splitter.addWidget(browser_panel)

        log_panel = QWidget()
        log_panel.setMinimumHeight(160)
        log_layout = QVBoxLayout(log_panel)
        log_layout.setContentsMargins(0, 3, 0, 0)
        log_layout.setSpacing(3)
        log_heading = QLabel(translated_icon_label("📜 Histórico", "📜"))
        heading_font = log_heading.font()
        heading_font.setBold(True)
        log_heading.setFont(heading_font)
        log_layout.addWidget(log_heading)
        self.event_log = QTableWidget(0, 2)
        self.event_log.setHorizontalHeaderLabels([translate("Hora"), translate("Evento / título")])
        self.event_log.setColumnWidth(0, 68)
        self.event_log.horizontalHeader().setStretchLastSection(True)
        self.event_log.verticalHeader().hide()
        self.event_log.setSelectionBehavior(QTableWidget.SelectRows)
        self.event_log.setEditTriggers(QTableWidget.NoEditTriggers)
        self.event_log.setMinimumHeight(100)
        log_layout.addWidget(self.event_log)
        explorer_splitter.addWidget(log_panel)
        explorer_splitter.setSizes([330, 300])
        splitter.addWidget(explorer_panel)

        playlist_panel = QWidget()
        playlist_panel.setMinimumWidth(360)
        playlist_layout = QVBoxLayout(playlist_panel)
        self.playlist_layout = playlist_layout
        playlist_layout.setContentsMargins(0, 0, 0, 0)
        playlist_layout.addWidget(QLabel(translate("Now Playing")))
        toolbar = QGridLayout()
        for index, (label, handler) in enumerate([
                ("+ Áudio", self.add_files), ("+ Pasta", self.add_folder),
                ("Abrir", self.open_m3u), ("Salvar", self.save_m3u),
                ("↑", lambda: self.move_track(-1)), ("↓", lambda: self.move_track(1)),
                ("Remover", self.remove_track)]):
            button = QPushButton(translate(label))
            button.clicked.connect(handler)
            toolbar.addWidget(button, index // 4, index % 4)
        playlist_layout.addLayout(toolbar)
        self.playlist = PlaylistTable(self.add_audio_paths, self.commit_playlist_order,
                                      self.move_selected_tracks, self.remove_selected_tracks,
                                      restore_order=lambda: self.refresh_playlist(force=True))
        self.playlist.setHorizontalHeaderLabels([translate("Título"), translate("Artista"), translate("Álbum")])
        self.playlist.verticalHeader().setDefaultSectionSize(32)
        self.playlist.verticalHeader().setMinimumWidth(38)
        self.playlist.setColumnWidth(1, 115)
        self.playlist.setColumnWidth(2, 115)
        self.playlist.horizontalHeader().setStretchLastSection(True)
        self.playlist.setSelectionBehavior(QTableWidget.SelectRows)
        self.playlist.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.playlist.setToolTip(
            translate("Arraste para reordenar • Ctrl+A seleciona tudo • Delete remove • Ctrl+↑/↓ move a seleção"))
        self.playlist.setEditTriggers(QTableWidget.NoEditTriggers)
        self.playlist.doubleClicked.connect(self.play_selected)
        self.playlist.setContextMenuPolicy(Qt.CustomContextMenu)
        self.playlist.customContextMenuRequested.connect(self.playlist_menu)
        playlist_layout.addWidget(self.playlist)
        playlist_layout.addWidget(self.player_controls)
        self.prelisten_button = QPushButton(
            translated_icon_label("🎧 Pré-escutar seleção", "🎧"))
        self.prelisten_button.setIcon(ui_icon("headphones"))
        self.prelisten_button.setIconSize(QSize(20, 20))
        self.prelisten_button.clicked.connect(self.toggle_prelisten)
        playlist_layout.addWidget(self.prelisten_button)
        splitter.addWidget(playlist_panel)

        tabs = QTabWidget()
        # The many feature tabs have a wide combined size hint. Ignore that hint
        # so it does not force the queue and library panes into narrow columns.
        tabs.setMinimumWidth(300)
        tabs.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        tabs.setUsesScrollButtons(True)
        tabs.setElideMode(Qt.ElideRight)
        tabs.setIconSize(QSize(20, 20))
        schedule_page = QWidget()
        schedule_layout = QVBoxLayout(schedule_page)
        event_buttons = QHBoxLayout()
        for label, handler in [("Adicionar", self.add_event), ("Editar", self.edit_event),
                               ("Excluir", self.delete_event), ("Executar agora", self.run_event)]:
            button = QPushButton(translate(label))
            button.clicked.connect(handler)
            event_buttons.addWidget(button)
        schedule_layout.addLayout(event_buttons)
        self.schedule = QTableWidget(0, 6)
        self.schedule.setHorizontalHeaderLabels([
            translate("Ativo"), translate("Próxima execução"), translate("Repetição"),
            translate("Ação"), translate("Conteúdo"), translate("Último resultado"),
        ])
        self.schedule.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.schedule.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.schedule.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.schedule.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.schedule.horizontalHeader().setStretchLastSection(True)
        self.schedule.setSelectionBehavior(QTableWidget.SelectRows)
        self.schedule.setEditTriggers(QTableWidget.NoEditTriggers)
        schedule_layout.addWidget(self.schedule)
        tabs.addTab(schedule_page, ui_icon("scheduler"),
                    translated_icon_label("📅 Agendador", "📅"))

        cart_page = QWidget()
        cart_layout = QGridLayout(cart_page)
        self.cart_buttons = []
        for index in range(25):
            button = QPushButton(translate(f"Cart {index + 1}"))
            button.setMinimumHeight(68)
            button.clicked.connect(lambda checked=False, i=index: self.play_cart(i))
            button.setContextMenuPolicy(Qt.CustomContextMenu)
            button.customContextMenuRequested.connect(
                lambda point, i=index: self.cart_menu(i, point))
            cart_layout.addWidget(button, index // 5, index % 5)
            self.cart_buttons.append(button)
        tabs.addTab(cart_page, ui_icon("cart_wall"),
                    translated_icon_label("🎛️ Cart wall", "🎛️"))
        self.audio_inputs_panel = AudioInputsPanel(self.show_settings)
        self.audio_inputs_panel.input_toggled.connect(self.set_audio_input_active)
        inputs_scroll = QScrollArea()
        inputs_scroll.setWidgetResizable(True)
        inputs_scroll.setWidget(self.audio_inputs_panel)
        tabs.addTab(inputs_scroll, ui_icon("inputs"),
                    translated_icon_label("🎙 Entradas", "🎙"))
        self.broadcast_panel = BroadcastPanel(self)
        broadcast_scroll = QScrollArea()
        broadcast_scroll.setWidgetResizable(True)
        broadcast_scroll.setWidget(self.broadcast_panel)
        tabs.addTab(broadcast_scroll, ui_icon("broadcast"),
                    translated_icon_label("📡 Transmissão", "📡"))
        self.library_panel = LibraryPanel(self)
        tabs.addTab(self.library_panel, ui_icon("libraries"), translate("Biblioteca"))
        self.autodj_panel = AutoDJPanel(self)
        tabs.addTab(self.autodj_panel, ui_icon("autodj"),
                    translated_icon_label("🤖 AutoDJ", "🤖"))
        self.recording_panel = RecordingPanel(self)
        tabs.addTab(self.recording_panel, ui_icon("recording"),
                    translated_icon_label("⏺ Gravação", "⏺"))
        splitter.addWidget(tabs)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        splitter.setStretchFactor(2, 1)
        splitter.setSizes([260, 700, 300])
        self.build_menu_bar()
        self.statusBar().showMessage(translate("Pronto"))
        self.clock_timer = QTimer(self)
        self.clock_timer.timeout.connect(self.clock.update_time)
        self.clock_timer.timeout.connect(self.refresh_playback_display)
        self.clock_timer.timeout.connect(self.sync_discord_presence)
        self.clock_timer.start(1000)
        music_folder = QStandardPaths.writableLocation(QStandardPaths.MusicLocation)
        self.open_explorer_folder(
            music_folder if music_folder and Path(music_folder).is_dir() else str(Path.home()))

    def build_player_controls(self):
        panel = QWidget()
        panel.setMinimumHeight(76)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(3)
        selected_cover_row = QHBoxLayout()
        self.quick_microphone_button = QToolButton(panel)
        self.quick_microphone_button.setObjectName("quickMicrophoneButton")
        self.quick_microphone_button.setCheckable(True)
        self.quick_microphone_button.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.quick_microphone_button.setMinimumSize(90, 86)
        microphone_label = translated_icon_label("🎙 Microfone", "🎙")
        self.quick_microphone_button.setText(microphone_label)
        self.quick_microphone_button.setAccessibleName(microphone_label)
        self.quick_microphone_button.setToolTip(
            translate("Ativar ou desativar {channel} no master").format(
                channel=translate(INPUT_LABELS["microphone"])))
        self.quick_microphone_button.setIcon(ui_icon("microphone"))
        self.quick_microphone_button.setIconSize(QSize(38, 38))
        self.quick_microphone_button.toggled.connect(
            lambda checked: self.set_audio_input_active("microphone", checked))
        selected_cover_row.addWidget(self.quick_microphone_button)
        selected_cover_row.addStretch(1)
        self.selected_cover_art = CoverArtLabel(
            112, panel, "da faixa selecionada na Now Playing")
        selected_cover_row.addWidget(self.selected_cover_art)
        layout.addLayout(selected_cover_row)
        transport = QHBoxLayout()
        transport.setSpacing(4)
        transport_controls = [
            ("▶ Reproduzir", "▶", self.play_selected, ui_icon("play")),
            ("⏸ Pausar", "⏸", self.pause, ui_icon("pause")),
            ("⏹ Parar", "⏹", self.stop, ui_icon("stop")),
            ("⏭ Próxima", "⏭", self.next_track,
             ui_icon("next")),
        ]
        for label, marker, handler, icon in transport_controls:
            button = QPushButton(translated_icon_label(label, marker))
            button.setIcon(icon)
            button.setIconSize(QSize(22, 22))
            button.clicked.connect(handler)
            transport.addWidget(button)
        transport.addStretch(1)
        layout.addLayout(transport)
        volume_row = QHBoxLayout()
        volume_row.setSpacing(8)
        volume_row.addWidget(QLabel(translate("Master Ao Vivo")))
        self.master_live_volume_slider = QSlider(Qt.Horizontal)
        self.master_live_volume_slider.setObjectName("masterLiveVolumeSlider")
        self.master_live_volume_slider.setAccessibleName(translate("Volume do Master Ao Vivo"))
        self.master_live_volume_slider.setRange(0, 100)
        self.master_live_volume_slider.setValue(100)
        self.master_live_volume_slider.setFixedWidth(100)
        self.master_live_volume_slider.setToolTip(
            translate("Nível enviado à transmissão: música, Cart Wall, auxiliares e microfone. "
            "O Monitoramento também recebe este nível."))
        self.master_live_volume_slider.valueChanged.connect(self.set_master_live_volume)
        volume_row.addWidget(self.master_live_volume_slider)
        self.master_live_volume_label = QLabel(translate("100%"))
        volume_row.addWidget(self.master_live_volume_label)
        self.master_live_volume_slider.valueChanged.connect(
            lambda value: self.master_live_volume_label.setText(translate(f"{value}%")))
        volume_row.addSpacing(10)
        volume_row.addWidget(QLabel(translate("Monitoramento")))
        self.monitor_volume_slider = QSlider(Qt.Horizontal)
        self.monitor_volume_slider.setObjectName("monitorVolumeSlider")
        self.monitor_volume_slider.setAccessibleName(translate("Volume do Monitoramento"))
        self.monitor_volume_slider.setRange(0, 100)
        self.monitor_volume_slider.setValue(80)
        self.monitor_volume_slider.setFixedWidth(100)
        self.monitor_volume_slider.setToolTip(
            translate("Nível da escuta local pela saída de monitoramento. "
            "Ajustar este controle não altera a transmissão."))
        self.monitor_volume_slider.valueChanged.connect(self.set_monitor_volume)
        volume_row.addWidget(self.monitor_volume_slider)
        self.monitor_volume_label = QLabel(translate("80%"))
        volume_row.addWidget(self.monitor_volume_label)
        self.monitor_volume_slider.valueChanged.connect(
            lambda value: self.monitor_volume_label.setText(translate(f"{value}%")))
        volume_row.addStretch(1)
        layout.addLayout(volume_row)
        timeline = QHBoxLayout()
        self.position = QSlider(Qt.Horizontal)
        self.position.setRange(0, 0)
        self.position.sliderMoved.connect(self.seek_main_player)
        timeline.addWidget(self.position, 1)
        self.position_label = QLabel(translate("00:00 / 00:00"))
        timeline.addWidget(self.position_label)
        layout.addLayout(timeline)
        return panel

    @guarded
    def request_on_air_cover(self, path: str):
        self._discord_cover_version = ""
        self.on_air.cover_art.set_cover_image(None)
        self.broadcast.set_cover_art(None)
        if path:
            self.request_track_cover(path)

    def request_track_cover(self, path):
        override = self.music_library.read_metadata_override(path)
        if override.get("cover_data"):
            self.cover_art_loader.request(path, override["cover_data"], override["cover_mime"])
        else:
            self.cover_art_loader.request(path)

    @guarded
    def request_selected_cover(self):
        row = self.playlist.currentRow()
        item = self.playlist.item(row, 0) if row >= 0 else None
        path = str(item.data(Qt.UserRole) or "") if item else ""
        self.selected_cover_art.set_cover_image(None)
        if path:
            self.request_track_cover(path)

    @guarded
    def apply_cover_art(self, path: str, artwork):
        if not path:
            return
        current_path = getattr(self.on_air, "_track_path", "")
        if same_audio_path(current_path, path):
            image = artwork.image if artwork is not None else None
            self.on_air.cover_art.set_cover_image(image)
            self.broadcast.set_cover_art(
                artwork.data if artwork is not None else None,
                artwork.mime_type if artwork is not None else "")
            self._discord_cover_version = (
                hashlib.blake2s(artwork.data, digest_size=8).hexdigest()
                if artwork is not None else "")
            self.sync_discord_presence()

        row = self.playlist.currentRow()
        item = self.playlist.item(row, 0) if row >= 0 else None
        selected_path = str(item.data(Qt.UserRole) or "") if item else ""
        if same_audio_path(selected_path, path):
            self.selected_cover_art.set_cover_image(
                artwork.image if artwork is not None else None)

    @guarded
    def show_cover_preview(self, image, title: str = "Visualizar capa"):
        if image is None or image.isNull():
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(translate(title))
        apply_app_icon(dialog)
        available = self.screen().availableGeometry()
        max_width = max(200, min(900, available.width() - 80))
        max_height = max(200, min(800, available.height() - 140))
        pixmap = QPixmap.fromImage(image).scaled(
            max_width, max_height, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        layout = QVBoxLayout(dialog)
        preview = QLabel(dialog)
        preview.setAlignment(Qt.AlignCenter)
        preview.setPixmap(pixmap)
        layout.addWidget(preview)
        buttons = QDialogButtonBox(QDialogButtonBox.Close, dialog)
        translate_dialog_buttons(buttons)
        buttons.rejected.connect(dialog.accept)
        buttons.accepted.connect(dialog.accept)
        layout.addWidget(buttons)
        dialog.resize(pixmap.width() + 24, pixmap.height() + 64)
        dialog.exec()

    @guarded
    def set_player_controls_position(self, position):
        position = "top" if position == "top" else "bottom"
        self.main_layout.removeWidget(self.player_controls)
        self.playlist_layout.removeWidget(self.player_controls)
        if position == "top":
            self.main_layout.insertWidget(1, self.player_controls)
        else:
            self.playlist_layout.insertWidget(
                self.playlist_layout.indexOf(self.prelisten_button), self.player_controls)
        self.player_controls.show()
        self.player_controls_position = position

    def build_menu_bar(self):
        bar = self.menuBar()
        bar.setNativeMenuBar(False)

        def add(menu, label, handler, shortcut=None):
            action = QAction(translate(label), self)
            if shortcut:
                action.setShortcut(shortcut)
            action.triggered.connect(handler)
            menu.addAction(action)
            return action

        files = bar.addMenu(translate("&Arquivo"))
        add(files, "Adicionar áudio...", self.add_files, "Ctrl+O")
        add(files, "Adicionar pasta...", self.add_folder)
        add(files, "Abrir playlist...", self.open_m3u)
        add(files, "Salvar playlist...", self.save_m3u, "Ctrl+S")
        files.addSeparator()
        tray_action = add(files, "Ocultar na bandeja", self.hide_to_tray)
        tray_action.setEnabled(QSystemTrayIcon.isSystemTrayAvailable())
        add(files, "Sair", self.request_exit, "Ctrl+Q")

        playback = bar.addMenu(translate("&Reprodução"))
        add(playback, "Reproduzir / Pausar", self.toggle_playback, "Ctrl+Space")
        add(playback, "Próxima faixa", self.next_track, "Ctrl+Right")
        add(playback, "Parar", self.stop)

        transmission = bar.addMenu(translate("&Transmissão"))
        add(transmission, "Iniciar transmissão", self.broadcast_panel.start)
        add(transmission, "Parar transmissão", self.broadcast_panel.stop)

        preferences = bar.addMenu(translate("&Configurações"))
        add(preferences, "Preferências...", self.show_settings, "Ctrl+P")

        help_menu = bar.addMenu(translate("A&juda"))
        add(help_menu, "Manual do usuário", self.open_user_manual)
        help_menu.addSeparator()
        add(help_menu, f"Sobre o {APP_NAME}", self.show_about)

    @guarded
    def open_user_manual(self):
        if not USER_MANUAL_FILE.is_file():
            show_warning(
                self, translate("Manual não encontrado"),
                translate("O PDF do manual não está disponível. Reinstale ou atualize o RadioStudio."),
            )
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(USER_MANUAL_FILE))):
            show_warning(
                self, translate("Não foi possível abrir o manual"),
                translate("O sistema não encontrou um aplicativo padrão para arquivos PDF."),
            )

    @guarded
    def show_about(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(translate("Sobre"))
        apply_app_icon(dialog)
        dialog.setMinimumWidth(500)
        layout = QVBoxLayout(dialog)
        layout.setSpacing(12)

        logo = QLabel()
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pixmap = QPixmap(str(ABOUT_LOGO_FILE))
        if not pixmap.isNull():
            logo.setPixmap(pixmap.scaled(460, 150, Qt.AspectRatioMode.KeepAspectRatio,
                                         Qt.TransformationMode.SmoothTransformation))
            logo.setStyleSheet("background-color: #f3f6fa; border-radius: 6px; padding: 6px;")
            layout.addWidget(logo)

        heading = QLabel(
            translate(f"<b>{APP_NAME}</b><br>"
            f"<span style=\"color: #a8a8a8\">{APP_VERSION} · Automação de áudio para rádio</span>")
        )
        heading.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(heading)

        credits = QLabel(
            translate("Desenvolvido por <b>Raemi Labs</b><br>"
            "Autor: Raphael Cherfem Carlini<br>"
            "Apoiado e testado por Gabriel Sousa · "
            "<a href=\"mailto:contato@gabastt.shop\">contato@gabastt.shop</a><br>"
            "© 2026 Raemi Labs")
        )
        credits.setTextFormat(Qt.TextFormat.RichText)
        credits.setOpenExternalLinks(True)
        credits.setWordWrap(True)
        layout.addWidget(credits)

        project_row = QHBoxLayout()
        project_info = QToolButton(dialog)
        project_info.setAutoRaise(True)
        project_info.setIcon(ui_icon("info"))
        project_info.setToolTip(translate("Sobre o tipo de licença e o uso do código-fonte"))
        project_info.setAccessibleName(translate("Informações sobre a licença do projeto"))
        project_info.clicked.connect(
            lambda _checked=False: show_information(
                dialog, translate("Projeto source-available"),
                translate("O código-fonte está disponível para consulta e para os usos permitidos "
                "pela licença. O RadioStudio não é open source; uso comercial exige "
                "autorização e uma licença separada. Consulte o botão Licença para ver "
                "os termos completos."),
            )
        )
        project_row.addWidget(project_info, 0, Qt.AlignmentFlag.AlignTop)

        project_details = QLabel(
            translate("<b>Source-available:</b> código-fonte disponível sob licença própria; "
            "este projeto não é open source. Uso comercial exige licença separada.")
        )
        project_details.setTextFormat(Qt.TextFormat.RichText)
        project_details.setWordWrap(True)
        project_row.addWidget(project_details, 1)
        layout.addLayout(project_row)

        links = QLabel(
            translate("<b>Idiomas:</b> Português (Brasil), Inglês (EUA), Espanhol (México), "
            "Coreano, Japonês, Chinês Tradicional e Simplificado.<br>"
            f"<b>GitHub:</b> <a href=\"{PROJECT_REPOSITORY_URL}\">Repositório do projeto</a> · "
            f"<a href=\"{PROJECT_ISSUES_URL}\">relatar um problema</a><br>"
            "<b>Contato:</b> <a href=\"mailto:raphael@raemi.xyz\">raphael@raemi.xyz</a>")
        )
        links.setTextFormat(Qt.TextFormat.RichText)
        links.setOpenExternalLinks(True)
        links.setWordWrap(True)
        layout.addWidget(links)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        translate_dialog_buttons(buttons)
        buttons.rejected.connect(dialog.accept)
        buttons.accepted.connect(dialog.accept)
        button_row = QHBoxLayout()
        license_button = QPushButton(translate("Licença"), dialog)
        license_button.clicked.connect(lambda _checked=False: self.show_license(dialog))
        button_row.addWidget(license_button)
        button_row.addStretch(1)
        button_row.addWidget(buttons)
        layout.addLayout(button_row)
        dialog.exec()

    @guarded
    def show_license(self, parent=None):
        license_text = None
        source_license = Path(__file__).resolve().parents[2] / "LICENSE"
        for path in (LICENSE_FILE, source_license):
            try:
                license_text = path.read_text(encoding="utf-8")
                break
            except (OSError, UnicodeError):
                continue

        owner = parent or self
        if license_text is None:
            show_warning(
                owner, translate("Licença indisponível"),
                translate("Não foi possível carregar o arquivo de licença do programa."),
            )
            return

        license_dialog = QDialog(owner)
        license_dialog.setWindowTitle(translate("Licença"))
        apply_app_icon(license_dialog)
        license_dialog.setMinimumSize(720, 520)
        layout = QVBoxLayout(license_dialog)
        text_view = QPlainTextEdit(license_dialog)
        text_view.setReadOnly(True)
        text_view.setPlainText(license_text)
        layout.addWidget(text_view)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, license_dialog)
        translate_dialog_buttons(buttons)
        buttons.rejected.connect(license_dialog.accept)
        buttons.accepted.connect(license_dialog.accept)
        layout.addWidget(buttons)
        license_dialog.exec()

    @guarded
    def sync_discord_presence(self):
        if not self.discord_client_id or not self.discord_enabled:
            # Rich Presence is disabled by default. Skip player, path, and tag
            # work on every one-second UI tick until the user enables it.
            self._discord_track_signature = None
            self._discord_track_started_at = 0
            self._discord_was_paused = False
            if not self.discord_client_id:
                self.discord_presence.set_activity({})
            return

        main_state = self.player.playbackState()
        mix_state = self.mix_player.playbackState()
        use_mix = (self.mix_target_index >= 0 and self.mix_gain > self.main_gain
                   and mix_state in (QMediaPlayer.PlayingState, QMediaPlayer.PausedState))
        active_player = self.mix_player if use_mix else self.player
        active_state = mix_state if use_mix else main_state
        active_index = self.mix_target_index if use_mix else self.current_index
        playing = active_state == QMediaPlayer.PlayingState
        paused = active_state == QMediaPlayer.PausedState
        broadcasting = bool(self.broadcast.running)

        metadata = None
        if (self.discord_share_track and (playing or paused)
                and 0 <= active_index < len(self.tracks)):
            track_path = self.tracks[active_index]
            path_key = audio_path_key(track_path)
            metadata = self._discord_metadata_cache.get(path_key)
            if metadata is None:
                library = getattr(self, "music_library", None)
                getter = getattr(library, "metadata_for_track", None)
                metadata = getter(track_path) if callable(getter) else read_track_metadata(track_path)
                # Rich Presence is refreshed every second. Keep a small cache so
                # tag parsing and filesystem access happen once per track, not
                # once per UI tick. Queue edits and removals can visit many
                # tracks, so cap retained metadata to a few recent entries.
                if len(self._discord_metadata_cache) >= 8:
                    self._discord_metadata_cache.pop(next(iter(self._discord_metadata_cache)))
                self._discord_metadata_cache[path_key] = metadata
        if metadata:
            signature = (audio_path_key(metadata.path), active_index)
            position_ms = max(0, int(active_player.position()))
            self._discord_track_started_at = playback_start_timestamp(
                position_ms,
                previous_start=self._discord_track_started_at,
                force_reset=(signature != self._discord_track_signature
                             or playing and self._discord_was_paused),
            )
            self._discord_track_signature = signature
            self._discord_was_paused = paused
            start_time = self._discord_track_started_at
            if not playing:
                start_time = None
            duration_ms = max(0, int(active_player.duration()))
            duration_seconds = duration_ms / 1000 if duration_ms else metadata.duration
            end_time = (self._discord_track_started_at + int(duration_seconds)
                        if duration_seconds > 0 else None)
            title, artist = metadata.title, metadata.artist
        else:
            self._discord_track_signature = None
            self._discord_track_started_at = 0
            self._discord_was_paused = False
            start_time = end_time = None
            title = artist = ""

        activity = make_activity(
            title=title, artist=artist, album=metadata.album if metadata else "",
            station=self.station_metadata.get("name", "RadioStudio Python"),
            broadcasting=broadcasting, playing=playing, paused=paused,
            share_track=self.discord_share_track,
            public_url=self.discord_public_url,
            large_image=self.discord_large_image,
            cover_url=(self.discord_cover_url if self.discord_use_track_cover else ""),
            cover_version=self._discord_cover_version,
            activity_name=self.discord_activity_name,
            activity_type=self.discord_activity_type,
            status_display_type=self.discord_status_display_type,
            details_template=self.discord_details_template,
            state_template=self.discord_state_template,
            large_text=self.discord_large_text,
            button1_label=self.discord_button1_label,
            button2_label=self.discord_button2_label,
            button2_url=self.discord_button2_url,
            started_at=start_time, ends_at=end_time)
        self.discord_presence.set_activity(
            activity, urgent=True)

    @guarded
    def setup_tray(self):
        icon = app_icon()
        if icon.isNull():
            icon = ui_icon("play")
        self.setWindowIcon(icon)
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray_icon = QSystemTrayIcon(icon, self)
        self.tray_icon.setToolTip(APP_DISPLAY_NAME)
        tray_menu = QMenu(self)
        tray_menu.addAction(translate(f"Abrir {APP_NAME}"), self.restore_window)
        tray_menu.addSeparator()
        tray_menu.addAction(translate("Reproduzir / Pausar"), self.toggle_playback)
        tray_menu.addAction(translate("Próxima faixa"), self.next_track)
        tray_menu.addAction(translate("Parar"), self.stop)
        tray_menu.addSeparator()
        tray_menu.addAction(translate("Sair"), self.request_exit)
        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.activated.connect(self.tray_activated)
        self.tray_icon.show()
        QApplication.instance().setQuitOnLastWindowClosed(False)

    @guarded
    def tray_activated(self, reason):
        if reason == QSystemTrayIcon.DoubleClick:
            self.restore_window()

    @guarded
    def restore_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    @guarded
    def hide_to_tray(self):
        if self.tray_icon and self.tray_icon.isVisible():
            self.save_state()
            self.hide()

    @guarded
    def request_exit(self):
        self.is_quitting = True
        self.close()
