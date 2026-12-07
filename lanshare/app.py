#!/usr/bin/env python3
"""LANShare - LAN-based file, folder & data transfer (PySide6 GUI)."""
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QFileDialog, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMainWindow, QMessageBox, QPlainTextEdit,
                               QProgressBar, QPushButton, QTabWidget, QVBoxLayout, QWidget)

import core

STYLE = """
QMainWindow, QWidget { background: #f4f7fb; font-size: 13px; }
QGroupBox { background: white; border: 1px solid #d5deea; border-radius: 8px; margin-top: 12px; padding: 10px; font-weight: bold; }
QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 4px; color: #17407a; }
QPushButton { background: #1f5fbf; color: white; border: none; border-radius: 6px; padding: 8px 14px; font-weight: bold; }
QPushButton:hover { background: #2a74e0; } QPushButton:disabled { background: #9db3d3; }
QPushButton#secondary { background: #e3eaf5; color: #17407a; } QPushButton#secondary:hover { background: #d3dff0; }
QPushButton#danger { background: #c0392b; } QPushButton#go { background: #1e9e55; } QPushButton#go:hover { background: #25b866; }
QLabel { background: transparent; }
QPushButton#danger:disabled, QPushButton#go:disabled { background: #b7c3d6; }
QLineEdit, QListWidget, QPlainTextEdit { background: white; border: 1px solid #c9d4e3; border-radius: 6px; padding: 4px; }
QProgressBar { border: 1px solid #c9d4e3; border-radius: 6px; text-align: center; height: 22px; background: white; }
QProgressBar::chunk { background: #1f9e55; border-radius: 5px; }
QTabBar::tab { padding: 10px 28px; font-weight: bold; } QTabBar::tab:selected { color: #1f5fbf; }
"""


class Sig(QObject):
    log = Signal(str)
    progress = Signal(float, float, float, str)
    device = Signal(str, str, int)
    scan_error = Signal(str)
    send_done = Signal(bool, str)
    recv_done = Signal(bool, str)


def eta_text(done, total, speed):
    if speed <= 0 or done >= total:
        return "—"
    s = int((total - done) / speed)
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


class ProgressBox(QGroupBox):
    def __init__(self):
        super().__init__("Transfer progress")
        v = QVBoxLayout(self)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.file = QLabel("Idle")
        self.info = QLabel("")
        self.speed = QLabel("Speed: —")
        self.speed.setStyleSheet("font-size: 18px; font-weight: bold; color: #17407a;")
        for w in (self.bar, self.speed, self.info, self.file):
            v.addWidget(w)

    def reset(self):
        self.bar.setValue(0)
        self.speed.setText("Speed: —")
        self.info.setText("")
        self.file.setText("Idle")

    def update_(self, done, total, speed, name):
        frac = done / total if total else 1.0
        self.bar.setValue(int(frac * 1000))
        self.bar.setFormat(f"{frac * 100:.1f} %")
        self.speed.setText("Speed: " + core.human_speed(speed))
        self.info.setText(f"{core.human_bytes(done)} of {core.human_bytes(total)}   •   "
                          f"time left: {eta_text(done, total, speed)}")
        self.file.setText(f"Current: {name}")


def open_folder(path):
    if sys.platform == "win32":
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


