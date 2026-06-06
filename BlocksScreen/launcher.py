#!/usr/bin/env python3
"""
BlocksScreen Launcher — git branch selector that runs before the main app.

Flow:
  1. This window is shown first.
  2. User picks a branch (local or remote), optionally fetches / pulls.
  3. User clicks Launch → git checkout → QProcess starts BlocksScreen.
  4. This window hides.
  5. When BlocksScreen exits:
       exit code 100  → show this window again  (user pressed "Return to Launcher")
       crash          → show this window again  (retry with different branch)
       any other code → propagate to caller / systemd
"""
from __future__ import annotations

import configparser
import logging
import pathlib
import subprocess
import sys
from typing import Callable, Optional

from PyQt6 import QtCore, QtGui, QtWidgets
from PyQt6.QtWidgets import QScroller

from configfile import get_configparser

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
MAIN_SCRIPT = str(pathlib.Path(__file__).resolve().parent / "BlocksScreen.py")
RETURN_EXIT_CODE = 100

# Config file is searched here in order; first match wins.
_CONFIG_SEARCH = [
    pathlib.Path.home() / "printer_data" / "config" / "BlocksScreen.cfg",
    REPO_DIR / "BlocksScreen.cfg",
]

logger = logging.getLogger("launcher")

STYLESHEET = """
QWidget {
    background-color: #1c1c1c;
    color: #e0e0e0;
    font-family: "Roboto", "Noto Sans", "Arial", sans-serif;
    font-size: 14px;
}
QLabel#title {
    font-size: 22px;
    font-weight: bold;
    color: #ffffff;
    padding-bottom: 6px;
}
QLabel#section_header {
    font-size: 11px;
    color: #666666;
    padding: 4px 0 2px 4px;
    letter-spacing: 1px;
}
QLabel#selected_label {
    font-size: 12px;
    color: #aaaaaa;
    padding: 6px 0;
}
QLabel#status_label {
    font-size: 12px;
    color: #888888;
    padding: 2px 0;
}
QListWidget {
    background-color: #252525;
    border: 1px solid #383838;
    border-radius: 6px;
    outline: none;
}
QListWidget::item {
    padding: 11px 14px;
    border-bottom: 1px solid #2e2e2e;
}
QListWidget::item:last {
    border-bottom: none;
}
QListWidget::item:selected {
    background-color: #0057b8;
    color: #ffffff;
}
QListWidget::item:hover:!selected {
    background-color: #2a2a2a;
}
QPushButton {
    background-color: #2e2e2e;
    color: #e0e0e0;
    border: 1px solid #444444;
    border-radius: 6px;
    padding: 10px 18px;
    font-size: 13px;
    min-height: 42px;
}
QPushButton:pressed {
    background-color: #1a1a1a;
}
QPushButton:disabled {
    color: #555555;
    border-color: #2e2e2e;
    background-color: #222222;
}
QPushButton#launch_btn {
    background-color: #0057b8;
    color: #ffffff;
    font-weight: bold;
    font-size: 15px;
    border: none;
    min-height: 50px;
}
QPushButton#launch_btn:pressed  { background-color: #004496; }
QPushButton#launch_btn:disabled { background-color: #1a3a6e; color: #555555; }
QTextEdit {
    background-color: #111111;
    color: #999999;
    border: 1px solid #383838;
    border-radius: 4px;
    font-family: monospace;
    font-size: 11px;
    padding: 4px;
}
QScrollBar:vertical {
    background: #1c1c1c;
    width: 6px;
    border: none;
}
QScrollBar::handle:vertical {
    background: #444444;
    border-radius: 3px;
    min-height: 20px;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
QLineEdit {
    background-color: #252525;
    color: #e0e0e0;
    border: 1px solid #444444;
    border-radius: 6px;
    padding: 6px 10px;
    font-size: 14px;
    min-height: 40px;
    selection-background-color: #0057b8;
}
QLineEdit:focus { border-color: #0057b8; }
"""


# ─────────────────────────────────────────────────────────────────────────────
# Git helpers
# ─────────────────────────────────────────────────────────────────────────────

