"""
Draggable overlay button — lets the user return to the branch launcher at any time.

The widget is its own button: paintEvent draws it, mouse events handle both
dragging and click-to-confirm.  Position is persisted via QSettings so it
survives restarts.  A short press triggers the confirmation dialog; any movement
past the drag threshold turns the event into a drag.
"""
from __future__ import annotations

from PyQt6 import QtCore, QtGui, QtWidgets

RETURN_EXIT_CODE = 100

_SIZE = 52          # square width/height in px
_MARGIN = 10        # default margin from parent edge
_DRAG_THRESHOLD = 8  # manhattan-length pixels before drag begins

_DIALOG_STYLE = """
QWidget {
    background-color: #1c1c1c;
    color: #e0e0e0;
    font-size: 14px;
}
QLabel {
    color: #e0e0e0;
    font-size: 15px;
    padding: 4px 0;
}
QPushButton {
    background-color: #2e2e2e;
    color: #e0e0e0;
    border: 1px solid #444444;
    border-radius: 6px;
    padding: 10px 24px;
    font-size: 14px;
    min-height: 44px;
    min-width: 110px;
}
QPushButton:pressed             { background-color: #1a1a1a; }
QPushButton#confirm_btn         { background-color: #0057b8; color: #ffffff; border: none; }
QPushButton#confirm_btn:pressed { background-color: #004496; }
"""


class LauncherOverlay(QtWidgets.QWidget):
    """Draggable floating button that exits BlocksScreen back to the launcher."""

    def __init__(self, parent: QtWidgets.QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedSize(_SIZE, _SIZE)

        # Drag state
        self._drag_offset = QtCore.QPoint()
        self._press_pos = QtCore.QPoint()
        self._drag_active = False
        self._pressed = False

        self._settings = QtCore.QSettings("BlocksScreen", "LauncherOverlay")

        # Re-raise above siblings whenever a child-polished event fires on parent
        parent.installEventFilter(self)

    # ── Positioning ───────────────────────────────────────────────────────────

    def reposition(self) -> None:
        """Apply saved position (or default bottom-left) and raise above siblings."""
        parent = self.parentWidget()
        if parent is None:
            return
        default_x = _MARGIN
        default_y = max(0, parent.height() - _SIZE - _MARGIN)
        x = int(self._settings.value("x", default_x))
        y = int(self._settings.value("y", default_y))
        # Clamp so it stays within parent bounds after any resize
        x = max(0, min(x, parent.width() - _SIZE))
        y = max(0, min(y, parent.height() - _SIZE))
        self.move(x, y)
        self.raise_()

    def _save_position(self) -> None:
        self._settings.setValue("x", self.x())
        self._settings.setValue("y", self.y())

    # ── Z-order: always on top ────────────────────────────────────────────────

    def eventFilter(self, obj: QtCore.QObject, event: QtCore.QEvent) -> bool:
        if obj is self.parentWidget() and event.type() in (
            QtCore.QEvent.Type.ChildPolished,
            QtCore.QEvent.Type.ChildAdded,
        ):
            QtCore.QTimer.singleShot(0, self.raise_)
        return False

    # ── Mouse events (drag + click) ───────────────────────────────────────────

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() != QtCore.Qt.MouseButton.LeftButton:
            return
        self._press_pos = event.position().toPoint()
        self._drag_offset = event.position().toPoint()
        self._drag_active = False
        self._pressed = True
        self.update()

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        if not (event.buttons() & QtCore.Qt.MouseButton.LeftButton):
            return
        delta = event.position().toPoint() - self._press_pos
        if not self._drag_active and delta.manhattanLength() > _DRAG_THRESHOLD:
            self._drag_active = True

        if self._drag_active:
            parent = self.parentWidget()
            if parent is None:
                return
            global_pt = event.globalPosition().toPoint()
            new_pos = parent.mapFromGlobal(global_pt) - self._drag_offset
            new_pos.setX(max(0, min(new_pos.x(), parent.width() - _SIZE)))
            new_pos.setY(max(0, min(new_pos.y(), parent.height() - _SIZE)))
            self.move(new_pos)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() != QtCore.Qt.MouseButton.LeftButton:
            return
        self._pressed = False
        self.update()
        if self._drag_active:
            self._save_position()
        else:
            self._confirm_dialog()
        self._drag_active = False

    # ── Confirmation dialog ───────────────────────────────────────────────────

    def _confirm_dialog(self) -> None:
        parent = self.parentWidget()

        dlg = QtWidgets.QDialog(parent)
        dlg.setWindowFlags(
            QtCore.Qt.WindowType.FramelessWindowHint
            | QtCore.Qt.WindowType.Dialog
        )
        dlg.setStyleSheet(_DIALOG_STYLE)
        dlg.setFixedSize(360, 170)

        msg = QtWidgets.QLabel("Return to Launcher?\nThis will end the current session.")
        msg.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        msg.setWordWrap(True)

        confirm = QtWidgets.QPushButton("Return to Launcher")
        confirm.setObjectName("confirm_btn")
        confirm.clicked.connect(dlg.accept)

        stay = QtWidgets.QPushButton("Stay")
        stay.clicked.connect(dlg.reject)

        btn_row = QtWidgets.QHBoxLayout()
        btn_row.setSpacing(12)
        btn_row.addWidget(stay)
        btn_row.addWidget(confirm)

        layout = QtWidgets.QVBoxLayout(dlg)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(18)
        layout.addWidget(msg)
        layout.addLayout(btn_row)

        if parent is not None:
            g = parent.geometry()
            dlg.move(
                g.x() + (g.width() - dlg.width()) // 2,
                g.y() + (g.height() - dlg.height()) // 2,
            )

        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            QtWidgets.QApplication.exit(RETURN_EXIT_CODE)

    # ── Painting ──────────────────────────────────────────────────────────────

    def paintEvent(self, event: QtGui.QPaintEvent | None) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)

        rect = self.rect().adjusted(2, 2, -2, -2)

        if self._pressed and not self._drag_active:
            bg = QtGui.QColor(0, 87, 184, 210)
            border = QtGui.QColor(0, 100, 200, 220)
            icon_color = QtGui.QColor(255, 255, 255, 230)
        else:
            bg = QtGui.QColor(28, 28, 28, 200)
            border = QtGui.QColor(60, 60, 60, 200)
            icon_color = QtGui.QColor(110, 110, 110, 220)

        p.setBrush(QtGui.QBrush(bg))
        p.setPen(QtGui.QPen(border, 1))
        p.drawRoundedRect(rect, 8, 8)

        p.setPen(icon_color)
        font = QtGui.QFont()
        font.setPixelSize(20)
        p.setFont(font)
        p.drawText(rect, QtCore.Qt.AlignmentFlag.AlignCenter, "⬡")

        p.end()