class SenderTab(QWidget):
    def __init__(self, sig):
        super().__init__()
        self.sig, self.devices, self.paths, self.cancel_evt, self.busy = sig, {}, [], threading.Event(), False
        v = QVBoxLayout(self)

        g = QGroupBox("1. Choose the receiver PC")
        gv = QVBoxLayout(g)
        self.scan_lbl = QLabel("Scanning the network for receivers…")
        self.dev_list = QListWidget()
        self.dev_list.setMaximumHeight(90)
        row = QHBoxLayout()
        self.ip_edit = QLineEdit()
        self.ip_edit.setPlaceholderText("Or type the receiver's IP address (optional, e.g. 192.168.1.2)")
        row.addWidget(self.ip_edit)
        for w in (self.scan_lbl, self.dev_list):
            gv.addWidget(w)
        gv.addLayout(row)
        v.addWidget(g)

        g = QGroupBox("2. Choose what to send")
        gv = QVBoxLayout(g)
        row = QHBoxLayout()
        for text, fn, name in (("Add Files…", self.add_files, ""), ("Add Folder…", self.add_folder, ""),
                               ("Clear", self.clear, "secondary")):
            b = QPushButton(text)
            if name:
                b.setObjectName(name)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch()
        gv.addLayout(row)
        self.sel_list = QListWidget()
        self.sel_list.setMaximumHeight(110)
        self.text_edit = QPlainTextEdit()
        self.text_edit.setPlaceholderText("Or type text / data here to send it as a .txt file (optional)")
        self.text_edit.setMaximumHeight(60)
        gv.addWidget(self.sel_list)
        gv.addWidget(self.text_edit)
        v.addWidget(g)

        row = QHBoxLayout()
        self.btn_send = QPushButton("▶  Start Direct Transfer")
        self.btn_send.setObjectName("go")
        self.btn_send.clicked.connect(self.start)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setObjectName("danger")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self.cancel_evt.set)
        row.addWidget(self.btn_send, 3)
        row.addWidget(self.btn_cancel, 1)
        v.addLayout(row)
        self.pbox = ProgressBox()
        v.addWidget(self.pbox)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        v.addWidget(self.log, 1)

        sig.device.connect(self.on_device)
        sig.scan_error.connect(lambda m: self.scan_lbl.setText("⚠ " + m))
        sig.progress.connect(self._progress)
        sig.send_done.connect(self.on_done)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_devices)
        self.timer.start(1000)

    # -- discovery list
    def on_device(self, name, ip, port):
        self.devices[ip] = (name, port, time.time())

    def refresh_devices(self):
        now = time.time()
        self.devices = {k: v for k, v in self.devices.items() if now - v[2] < 5}
        keys = sorted(self.devices)
        shown = [self.dev_list.item(i).data(Qt.UserRole)[0] for i in range(self.dev_list.count())]
        if keys != shown:
            cur = self.dev_list.currentItem().data(Qt.UserRole)[0] if self.dev_list.currentItem() else None
            self.dev_list.clear()
            for ip in keys:
                name, port, _ = self.devices[ip]
                it = QListWidgetItem(f"🖥  {name}   —   {ip}   (auto-detected)")
                it.setData(Qt.UserRole, (ip, port))
                self.dev_list.addItem(it)
                if ip == cur or len(keys) == 1:
                    self.dev_list.setCurrentItem(it)
        if keys:
            self.scan_lbl.setText(f"Found {len(keys)} receiver(s). Select one:")
        elif not self.scan_lbl.text().startswith("⚠"):
            self.scan_lbl.setText("Scanning… no receiver found yet. Start 'Receiver' mode on the other PC.")

    # -- selection
    def add_files(self):
        fs, _ = QFileDialog.getOpenFileNames(self, "Choose files")
        self._add(fs)

    def add_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Choose a folder")
        self._add([d] if d else [])

    def _add(self, ps):
        for p in ps:
            if p not in self.paths:
                self.paths.append(p)
                self.sel_list.addItem(("📁 " if os.path.isdir(p) else "📄 ") + p)

    def clear(self):
        self.paths.clear()
        self.sel_list.clear()

    def target(self):
        txt = self.ip_edit.text().strip()
        if txt:
            host, _, port = txt.partition(":")
            return host, int(port or core.TCP_PORT)
        it = self.dev_list.currentItem()
        if it:
            return it.data(Qt.UserRole)
        raise ValueError("Select a detected PC or type the receiver's IP address.")

    # -- transfer
    def start(self):
        try:
            host, port = self.target()
        except ValueError as e:
            QMessageBox.warning(self, "Receiver", str(e))
            return
        paths, tmp = list(self.paths), None
        text = self.text_edit.toPlainText().strip()
        if text:
            tmp = tempfile.mkdtemp()
            tp = os.path.join(tmp, time.strftime("LANShare_text_%Y%m%d_%H%M%S.txt"))
            with open(tp, "w", encoding="utf-8") as f:
                f.write(text)
            paths.append(tp)
        if not paths:
            QMessageBox.warning(self, "Nothing to send", "Add files, a folder or some text first.")
            return
        self.busy = True
        self.cancel_evt.clear()
        self.pbox.reset()
        self.btn_send.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.add_log(f"Sending to {host}:{port}")

        def work():
            try:
                st = core.send(host, port, paths, on_log=self.sig.log.emit,
                               on_progress=self.sig.progress.emit, cancel_evt=self.cancel_evt)
                self.sig.send_done.emit(True, f"✔ Sent {st['files']} file(s), {core.human_bytes(st['bytes'])} "
                                              f"in {st['seconds']:.1f}s — average {core.human_speed(st['avg_speed'])}")
            except core.TransferError as e:
                self.sig.send_done.emit(False, f"✖ {e}")
        threading.Thread(target=work, daemon=True).start()

    def _progress(self, d, t, s, n):
        if self.busy:
            self.pbox.update_(d, t, s, n)

    def on_done(self, ok, msg):
        self.busy = False
        self.btn_send.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        self.add_log(msg)
        if ok:
            self.pbox.bar.setValue(1000)
            self.pbox.file.setText("Transfer complete")
        else:
            QMessageBox.critical(self, "Transfer failed", msg)

    def add_log(self, m):
        self.log.appendPlainText(f"[{time.strftime('%H:%M:%S')}] {m}")