def _git_sync(*args: str, cwd: pathlib.Path = REPO_DIR, timeout: int = 10) -> tuple[int, str, str]:
    """Run a git command synchronously. Returns (returncode, stdout, stderr)."""
    r = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def get_branches() -> tuple[list[str], list[str], str]:
    """Return (local_branches, remote_only_branches, current_branch).

    remote_only_branches are remote tracking refs that have no local counterpart.
    """
    _, local_out, _ = _git_sync("branch", "--format=%(refname:short)")
    _, remote_out, _ = _git_sync("branch", "-r", "--format=%(refname:short)")
    _, current, _ = _git_sync("branch", "--show-current")

    local = [b.strip() for b in local_out.splitlines() if b.strip()]
    local_set = set(local)

    remote_only: list[str] = []
    for b in remote_out.splitlines():
        b = b.strip()
        if not b or b.endswith("/HEAD"):
            continue
        short = b.split("/", 1)[-1]
        if short not in local_set:
            remote_only.append(b)

    return local, remote_only, current.strip()


# ─────────────────────────────────────────────────────────────────────────────
# Launcher config — extra remotes
# ─────────────────────────────────────────────────────────────────────────────

def _read_launcher_cfg() -> configparser.ConfigParser:
    """Read BlocksScreen.cfg from all found locations (repo + user config).

    Files are read in order: repo file first (base), user config file second
    (overrides).  Both are merged so neither shadows the other.
    """
    cfg = configparser.ConfigParser()
    # reversed: repo first, user config second — user overrides repo defaults
    found = [str(p) for p in reversed(_CONFIG_SEARCH) if p.exists()]
    if found:
        cfg.read(found)
        logger.debug("Launcher config read from: %s", ", ".join(found))
    return cfg


# ─────────────────────────────────────────────────────────────────────────────
# Background git worker
# ─────────────────────────────────────────────────────────────────────────────

