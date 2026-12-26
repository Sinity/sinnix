"""Review prepared files, using Skwir for navigation, preview and shelf."""

import json
import os
import sqlite3
import subprocess
import sys
from collections import Counter
from html import escape
from pathlib import Path

from decisions import Queue, path, verify
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressDialog,
    QPushButton,
    QSplitter,
    QTextBrowser,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)


def current(r):
    return r["target"] if r["status"] == "Moved" else r["source"]


def suggestion(r):
    if not r["target"]:
        return "Review only"
    target = Path(r["target"])
    if target.name == Path(r["source"]).name:
        return "→ " + str(target.parent.name or "/") + "/"
    return target.name


def button(layout, label, fn, shortcut=None):
    b = QPushButton(label)
    layout.addWidget(b)
    b.clicked.connect(lambda: fn())
    if shortcut:
        QShortcut(QKeySequence(shortcut), b).activated.connect(fn)
        b.setToolTip(shortcut)
    return b


def tree(headers):
    t = QTreeWidget()
    t.setHeaderLabels(headers)
    t.setRootIsDecorated(False)
    t.setAlternatingRowColors(True)
    t.header().setStretchLastSection(False)
    t.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    for i in range(1, len(headers)):
        t.header().setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
    return t


class Review(QWidget):
    def __init__(self, q, paths):
        super().__init__()
        self.q = q
        self.paths = set(paths)
        self.folders = {Path(p) for p in paths if Path(p).is_dir()}
        self.setWindowTitle("Skwir Decisions")
        self.resize(1170, 760)
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        layout.addLayout(bar)
        bar.addWidget(QLabel("<h2>File decisions</h2>"))
        self.status = QComboBox()
        self.status.addItems(
            [
                "Pending",
                "Deferred",
                "Excluded",
                "Moved",
                "Reviewed",
                "Dismissed",
                "Check paths",
                "All",
            ]
        )
        if paths or not any(r["status"] == "Pending" for r in q.rows):
            self.status.setCurrentText("All")
        bar.addWidget(self.status)
        self.search = QLineEdit()
        self.search.setPlaceholderText(
            "Find a file, reason or destination   ·   Ctrl+F"
        )
        QShortcut(QKeySequence("Ctrl+F"), self).activated.connect(self.search.setFocus)
        bar.addWidget(self.search, 1)
        self.combine = QCheckBox("Across collections")
        self.combine.toggled.connect(self.populate)
        bar.addWidget(self.combine)
        self.scope = button(bar, "Clear selection filter", self.clear_scope)
        self.scope.setVisible(bool(paths))
        button(bar, "Reload", self.refresh, "F5")
        body = QSplitter()
        layout.addWidget(body, 1)
        self.groups = tree(["Collection", "Files"])
        self.groups.setWordWrap(True)
        self.groups.setTextElideMode(Qt.TextElideMode.ElideNone)
        body.addWidget(self.groups)
        right = QSplitter(Qt.Orientation.Vertical)
        body.addWidget(right)
        self.items = tree(["Original", "Destination", "State"])
        self.items.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.items.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        right.addWidget(self.items)
        self.info = QTextBrowser()
        right.addWidget(self.info)
        right.setSizes([310, 300])
        body.setSizes([325, 845])
        tools = QHBoxLayout()
        layout.addLayout(tools)
        button(tools, "Preview", lambda: self.open("preview"), "Space")
        button(tools, "Folder", lambda: self.open("folder"))
        self.related = QComboBox()
        self.related.setMinimumWidth(65)
        self.related.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        tools.addWidget(self.related, 1)
        self.compare = button(tools, "Compare", lambda: self.open("compare"))
        self.related_folder = button(
            tools, "Related folder", lambda: self.open("related")
        )
        button(tools, "Verify", self.check)
        button(tools, "Add to shelf", self.shelf)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        controls = QHBoxLayout()
        layout.addLayout(controls)
        button(controls, "Select group", self.items.selectAll, "Ctrl+Shift+A")
        button(controls, "Edit path", self.edit, "F2")
        self.kind = QComboBox()
        self.kind.addItems(["All actions", "Moves", "Review only"])
        self.kind.currentTextChanged.connect(self.populate)
        controls.addWidget(self.kind)
        controls.addStretch()
        for op in ("Reopen", "Dismissed", "Excluded", "Deferred", "Accept"):
            label = {
                "Reopen": "Undo / reopen",
                "Dismissed": "Dismiss",
                "Deferred": "Defer",
                "Excluded": "Exclude",
                "Accept": "Accept…",
            }[op]
            b = button(controls, label, lambda op=op: self.apply(op))
        b.setObjectName("primary")
        self.status.currentTextChanged.connect(self.populate)
        self.search.textChanged.connect(self.populate)
        self.groups.currentItemChanged.connect(self.list_files)
        self.items.itemSelectionChanged.connect(self.details)
        self.items.currentItemChanged.connect(self.details)
        self.items.itemDoubleClicked.connect(lambda: self.open("preview"))
        self.populate()

    def clear_scope(self):
        self.paths.clear()
        self.folders.clear()
        self.scope.hide()
        self.populate()

    def refresh(self):
        try:
            self.q.reload()
            self.populate()
        except (OSError, ValueError, TypeError, sqlite3.Error) as e:
            QMessageBox.warning(self, "Cannot reload", str(e))

    def populate(self):
        previous = self.groups.currentItem()
        group = previous.text(0) if previous else None
        self.filtered = []
        for r in self.q.rows:
            if (
                self.paths
                and not self.paths.intersection(
                    (r["source"], current(r), *r.get("related", []))
                )
                and not self.folders.intersection(Path(r["source"]).parents)
                and not self.folders.intersection(Path(current(r)).parents)
            ):
                continue
            if self.kind.currentIndex() and bool(r["target"]) != (
                self.kind.currentText() == "Moves"
            ):
                continue
            if self.status.currentText() not in ("All", r["status"]):
                continue
            if (
                self.search.text().casefold()
                in json.dumps(r, ensure_ascii=False).casefold()
            ):
                self.filtered.append(r)
        counts = Counter(r["collection"] for r in self.filtered)
        if self.combine.isChecked() and counts:
            counts = {"All matching files": len(self.filtered)}
        self.groups.clear()
        for name, count in sorted(counts.items()):
            it = QTreeWidgetItem(self.groups, [name, str(count)])
            it.setToolTip(0, name)
            if name == group:
                self.groups.setCurrentItem(it)
        if not self.groups.currentItem():
            self.groups.setCurrentItem(self.groups.topLevelItem(0))
        if not counts:
            self.list_files()

    def list_files(self):
        self.items.blockSignals(True)
        self.items.clear()
        group = self.groups.currentItem()
        if group:
            for r in self.filtered:
                if not self.combine.isChecked() and r["collection"] != group.text(0):
                    continue
                it = QTreeWidgetItem(
                    self.items,
                    [
                        Path(r["source"]).name,
                        suggestion(r),
                        r["status"],
                    ],
                )
                it.row = r
                it.setToolTip(0, r["source"])
                it.setToolTip(1, r["target"])
        self.items.setCurrentItem(self.items.topLevelItem(0))
        self.items.blockSignals(False)
        self.details()

    def selected(self):
        return [it.row for it in self.items.selectedItems()]

    def focus_row(self):
        it = self.items.currentItem()
        return it.row if it and it.isSelected() else next(iter(self.selected()), None)

    def details(self):
        self.related.clear()
        self.compare.setEnabled(False)
        self.related_folder.setEnabled(False)
        r = self.focus_row()
        rows = self.selected()
        moves = sum(bool(x["target"]) for x in rows)
        self.hint.setText(
            f"{len(rows)} selected   ·   {moves} with destinations   ·   Exclude keeps exceptions out of Pending   ·   F2 edits the path"
        )
        if not r:
            self.info.setPlainText(
                "No files selected. Try All, clear the filters or reload after a batch arrives."
            )
            return
        related = [self.q.locate(p)[0] for p in r.get("related", [])]
        for p in related:
            self.related.addItem(Path(p).name, p)
            self.related.setItemData(
                self.related.count() - 1, p, Qt.ItemDataRole.ToolTipRole
            )
        self.compare.setEnabled(bool(self.related.count()))
        self.related_folder.setEnabled(bool(self.related.count()))
        fields = [
            ("Collection", r["collection"]),
            ("Original", r["source"]),
            ("Destination", r["target"] or "Review only — no file change"),
        ]
        if r["destination"] != r["target"]:
            fields.append(("Initially suggested", r["destination"] or "Review only"))
        if r["target"] and r["status"] != "Moved" and os.path.lexists(r["target"]):
            fields.append(("Conflict", "Destination occupied. Edit before accepting."))
        fields.extend(
            [
                ("Evidence", r["evidence"]),
                ("Uncertainty", r["exceptions"] or "None specified"),
                ("Related", "\n".join(related)),
                ("Expected SHA-256", r["sha256"]),
            ]
        )
        try:
            st = os.lstat(current(r))
            fields.append(("On disk", f"{st.st_size:,} bytes · {st.st_nlink} links"))
        except OSError as e:
            fields.append(("Unavailable", str(e)))
        self.info.setHtml(
            "<h3>"
            + escape(r["title"])
            + "</h3>"
            + "".join(
                f'<p><b style="color:#83d8cb">{k}</b> &nbsp; '
                + escape(v).replace("\n", "<br>")
                + "</p>"
                for k, v in fields
                if v
            )
        )

    def open(self, how):
        r = self.focus_row()
        if not r:
            return
        p = current(r)
        other = self.related.currentData()
        if how in ("compare", "related") and not other:
            return
        if how in ("folder", "related"):
            args = [str(Path(other if how == "related" else p).parent)]
        else:
            args = ["view", p]
            if how == "compare":
                subprocess.Popen(["skwir", "view", other])
        subprocess.Popen(["skwir", *args])

    def shelf(self):
        if not self.selected():
            return
        args = json.dumps({"entries": [current(r) for r in self.selected()]})
        try:
            result = subprocess.run(
                ["skwir", "cmd", "shelf.add", args],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode:
                raise ValueError(result.stderr or result.stdout)
            self.hint.setText("Added selection to Skwir’s shelf")
        except (ValueError, OSError, subprocess.TimeoutExpired) as e:
            QMessageBox.warning(self, "Open Skwir with agent control enabled", str(e))

    def check(self):
        r = self.focus_row()
        if not r:
            return
        try:
            stamp = verify(path(current(r)), r["sha256"], r.get("stamp"))
            result = f"Matches prepared SHA-256 · {stamp[2]:,} bytes"
            other = self.related.currentData()
            if other and Path(other).is_file():
                try:
                    verify(path(other), r["sha256"])
                    result += " · Related file matches"
                except ValueError:
                    result += " · Related file differs or is not regular"
            self.hint.setText(result)
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, "Verification failed", str(e))

    def edit(self):
        r = self.focus_row()
        if not r or r["status"] not in ("Pending", "Deferred"):
            return
        value, ok = QInputDialog.getText(
            self,
            "Edit destination",
            "Full path, or empty for review only",
            text=r["target"] or r["source"],
        )
        if ok:
            try:
                if value:
                    path(value)
                    if value == r["source"]:
                        raise ValueError("Destination equals the original")
                self.q.save(r, target=value)
                item = next(it for it in self.items.selectedItems() if it.row is r)
                item.setText(1, suggestion(r))
                item.setToolTip(1, value)
                self.details()
            except (ValueError, sqlite3.Error) as e:
                QMessageBox.warning(self, "Cannot save", str(e))

    def confirm(self, rows, op, errors):
        dialog = QDialog(self)
        dialog.setWindowTitle("Confirm " + op.lower())
        dialog.resize(780, 460)
        layout = QVBoxLayout(dialog)
        lines = []
        count = 0
        for r in rows:
            dst = (
                r["target"]
                if op == "Accept"
                else r["source"]
                if r["status"] == "Moved"
                else ""
            )
            if dst:
                count += 1
            lines.append(
                r["collection"]
                + "\n"
                + current(r)
                + "\n    → "
                + (dst or "Decision only")
            )
        if errors:
            lines = ["SKIPPED · " + e for e in errors] + lines
        layout.addWidget(
            QLabel(
                f"{len(rows)} ready · {count} moves · {len(errors)} skipped. Missing folders are created. Evidence is rechecked."
            )
        )
        view = QPlainTextEdit("\n\n".join(lines))
        view.setReadOnly(True)
        layout.addWidget(view)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        accept = buttons.addButton(
            "Confirm " + op.lower(), QDialogButtonBox.ButtonRole.AcceptRole
        )
        accept.setAutoDefault(False)
        accept.setEnabled(bool(rows))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.rejected.connect(dialog.reject)
        buttons.accepted.connect(dialog.accept)
        layout.addWidget(buttons)
        return dialog.exec()

    def process(self, rows, label, action):
        errors = []
        progress = QProgressDialog(label, "Stop after this file", 0, len(rows), self)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(350)
        for i, r in enumerate(rows):
            progress.setLabelText(
                f"{label} · {i + 1} of {len(rows)} · {Path(r['source']).name[:55]}"
            )
            progress.setValue(i)
            if progress.wasCanceled():
                progress.close()
                return errors, True
            try:
                action(r)
            except (OSError, ValueError, sqlite3.Error) as e:
                errors.append(f"{r['source']}: {e}")
        progress.close()
        return errors, False

    def apply(self, op):
        rows = self.selected()
        if not rows:
            return
        stamps = {}
        if op in ("Accept", "Reopen"):
            eligible = (
                "Deferred" if self.status.currentText() == "Deferred" else "Pending"
            )
            targets = Counter(r["target"] for r in rows if r["status"] == eligible)

            def preflight(r):
                if (
                    op == "Reopen"
                    and r["status"] in ("Excluded", "Deferred", "Dismissed")
                    and self.status.currentText() != r["status"]
                ):
                    raise ValueError(f"Reopen from {r['status']}")
                if op == "Accept":
                    if (
                        r["status"] == "Deferred"
                        and self.status.currentText() != "Deferred"
                    ):
                        raise ValueError("Resume from Deferred")
                    if r["target"] and targets[r["target"]] > 1:
                        raise ValueError("Duplicate destination in selection")
                stamps[id(r)] = self.q.preview(r, op)

            skipped, stopped = self.process(rows, "Checking evidence", preflight)
            rows = [r for r in rows if id(r) in stamps]
            if stopped or not self.confirm(rows, op, skipped):
                return
        errors, _ = self.process(
            rows, op, lambda r: self.q.decide(r, op, stamps.get(id(r)))
        )
        self.refresh()
        if errors:
            alert = QMessageBox(self)
            alert.setWindowTitle("Skipped decisions")
            alert.setTextFormat(Qt.TextFormat.PlainText)
            alert.setText(f"{len(errors)} skipped. First error\n{errors[0]}")
            alert.setDetailedText("\n".join(errors))
            alert.exec()


if __name__ == "__main__":
    os.umask(0o077)
    app = QApplication([sys.argv[0]])
    app.setStyle("Fusion")
    app.setStyleSheet("""
    QWidget { background:#171d27; color:#e4edf5; font-size:14px; }
    QTreeWidget, QTextBrowser, QPlainTextEdit, QLineEdit, QComboBox {
        background:#101620; alternate-background-color:#151d29; border:1px solid #344152;
        selection-background-color:#275965; selection-color:white; padding:5px; }
    QTreeWidget::item { padding:6px 2px; }
    QHeaderView::section {background:#202b39; color:#bad0df; padding:7px; border:none;}
    QPushButton { background:#283649; padding:8px 7px; border-radius:5px; }
    QPushButton:disabled {color:#788899;}
    QPushButton:hover {background:#37516b;}
    QPushButton#primary { background:#80dbcb; color:#12202c; font-weight:bold; }
    """)
    try:
        window = Review(Queue(), sys.argv[1:])
    except (ValueError, TypeError, OSError, sqlite3.Error) as e:
        QMessageBox.warning(
            None,
            "Cannot open review",
            "Review already open" if isinstance(e, BlockingIOError) else str(e),
        )
        sys.exit(1)
    window.show()
    sys.exit(app.exec())
