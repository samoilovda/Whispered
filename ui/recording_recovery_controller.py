"""Recordings that would otherwise be lost: found again at startup, and
asked about when the window closes while one is running.

A crash or a disk error leaves ``REC_….wav.part`` / ``REC_….partial.wav``;
closing the window used to leave a finished WAV that nothing pointed to.
The files are only ever offered for the queue — never deleted, and nothing
starts on its own.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Optional

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QMessageBox

from config import get_config, save_config
from core import recording_recovery as recovery
from core.i18n import tr, tr_count
from core.logger import get_logger
from ui.toast import show_toast
from utils import format_duration

if TYPE_CHECKING:
    from ui.main_window import MainWindow

logger = get_logger(__name__)

_LISTED = 8     # recordings named in the message; the rest are only counted


class RecordingRecoveryController:
    def __init__(self, host: "MainWindow") -> None:
        self._host = host
        self.dialog: Optional[QMessageBox] = None
        self._closing = False

    def shutdown(self) -> None:
        """Shutdownable (ui/shutdownable.py): an unanswered offer means
        "later" and must not outlive the window."""
        self._closing = True
        if self.dialog is not None:
            self.dialog.close()

    # ------------------------------------------------------------ startup

    def offer(self) -> None:
        """Offer what earlier sessions recorded and never processed."""
        if self.dialog is not None or self._closing:
            return
        try:
            from core.history import get_history_store

            known = get_history_store().known_sources()
            found = recovery.find_unprocessed(known, set(get_config().recordings_dismissed))
        except Exception as exc:  # noqa: BLE001 - startup goes on; the files stay where they are
            logger.warning("Could not look for unprocessed recordings: %s", exc)
            return
        if not found:
            return
        lines = [f"{path.name} — {format_duration(recovery.audio_seconds(path))}"
                 for path in found[:_LISTED]]
        if len(found) > _LISTED:
            lines.append("…")
        box = QMessageBox(self._host)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(tr("recovery_title"))
        box.setText(tr_count("recovery_found", len(found)))
        box.setInformativeText("\n".join([*lines, "", str(found[0].parent)]))
        add = box.addButton(tr("recovery_add"), QMessageBox.ButtonRole.AcceptRole)
        later = box.addButton(tr("recording_offer_later"), QMessageBox.ButtonRole.RejectRole)
        never = box.addButton(tr("recording_offer_dismiss"), QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(add)
        box.setEscapeButton(later)

        def closed(_result: int) -> None:
            self.dialog = None
            clicked = box.clickedButton()
            box.deleteLater()
            if clicked is add:
                self.add_to_queue(found)
            elif clicked is never:
                self.dismiss(found)

        box.finished.connect(closed)
        box.setWindowModality(Qt.WindowModality.NonModal)
        self.dialog = box
        box.show()

    def add_to_queue(self, found: "list[Path]") -> None:
        paths = []
        for path in found:
            if path.name.endswith(recovery.PART_SUFFIX):
                kept = recovery.keep_partial(path)
                if kept is None or kept.endswith(recovery.PART_SUFFIX):
                    continue        # not readable as audio yet; offered again next time
                paths.append(kept)
            else:
                paths.append(str(path))
        host = self._host
        if host.batch_panel.add_files(paths):
            host.status_bar.show_queue(True)
            show_toast(host, tr("recovery_added"), kind="info")

    def dismiss(self, found: "list[Path]") -> None:
        """"Don't offer": remember the names. The files stay in the folder."""
        cfg = get_config()
        cfg.recordings_dismissed = sorted({*cfg.recordings_dismissed, *(p.name for p in found)})
        save_config()

    # ------------------------------------------------------------ closing

    def finish_before_close(self) -> bool:
        """Closing during a recording: ask, then save it to the queue.
        False = keep the window open and go on recording."""
        host = self._host
        if not host.recorder_widget.is_recording():
            return True
        reply = QMessageBox.question(
            host, tr("recovery_close_title"), tr("recovery_close_text"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return False
        path = host.recorder_widget.finish_recording()
        if path:
            host.batch_panel.add_files([path])
        return True