class ReceiverTab(QWidget):
    def __init__(self, sig):
        super().__init__()
        self.sig, self.server, self.active = sig, None, False
        v = QVBoxLayout(self)
        g = QGroupBox("1. Where to save received files")
        gh = QHBoxLayout(g)
        self.dir_edit = QLineEdit(os.path.join(os.path.expanduser("~"), "LANShare_Received"))
        b = QPushButton("Browse…")
        b.setObjectName("secondary")
        b.clicked.connect(self.browse)
        b2 = QPushButton("Open folder")
        b2.setObjectName("secondary")
        b2.clicked.connect(self.open_dir)
        for w in (self.dir_edit, b, b2):
            gh.addWidget(w)
        v.addWidget(g)

        g = QGroupBox("2. Start receiving")
        gv = QVBoxLayout(g)
        self.btn = QPushButton("▶  Start Receiving")
        self.btn.setObjectName("go")
        self.btn.clicked.connect(self.toggle)
        self.status = QLabel("Not listening.")
        self.status.setWordWrap(True)
        gv.addWidget(self.btn)
        gv.addWidget(self.status)
        v.addWidget(g)
        self.pbox = ProgressBox()
        v.addWidget(self.pbox)
        v.addWidget(QLabel("Received transfers / log:"))
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        v.addWidget(self.log, 1)
        sig.progress.connect(self._progress)
        sig.recv_done.connect(self.on_done)

    def browse(self):
        d = QFileDialog.getExistingDirectory(self, "Save folder", self.dir_edit.text())
        if d:
            self.dir_edit.setText(d)

    def open_dir(self):
        d = self.dir_edit.text()
        os.makedirs(d, exist_ok=True)
        open_folder(d)

    def toggle(self):
        if self.active:
            self.server.stop()
            self.active = False
            self.btn.setText("▶  Start Receiving")
            self.btn.setObjectName("go")
            self.btn.setStyle(self.btn.style())
            self.status.setText("Stopped.")
            return
        try:
            self.server = core.ReceiverServer(self.dir_edit.text(), on_log=self.sig.log.emit,
                                              on_progress=self.sig.progress.emit,
                                              on_done=lambda ok, m, s: self.sig.recv_done.emit(ok, m))
            self.server.start()
        except OSError as e:
            QMessageBox.critical(self, "Cannot start receiver",
                                 f"Could not listen on port {core.TCP_PORT}: {e}\n"
                                 "Is another LANShare receiver already running?")
            return
        self.active = True
        self.btn.setText("■  Stop Receiving")
        self.btn.setObjectName("danger")
        self.btn.setStyle(self.btn.style())
        ips = ", ".join(core.local_ips()) or "no network detected yet"
        self.status.setText(f"● Listening — visible to other PCs as “{socket.gethostname()}”. "
                            f"My IP address(es): {ips}")

    def _progress(self, d, t, s, n):
        if self.active:
            self.pbox.update_(d, t, s, n)

    def on_done(self, ok, msg):
        self.log.appendPlainText(f"[{time.strftime('%H:%M:%S')}] {'✔' if ok else '✖'} {msg}")
        if ok:
            self.pbox.bar.setValue(1000)
            self.pbox.file.setText("Last transfer complete")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("LANShare — LAN File, Folder & Data Transfer")
        self.resize(820, 860)
        self.sig = Sig()
        tabs = QTabWidget()
        self.sender, self.receiver = SenderTab(self.sig), ReceiverTab(self.sig)
        tabs.addTab(self.sender, "📤  Sender")
        tabs.addTab(self.receiver, "📥  Receiver")
        self.setCentralWidget(tabs)
        self.sig.log.connect(lambda m: (self.sender.add_log(m) if self.sender.busy else None))
        self.listener = core.DiscoveryListener(self.sig.device.emit, self.sig.scan_error.emit)
        self.listener.start()

    def closeEvent(self, e):
        self.listener.stop_evt.set()
        if self.receiver.server:
            self.receiver.server.stop()
        e.accept()


def main():
    app = QApplication(sys.argv)
    app.setStyleSheet(STYLE)
    w = MainWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