class GitWorker(QtCore.QThread):
    """Run a git command in a background thread, streaming output line by line."""

    line_output: QtCore.pyqtSignal = QtCore.pyqtSignal(str)
    finished_ok: QtCore.pyqtSignal = QtCore.pyqtSignal()
    finished_err: QtCore.pyqtSignal = QtCore.pyqtSignal(str)

    def __init__(self, args: list[str], cwd: pathlib.Path = REPO_DIR) -> None:
        super().__init__()
        self._args = args
        self._cwd = cwd

    def run(self) -> None:
        try:
            proc = subprocess.Popen(
                ["git", *self._args],
                cwd=self._cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                self.line_output.emit(line.rstrip())
            proc.wait()
            if proc.returncode == 0:
                self.finished_ok.emit()
            else:
                self.finished_err.emit(f"exit {proc.returncode}")
        except Exception as exc:
            self.finished_err.emit(str(exc))


# ─────────────────────────────────────────────────────────────────────────────
# Launcher window
# ─────────────────────────────────────────────────────────────────────────────

class LauncherWindow(QtWidgets.QWidget):
    """Branch selector and BlocksScreen launcher."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("BlocksScreen Launcher")
        self.setFixedSize(800, 480)
        self.setWindowFlags(QtCore.Qt.WindowType.FramelessWindowHint)

        self._selected: Optional[str] = None
        self._worker: Optional[GitWorker] = None
        self._process: Optional[QtCore.QProcess] = None

        self._build_ui()
        self._refresh_branches()
        self._load_server_display()
        # Apply [launcher] config remotes after the event loop starts
        QtCore.QTimer.singleShot(100, self._startup_config_remotes)

    # ── UI construction ───────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QtWidgets.QHBoxLayout(self)
        root.setContentsMargins(24, 20, 20, 20)
        root.setSpacing(20)

        # Left column – branch list
        left = QtWidgets.QVBoxLayout()
        left.setSpacing(6)

        title = QtWidgets.QLabel("BlocksScreen Launcher")
        title.setObjectName("title")
        left.addWidget(title)

        self._branch_list = QtWidgets.QListWidget()
        self._branch_list.setSpacing(1)
        self._branch_list.setVerticalScrollMode(
            QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel
        )
        self._branch_list.itemClicked.connect(self._on_item_clicked)
        QScroller.grabGesture(
            self._branch_list.viewport(),
            QScroller.ScrollerGestureType.LeftMouseButtonGesture,
        )
        left.addWidget(self._branch_list, stretch=1)

        self._status_label = QtWidgets.QLabel("Select a branch to continue.")
        self._status_label.setObjectName("status_label")
        self._status_label.setWordWrap(True)
        left.addWidget(self._status_label)

        root.addLayout(left, stretch=6)

        # Right column – actions + log
        right = QtWidgets.QVBoxLayout()
        right.setSpacing(8)

        self._selected_label = QtWidgets.QLabel("No branch selected")
        self._selected_label.setObjectName("selected_label")
        self._selected_label.setWordWrap(True)
        right.addWidget(self._selected_label)

        # ── Server IP ─────────────────────────────────────────────────────────
        srv_frame = QtWidgets.QFrame()
        srv_frame.setStyleSheet(
            "QFrame { border: 1px solid #383838; border-radius: 6px; }"
        )
        srv_row = QtWidgets.QHBoxLayout(srv_frame)
        srv_row.setContentsMargins(10, 6, 6, 6)
        srv_row.setSpacing(6)

        srv_lbl = QtWidgets.QLabel("Server")
        srv_lbl.setStyleSheet("color: #666666; font-size: 11px; border: none;")
        srv_row.addWidget(srv_lbl)

        self._server_display = QtWidgets.QLabel("—")
        self._server_display.setStyleSheet(
            "color: #4fc3f7; font-size: 12px; border: none;"
        )
        srv_row.addWidget(self._server_display, stretch=1)

        srv_edit_btn = QtWidgets.QPushButton("Edit")
        srv_edit_btn.setFixedWidth(54)
        srv_edit_btn.setMinimumHeight(34)
        srv_edit_btn.setStyleSheet(
            "QPushButton { border: none; background: #2e2e2e; border-radius: 4px; }"
            "QPushButton:pressed { background: #1a1a1a; }"
        )
        srv_edit_btn.clicked.connect(self._edit_server)
        srv_row.addWidget(srv_edit_btn)

        right.addWidget(srv_frame)

        right.addSpacing(4)

        self._fetch_btn = QtWidgets.QPushButton("Fetch Remote")
        self._fetch_btn.clicked.connect(self._do_fetch)
        right.addWidget(self._fetch_btn)

        self._pull_btn = QtWidgets.QPushButton("Update Branch (Pull)")
        self._pull_btn.setEnabled(False)
        self._pull_btn.clicked.connect(self._do_pull)
        right.addWidget(self._pull_btn)

        self._refresh_btn = QtWidgets.QPushButton("Refresh List")
        self._refresh_btn.clicked.connect(self._refresh_branches)
        right.addWidget(self._refresh_btn)

        right.addStretch()

        self._log = QtWidgets.QTextEdit()
        self._log.setReadOnly(True)
        self._log.setMaximumHeight(90)
        right.addWidget(self._log)

        self._launch_btn = QtWidgets.QPushButton("Launch")
        self._launch_btn.setObjectName("launch_btn")
        self._launch_btn.setEnabled(False)
        self._launch_btn.clicked.connect(self._do_launch)
        right.addWidget(self._launch_btn)

        root.addLayout(right, stretch=4)

    # ── Branch list population ────────────────────────────────────────────────

    def _refresh_branches(self) -> None:
        """Reload branch list from git."""
        self._branch_list.clear()
        try:
            local, remote_only, current = get_branches()
        except Exception as exc:
            self._append_log(f"Error reading branches: {exc}")
            return

        def _header(text: str) -> None:
            item = QtWidgets.QListWidgetItem(text)
            item.setFlags(QtCore.Qt.ItemFlag.NoItemFlags)
            item.setForeground(QtGui.QColor("#666666"))
            f = item.font()
            f.setPointSize(10)
            item.setFont(f)
            self._branch_list.addItem(item)

        def _branch(store_name: str, display: str, is_current: bool) -> None:
            mark = "  ✓  " if is_current else "      "
            item = QtWidgets.QListWidgetItem(f"{mark}{display}")
            item.setData(QtCore.Qt.ItemDataRole.UserRole, store_name)
            if is_current:
                f = item.font()
                f.setBold(True)
                item.setFont(f)
                item.setForeground(QtGui.QColor("#4fc3f7"))
                self._branch_list.addItem(item)
                self._branch_list.setCurrentItem(item)
                self._select(store_name)
            else:
                self._branch_list.addItem(item)

        if local:
            _header("  LOCAL")
            for b in local:
                _branch(b, b, b == current)

        if remote_only:
            _header("  REMOTE  (not checked out)")
            for b in remote_only:
                short = b.split("/", 1)[-1]
                _branch(b, short, False)

    def _on_item_clicked(self, item: QtWidgets.QListWidgetItem) -> None:
        name: Optional[str] = item.data(QtCore.Qt.ItemDataRole.UserRole)
        if name is None:
            return
        self._select(name)

    def _select(self, name: str) -> None:
        self._selected = name
        display = name.split("/", 1)[-1] if "/" in name else name
        self._selected_label.setText(f"Selected:\n{display}")
        self._launch_btn.setEnabled(True)
        # Pull only makes sense for checked-out local branches
        self._pull_btn.setEnabled("/" not in name)

    # ── Log helpers ───────────────────────────────────────────────────────────

    def _append_log(self, text: str) -> None:
        self._log.append(text)
        sb = self._log.verticalScrollBar()
        sb.setValue(sb.maximum())

    # ── Git operations ────────────────────────────────────────────────────────

    def _set_busy(self, busy: bool) -> None:
        for btn in (self._fetch_btn, self._pull_btn, self._refresh_btn, self._launch_btn):
            btn.setEnabled(not busy)
        if not busy and self._selected:
            self._select(self._selected)

    def _run_git(
        self,
        args: list[str],
        on_ok: Callable,
        label: str,
        on_err: Optional[Callable] = None,
    ) -> None:
        if self._worker and self._worker.isRunning():
            return
        self._append_log(f"$ git {' '.join(args)}")
        self._status_label.setText(f"{label}…")
        self._set_busy(True)
        self._worker = GitWorker(args)
        self._worker.line_output.connect(self._append_log)
        self._worker.finished_ok.connect(lambda: self._git_done(True, on_ok))
        self._worker.finished_err.connect(
            lambda err: self._git_done(False, on_err or (lambda: None), err)
        )
        self._worker.start()

    def _git_done(self, ok: bool, callback: Callable, err: str = "") -> None:
        self._set_busy(False)
        if ok:
            self._status_label.setText("Done.")
        else:
            self._status_label.setText(f"Error: {err}")
            self._append_log(f"Error: {err}")
        callback()  # always call — on_err defaults to lambda: None

    # ── Startup: apply [launcher] config remotes ──────────────────────────────

    def _startup_config_remotes(self) -> None:
        """Add/update git remotes declared in [launcher] config, then fetch them.

        Reads both the repo-root BlocksScreen.cfg and the user's
        ~/printer_data/config/BlocksScreen.cfg, merging them so remotes can be
        declared in either place.  Any remote_<name> key that is new or has a
        changed URL is synced; then git fetch --all runs so the branches appear
        in the list immediately.
        """
        cfg = _read_launcher_cfg()
        if "launcher" not in cfg:
            return

        changed: list[str] = []
        for key, url in cfg["launcher"].items():
            if not key.startswith("remote_"):
                continue
            name = key[len("remote_"):].strip()
            url = url.strip()
            if not name or not url:
                continue

            rc, current_url, _ = _git_sync("remote", "get-url", name)
            if rc == 0:
                if current_url != url:
                    _git_sync("remote", "set-url", name, url)
                    self._append_log(f"Remote '{name}' URL updated → {url}")
                    changed.append(name)
                # Remote already correct — still need to fetch it so branches show
            else:
                _git_sync("remote", "add", name, url)
                self._append_log(f"Remote '{name}' added → {url}")
                changed.append(name)

        if cfg["launcher"].items():
            # Always fetch so branches from config-declared remotes appear in list
            self._run_git(
                ["fetch", "--all", "--prune"],
                self._refresh_branches,
                "Fetching configured remotes",
                on_err=self._refresh_branches,  # refresh even on network error
            )

    # ── Server IP editor ──────────────────────────────────────────────────────

    def _load_server_display(self) -> None:
        """Read host/port from config and update the server display label."""
        cfg = _read_launcher_cfg()
        host = cfg.get("server", "host", fallback="localhost")
        port = cfg.get("server", "port", fallback="7125")
        self._server_display.setText(f"{host}:{port}")

    def _edit_server(self) -> None:
        """Open a touch-friendly dialog to edit host/port, then persist to config."""
        cfg = _read_launcher_cfg()
        cur_host = cfg.get("server", "host", fallback="localhost")
        cur_port = cfg.get("server", "port", fallback="7125")

        dlg = QtWidgets.QDialog(self)
        dlg.setWindowFlags(
            QtCore.Qt.WindowType.FramelessWindowHint | QtCore.Qt.WindowType.Dialog
        )
        dlg.setStyleSheet(STYLESHEET)
        dlg.setFixedSize(420, 230)

        layout = QtWidgets.QVBoxLayout(dlg)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        title = QtWidgets.QLabel("Edit Server Address")
        title.setObjectName("title")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #ffffff;")
        layout.addWidget(title)

        form = QtWidgets.QFormLayout()
        form.setSpacing(10)

        host_edit = QtWidgets.QLineEdit(cur_host)
        host_edit.setPlaceholderText("e.g. 192.168.1.100")
        form.addRow("Host", host_edit)

        port_edit = QtWidgets.QLineEdit(cur_port)
        port_edit.setPlaceholderText("e.g. 7125")
        form.addRow("Port", port_edit)

        layout.addLayout(form)
        layout.addStretch()

        err_lbl = QtWidgets.QLabel("")
        err_lbl.setStyleSheet("color: #ff6b6b; font-size: 11px;")
        layout.addWidget(err_lbl)

        btn_row = QtWidgets.QHBoxLayout()
        btn_row.setSpacing(10)

        cancel_btn = QtWidgets.QPushButton("Cancel")
        cancel_btn.clicked.connect(dlg.reject)
        btn_row.addWidget(cancel_btn)

        save_btn = QtWidgets.QPushButton("Save")
        save_btn.setObjectName("launch_btn")
        save_btn.clicked.connect(dlg.accept)
        btn_row.addWidget(save_btn)

        layout.addLayout(btn_row)

        # Center over launcher window
        g = self.geometry()
        dlg.move(
            g.x() + (g.width() - dlg.width()) // 2,
            g.y() + (g.height() - dlg.height()) // 2,
        )

        while True:
            if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
                return
            new_host = host_edit.text().strip()
            new_port = port_edit.text().strip()
            if not new_host:
                err_lbl.setText("Host cannot be empty.")
                continue
            if not new_port.isdigit() or not (1 <= int(new_port) <= 65535):
                err_lbl.setText("Port must be a number between 1 and 65535.")
                continue
            break

        try:
            config_obj = get_configparser()
            config_obj.update_option("server", "host", new_host)
            config_obj.update_option("server", "port", new_port)
            config_obj.save_configuration()
            self._server_display.setText(f"{new_host}:{new_port}")
            self._append_log(f"Server updated → {new_host}:{new_port}")
        except Exception as exc:
            self._append_log(f"Failed to save server config: {exc}")

    def _do_fetch(self) -> None:
        self._run_git(["fetch", "--all", "--prune"], self._refresh_branches, "Fetching")

    def _do_pull(self) -> None:
        if not self._selected or "/" in self._selected:
            return
        self._run_git(["pull"], self._refresh_branches, "Pulling")

    # ── Launch ────────────────────────────────────────────────────────────────

    def _do_launch(self) -> None:
        if not self._selected:
            return

        branch = self._selected
        is_remote = "/" in branch
        short = branch.split("/", 1)[-1] if is_remote else branch

        self._append_log(f"$ git checkout {'--track ' if is_remote else ''}{branch}")
        self._status_label.setText(f"Checking out {short}…")
        QtWidgets.QApplication.processEvents()

        if is_remote:
            rc, _, err = _git_sync("checkout", "--track", branch)
            if rc != 0:
                # Local branch with same name might already exist
                rc, _, err = _git_sync("checkout", short)
        else:
            rc, _, err = _git_sync("checkout", branch)

        if rc != 0:
            self._append_log(f"Error: {err}")
            self._status_label.setText("Checkout failed.")
            return

        self._append_log(f"OK — on branch {short}")
        self._status_label.setText(f"Starting BlocksScreen on {short}…")
        self.hide()
        self._start_blockscreen()

    def _start_blockscreen(self) -> None:
        self._process = QtCore.QProcess(self)
        self._process.setProgram(sys.executable)
        self._process.setArguments([MAIN_SCRIPT])
        self._process.setWorkingDirectory(str(REPO_DIR))
        self._process.finished.connect(self._on_blockscreen_finished)
        logger.info("Starting BlocksScreen: %s %s", sys.executable, MAIN_SCRIPT)
        self._process.start()

    @QtCore.pyqtSlot(int, QtCore.QProcess.ExitStatus)
    def _on_blockscreen_finished(
        self, exit_code: int, exit_status: QtCore.QProcess.ExitStatus
    ) -> None:
        crashed = exit_status == QtCore.QProcess.ExitStatus.CrashExit
        logger.info("BlocksScreen finished — code=%d crashed=%s", exit_code, crashed)

        if crashed or exit_code == RETURN_EXIT_CODE:
            reason = "crashed" if crashed else "returned to launcher"
            self._append_log(f"Session ended ({reason}).")
            self._status_label.setText("Select a branch to continue.")
            self._refresh_branches()
            self.show()
        else:
            QtWidgets.QApplication.exit(exit_code)


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("BlocksScreen Launcher")
    app.setStyleSheet(STYLESHEET)

    window = LauncherWindow()
    window.show()

    sys.exit(app.exec())
