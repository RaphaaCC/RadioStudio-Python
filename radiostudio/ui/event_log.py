"""Event Log operations for the main window."""

import logging
import os

from ._shared import *
from ..runtime_safety import guarded
from ..i18n import translate
from .icons import ui_icon


MAX_EVENT_MESSAGE_CHARS = 8192
MAX_EVENT_LOG_READ_BYTES = 2_100_000


class EventLogMixin:
    @guarded
    def append_event_row(self, timestamp: str, kind: str, message: str):
        display_message = translate(message)
        if self.event_log.rowCount() >= MAX_LOG_ROWS:
            self.event_log.removeRow(0)
        row = self.event_log.rowCount()
        self.event_log.insertRow(row)
        for column, value in enumerate((timestamp[11:19], display_message)):
            item = QTableWidgetItem(value)
            if column == 1:
                if kind == "music":
                    item.setIcon(ui_icon("autodj"))
                elif kind in {"connected", "disconnected"}:
                    item.setIcon(ui_icon("broadcast"))
                elif kind == "error":
                    item.setIcon(ui_icon("warning"))
            item.setToolTip(translate(f"{timestamp}\n{display_message}"))
            item.setData(Qt.UserRole, kind)
            self.color_event_item(item, kind)
            self.event_log.setItem(row, column, item)
        self.event_log.scrollToBottom()

    @guarded
    def color_event_item(self, item: QTableWidgetItem, kind: str,
                         scheme=None):
        if scheme is None:
            scheme = QApplication.instance().styleHints().colorScheme()
        if scheme == Qt.ColorScheme.Unknown:
            window = QApplication.instance().palette().color(QPalette.Window)
            dark = window.lightness() < 128
        else:
            dark = scheme == Qt.ColorScheme.Dark
        colors = ({"connected": "#75d8a6", "error": "#ff8a80"} if dark else
                  {"connected": "#067647", "error": "#b42318"})
        if kind in colors:
            item.setForeground(QColor(colors[kind]))
        else:
            item.setData(Qt.ForegroundRole, None)

    @guarded
    def refresh_event_colors(self, scheme):
        for row in range(self.event_log.rowCount()):
            for column in range(self.event_log.columnCount()):
                item = self.event_log.item(row, column)
                if item:
                    self.color_event_item(item, item.data(Qt.UserRole), scheme)

    @guarded
    def load_event_log(self):
        path = APP_DIR / "events.jsonl"
        rotated_paths = [path.with_name(path.name + f".{index}")
                         for index in range(4, 0, -1)]
        if not path.is_file() and not any(item.is_file() for item in rotated_paths):
            return
        try:
            for log_path in (*rotated_paths, path):
                if not log_path.is_file():
                    continue
                try:
                    with log_path.open("rb") as source:
                        source.seek(0, os.SEEK_END)
                        start = max(0, source.tell() - MAX_EVENT_LOG_READ_BYTES)
                        source.seek(start)
                        tail = source.read(MAX_EVENT_LOG_READ_BYTES)
                except OSError:
                    logging.getLogger("radiostudio").warning(
                        "Não foi possível ler o segmento %s do histórico de eventos",
                        log_path.name, exc_info=True)
                    continue
                if start:
                    # The first bytes can begin in the middle of a UTF-8 record.
                    _partial, separator, tail = tail.partition(b"\n")
                    if not separator:
                        tail = b""
                for line in deque(tail.splitlines(), maxlen=MAX_LOG_ROWS):
                    try:
                        entry = json.loads(line.decode("utf-8"))
                        if not isinstance(entry, dict):
                            continue
                        timestamp = entry.get("time")
                        kind = entry.get("kind")
                        message = entry.get("message")
                        if not all(isinstance(value, str)
                                   for value in (timestamp, kind, message)):
                            continue
                        if len(timestamp) > 128 or len(kind) > 64:
                            continue
                        self.append_event_row(timestamp, kind,
                                              message[:MAX_EVENT_MESSAGE_CHARS])
                    except (UnicodeDecodeError, ValueError, KeyError, TypeError, RecursionError):
                        continue
        except OSError:
            logging.getLogger("radiostudio").exception(
                "Não foi possível carregar o histórico de eventos")

    @guarded
    def log_event(self, kind: str, message: str):
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        message = str(message)
        if len(message) > MAX_EVENT_MESSAGE_CHARS:
            message = message[:MAX_EVENT_MESSAGE_CHARS] + "…"
        self.append_event_row(timestamp, kind, message)
        try:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            path = APP_DIR / "events.jsonl"
            try:
                if path.stat().st_size > 2_000_000:
                    oldest = path.with_name(path.name + ".4")
                    oldest.unlink(missing_ok=True)
                    for index in range(3, 0, -1):
                        source = path.with_name(path.name + f".{index}")
                        if source.exists():
                            os.replace(source, path.with_name(path.name + f".{index + 1}"))
                    os.replace(path, path.with_name(path.name + ".1"))
            except OSError:
                # Rotation is best-effort; the current event is still useful.
                pass
            with path.open("a", encoding="utf-8") as destination:
                destination.write(json.dumps({"time": timestamp, "kind": kind,
                                              "message": message}, ensure_ascii=False) + "\n")
        except OSError:
            logging.getLogger("radiostudio").exception(
                "Não foi possível gravar o histórico de eventos")
            self.statusBar().showMessage(translate("Não foi possível gravar o histórico no disco"))
