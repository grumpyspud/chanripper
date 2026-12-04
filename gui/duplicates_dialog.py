"""Find and remove byte-identical files (the settings "Find duplicates" tool)."""
from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QHBoxLayout, QLabel,
                               QMessageBox, QPushButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout)

from core import dedupe


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024
    return f"{n:,.1f} TB"


class _Bridge(QObject):
    done = Signal(object)


class DuplicatesDialog(QDialog):
    """Scans in a worker thread. Duplicates are ticked, the kept copy is not
    selectable; nothing is deleted until the user confirms."""

    def __init__(self, root: str, scope: str, parent=None):
        super().__init__(parent)
        self.root = root
        self.scope = scope
        self.setWindowTitle("Find duplicates")
        self.resize(760, 520)

        where = "across all threads" if scope == "all" else "within each thread"
        self.summary = QLabel(f"Scanning {root} ({where})…")
        self.summary.setWordWrap(True)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["File", "Size"])
        self.tree.setColumnWidth(0, 560)
        self.tree.itemChanged.connect(self._update_button)

        self.delete_btn = QPushButton("Delete checked duplicates")
        self.delete_btn.setEnabled(False)
        self.delete_btn.clicked.connect(self._delete)
        close = QDialogButtonBox(QDialogButtonBox.Close)
        close.rejected.connect(self.reject)

        note = QLabel("The oldest copy in each group is kept. "
                      "Deleted files cannot be recovered.")
        note.setStyleSheet("color:#888;")

        row = QHBoxLayout()
        row.addWidget(self.delete_btn)
        row.addStretch(1)
        row.addWidget(close)
        lay = QVBoxLayout(self)
        lay.addWidget(self.summary)
        lay.addWidget(self.tree, 1)
        lay.addWidget(note)
        lay.addLayout(row)

        self._bridge = _Bridge()
        self._bridge.done.connect(self._scanned)
        threading.Thread(target=self._scan, daemon=True).start()

    def _scan(self) -> None:
        try:
            groups = dedupe.find_duplicates(self.root, self.scope)
        except Exception as exc:                      # keep the dialog usable
            groups = exc
        self._bridge.done.emit(groups)

    def _scanned(self, groups) -> None:
        if isinstance(groups, Exception):
            self.summary.setText(f"Scan failed: {groups}")
            return
        self.tree.blockSignals(True)
        self.tree.clear()
        files = sum(len(g["dupes"]) for g in groups)
        reclaim = sum(g["size"] * len(g["dupes"]) for g in groups)
        base = Path(self.root)

        def rel(p: Path) -> str:
            try:
                return str(p.relative_to(base))
            except ValueError:
                return str(p)

        for g in groups:
            top = QTreeWidgetItem([f"keep: {rel(g['keep'])}", _human(g["size"])])
            top.setFlags(Qt.ItemIsEnabled)
            self.tree.addTopLevelItem(top)
            for d in g["dupes"]:
                it = QTreeWidgetItem([rel(d), _human(g["size"])])
                it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
                it.setCheckState(0, Qt.Checked)
                it.setData(0, Qt.UserRole, str(d))
                top.addChild(it)
            top.setExpanded(True)
        self.tree.blockSignals(False)
        self.summary.setText(
            f"{files} duplicate file(s) in {len(groups)} group(s), "
            f"{_human(reclaim)} reclaimable." if files else "No duplicates found.")
        self._update_button()

    def _checked(self) -> list[str]:
        out = []
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            for j in range(top.childCount()):
                c = top.child(j)
                if c.checkState(0) == Qt.Checked:
                    out.append(c.data(0, Qt.UserRole))
        return out

    def _update_button(self, *_a) -> None:
        n = len(self._checked())
        self.delete_btn.setEnabled(n > 0)
        self.delete_btn.setText(f"Delete {n} checked duplicate(s)" if n
                                else "Delete checked duplicates")

    def _delete(self) -> None:
        paths = self._checked()
        if not paths or QMessageBox.question(
                self, "Delete duplicates",
                f"Delete {len(paths)} file(s)? The kept copy of each stays.\n"
                "This cannot be undone.") != QMessageBox.Yes:
            return
        deleted, failed = dedupe.delete_duplicates(self.root, self.scope, paths)
        msg = f"Deleted {len(deleted)} file(s)."
        if failed:
            msg += f"\n{len(failed)} could not be deleted."
        QMessageBox.information(self, "Duplicates", msg)
        self.summary.setText("Rescanning…")
        self.tree.clear()
        self.delete_btn.setEnabled(False)
        threading.Thread(target=self._scan, daemon=True).start()
