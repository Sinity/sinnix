"""Review prepared files, using Skwir for navigation, preview and shelf."""

import json
import os
import sqlite3
import subprocess
import sys
from collections import Counter
from html import escape
from pathlib import Path

from decisions import Queue, keep_default, matches_scope, path, verify
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QBoxLayout,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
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
        return "Keep in place" if keep_default(r) else "Review only"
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
        self.strips = []

        def strip():
            outer = QHBoxLayout()
            self.strips.append(outer)
            layout.addLayout(outer)
            first, second = QHBoxLayout(), QHBoxLayout()
            outer.addLayout(first, 1)
            outer.addLayout(second)
            return first, second

        bar, filters = strip()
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
        self.combine = QComboBox()
        self.combine.addItems(
            [
                "Collection",
                "Review reason",
                "Topic",
                "Same instruction",
                "Folder",
                "Across collections",
            ]
        )
        if any(r.get("context") for r in q.rows):
            self.combine.setCurrentText("Review reason")
        self.combine.currentIndexChanged.connect(self.populate)
        filters.addWidget(self.combine)
        self.scope = button(filters, "Clear selection filter", self.clear_scope)
        self.scope.setVisible(bool(paths))
        button(filters, "Reload", self.refresh, "F5")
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
        tools, actions = strip()
        button(tools, "Preview", lambda: self.open("preview"), "Space")
        self.folder = QPushButton("Folder")
        self.ancestors = QMenu(self.folder)
        self.folder.setMenu(self.ancestors)
        tools.addWidget(self.folder)
        self.related = QComboBox()
        self.related.setMinimumWidth(65)
        self.related.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        tools.addWidget(self.related, 1)
        self.compare = button(actions, "Compare", lambda: self.open("compare"))
        self.related_folder = button(
            actions, "Related folder", lambda: self.open("related")
        )
        button(actions, "Verify", self.check)
        button(actions, "Add to shelf", self.shelf)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        controls, decisions = strip()
        button(controls, "Select group", self.items.selectAll, "Ctrl+Shift+A")
        button(controls, "Edit path", self.edit, "F2")
        self.kind = QComboBox()
        self.kind.addItems(
            [
                "All actions",
                "Moves",
                "Review only",
                "Keep defaults",
                "Catalog",
                "Comparisons",
                "Exceptions",
                "Hash matches",
            ]
        )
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
            b = button(decisions, label, lambda op=op: self.apply(op))
        b.setObjectName("primary")
        self.status.currentTextChanged.connect(self.change_status)
        self.search.textChanged.connect(self.populate)
        self.groups.currentItemChanged.connect(self.list_files)
        self.items.itemSelectionChanged.connect(self.details)
        self.items.currentItemChanged.connect(self.details)
        self.items.itemDoubleClicked.connect(lambda: self.open("preview"))
        self.populate()

    def resizeEvent(self, event):
        for strip in self.strips:
            strip.setDirection(
                QBoxLayout.Direction.TopToBottom
                if event.size().width() < 850
                else QBoxLayout.Direction.LeftToRight
            )
        super().resizeEvent(event)

    def change_status(self, status):
        if self.kind.currentText() == "Keep defaults" and status not in (
            "Pending",
            "Deferred",
        ):
            self.kind.setCurrentIndex(0)
        else:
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

    def group_name(self, r):
        mode = self.combine.currentText()
        if mode == "Topic":
            return r.get("context", {}).get("shelf", "No snapshot")
        if mode == "Review reason":
            reason = r.get("context", {}).get("reason")
            if reason and r["target"]:
                return reason + " · " + r["collection"]
            return reason or "Other · " + r["collection"]
        if mode == "Across collections":
            return "All matching files"
        if mode == "Folder":
            return str(Path(current(r)).parent)
        if mode == "Same instruction":
            if keep_default(r):
                return "Keep local articles in place"
            action = "Move" if r["target"] else "Review"
            return action + " · " + (r["exceptions"] or r["collection"])
        return r["collection"]

    def populate(self):
        previous = self.groups.currentItem()
        group = previous.text(0) if previous else None
        self.filtered = []
        kind = self.kind.currentText()
        search = self.search.text().casefold()
        for r in self.q.rows:
            if not matches_scope(r, current(r), self.paths, self.folders):
                continue
            context = r.get("context", {})
            if kind == "Exceptions" and not context.get("reason"):
                continue
            if kind == "Hash matches" and not context.get("peers"):
                continue
            if kind == "Moves" and not r["target"]:
                continue
            if kind == "Review only" and r["target"]:
                continue
            if kind == "Keep defaults" and not keep_default(r):
                continue
            if kind == "Catalog" and " · Catalog " not in r["evidence"]:
                continue
            if kind == "Comparisons" and not r.get("related"):
                continue
            if self.status.currentText() not in ("All", r["status"]):
                continue
            if not search or search in json.dumps(r, ensure_ascii=False).casefold():
                self.filtered.append(r)
        counts = Counter(self.group_name(r) for r in self.filtered)
        self.groups.headerItem().setText(0, self.combine.currentText())
        self.groups.clear()

        def priority(pair):
            name, count = pair
            if self.combine.currentText() != "Review reason":
                return name
            urgent = name.startswith(
                ("Recheck", "Former path", "Little after break", "Active markup")
            )
            return (name.startswith("Other · "), not urgent, -count, name)

        for name, count in sorted(counts.items(), key=priority):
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
                if self.group_name(r) != group.text(0):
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
        if (
            self.kind.currentText() == "Keep defaults"
            and self.status.currentText() != "All"
        ):
            self.items.selectAll()
        self.items.blockSignals(False)
        self.details()

    def selected(self):
        return [it.row for it in self.items.selectedItems()]

    def focus_row(self):
        it = self.items.currentItem()
        return it.row if it and it.isSelected() else next(iter(self.selected()), None)

    def details(self):
        self.ancestors.clear()
        self.related.clear()
        self.compare.setEnabled(False)
        self.related_folder.setEnabled(False)
        r = self.focus_row()
        rows = self.selected()
        moves = sum(bool(x["target"]) for x in rows)
        self.hint.setText(
            f"{len(rows)} of {self.items.topLevelItemCount()} selected   ·   {moves} moves   ·   "
            "Ctrl-click to omit once   ·   Exclude saves exceptions   ·   F2 edits the path"
        )
        if not r:
            self.info.setPlainText(
                "No files selected. Try All, clear the filters or reload after a batch arrives."
            )
            return
        for folder in Path(current(r)).parents:
            if folder == folder.parent:
                break
            action = self.ancestors.addAction(str(folder).replace("&", "&&"))
            action.triggered.connect(
                lambda checked=False, folder=folder: subprocess.Popen(
                    ["skwir", str(folder)]
                )
            )
        context = r.get("context", {})
        comparisons = dict.fromkeys([*r.get("related", []), *context.get("peers", [])])
        related = [self.q.locate(p)[0] for p in comparisons]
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
        if context:
            fields.insert(
                0,
                (
                    "Index · " + context["basis"],
                    context["detail"] + "\nSnapshot " + context["generation"],
                ),
            )
            if context["reason"]:
                fields.insert(0, ("Review", context["reason"]))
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
                f'<p><b style="color:#83d8cb">{escape(k)}</b> &nbsp; '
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
        if how == "related":
            args = [str(Path(other).parent)]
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
        dialog.resize(min(780, self.width() - 24), 460)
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
                + "\n    "
                + r["evidence"]
                + (
                    "\n    " + r["context"]["reason"] + " · " + r["context"]["detail"]
                    if r.get("context", {}).get("reason")
                    else ""
                )
                + ("\n    Check: " + r["exceptions"] if r["exceptions"] else "")
            )
        omitted = self.items.topLevelItemCount() - len(rows) - len(errors)
        summary = Counter(r["collection"] for r in rows)
        lines.insert(0, "\n".join(f"{n} × {name}" for name, n in summary.items()))
        if errors:
            lines = ["SKIPPED · " + e for e in errors] + lines
        totals = QLabel(
            f"{len(rows)} ready · {count} moves · {len(errors)} skipped · "
            f"{omitted} unselected in group. Evidence is rechecked."
        )
        totals.setWordWrap(True)
        layout.addWidget(totals)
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
