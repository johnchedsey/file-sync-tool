"""Preview: counts and sizes per change, drill-down lists, a disk-space panel and granular approval.

How approval works:
- Click rows in the summary to approve those kinds of change. Click again to deselect.
  Several rows can be selected. "Run" then performs only those changes.
- With no rows selected, ticking "I have reviewed the quarantine list" approves every change.
  The box stays disabled until the quarantine list has been shown.
- Info rows (unchanged, kept, skipped, old versions) can be clicked to see their files,
  but they can't be selected.

File list: "Show:" picks the Quarantine list (everything that will go to quarantine, the
default whenever there is any), All changes (in run order), or one summary category.
Each file shows its step (1 quarantine, 3 write) and the action that will be taken.
"""

from __future__ import annotations

import csv
import html
import os

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QSplitter, QTableWidget, QVBoxLayout, QWidget,
)

from ..engine import PreviewResult
from ..planner import Plan
from ..safety import SafetyError, ensure_outside_sources
from . import ui_state
from .common import LEVEL_COLORS, fmt_bytes, item, text_color

# (key, label, approvable)
ROWS = [
    ("new", "New files (copy)", True),
    ("updated", "Updated files", True),
    ("moved", "Moved / renamed", True),
    ("quarantine_deleted", "To quarantine: deleted from source", True),
    ("quarantine_replaced", "To quarantine: old versions (included with Updated files)", False),
    ("attributes", "Attribute changes only", True),
    ("folders_create", "Folders to create", True),
    ("folders_remove", "Folders to remove (if empty)", True),
    ("unchanged", "Unchanged", False),
    ("protected", "Kept: source location unreadable", False),
    ("blocked", "Not copied: backup location unreadable", False),
    ("skipped", "Skipped in source (in use, access denied, cloud-only…)", False),
]
LABELS = {k: lbl for k, lbl, _ in ROWS}
KEY_ROLE = Qt.ItemDataRole.UserRole

# Extra file-list views (not summary rows)
V_QUARANTINE = "__quarantine__"  # everything that goes to quarantine
V_ALL = "__all__"  # every change, in the order the sync performs them
LABELS[V_QUARANTINE] = "Quarantine list"
LABELS[V_ALL] = "All changes"
ALL_ORDER = ["quarantine_deleted", "moved", "folders_remove", "updated", "folders_create", "new", "attributes",
             "protected", "blocked", "skipped"]
QUARANTINE_KEYS = {V_QUARANTINE, "quarantine_deleted", "quarantine_replaced"}
MAX_ROWS = 20000

A_QUARANTINE = "Move to quarantine"
#: Which step of the sync performs each action (1 = quarantine, 3 = write; step 2 is the review)
STEP_OF = {
    A_QUARANTINE: "1", "Move within backup": "1", "Remove folder if empty": "1",
    "Replace with newer version": "3", "Create folder": "3", "Copy to backup": "3", "Update attributes": "3",
}


D_OLD_VERSION = "old version of an updated file"


def step_for(action: str, details: str) -> str:
    """The sync step that performs a row's action. Old versions of updated files are
    quarantined in step 3, only after the new version has been copied."""
    if action == A_QUARANTINE and details.startswith(D_OLD_VERSION):
        return "3"
    return STEP_OF.get(action, "–")


def detail_rows(plan: Plan, key: str) -> list[tuple[str, str, int, str]]:
    """(action, path, size, details) rows for a summary line or one of the extra views."""
    if key == V_QUARANTINE:
        return detail_rows(plan, "quarantine_deleted") + detail_rows(plan, "quarantine_replaced")
    if key == V_ALL:
        return [r for k in ALL_ORDER for r in detail_rows(plan, k)]
    if key == "new":
        return [("Copy to backup", c.entry.rel, c.entry.size, "") for c in plan.copies]
    if key == "updated":
        return [("Replace with newer version", u.entry.rel, u.entry.size, "old copy → quarantine")
                for u in plan.updates]
    if key == "moved":
        return [("Move within backup", m.entry.rel, m.entry.size, f"from {m.old.rel}") for m in plan.moves]
    if key == "quarantine_deleted":
        return [(A_QUARANTINE, q.old.rel, q.old.size, "deleted from source") for q in plan.quarantines]
    if key == "quarantine_replaced":
        return [(A_QUARANTINE, u.old.rel, u.old.size, D_OLD_VERSION) for u in plan.updates]
    if key == "attributes":
        return [("Update attributes", a.entry.rel, 0, f"{a.old_attrs:#x} → {a.entry.attrs:#x}") for a in plan.attrs]
    if key == "protected":
        return [("Keep, no change", p.rel, p.size, "source location couldn't be read") for p in plan.protected]
    if key == "blocked":
        return [("Skip, backup kept as it is", b.rel, b.size, "backup location couldn't be read") for b in plan.blocked]
    if key == "skipped":
        return [("Skip", s.rel + ("\\" if s.is_dir else ""), 0, s.reason) for s in plan.skipped]
    if key == "folders_create":
        return [("Create folder", d, 0, "") for d in plan.mkdirs]
    if key == "folders_remove":
        return [("Remove folder if empty", d, 0, "") for d in plan.rmdirs]
    return []


def view_description(plan: Plan, key: str, shown: int) -> str:
    """Title above the file list: what this list is and what will happen to it."""
    nq = len(plan.quarantines) + len(plan.updates)
    if key == V_QUARANTINE:
        return (f"<b>Quarantine list: {nq:,} files</b> will be moved from the backup into the hidden "
                "<i>_SyncTrash</i> folder. Nothing is permanently deleted; you can review them again after step 1.")
    if key == V_ALL:
        return f"<b>All changes</b> ({shown:,}), in the order the sync performs them."
    if key == "unchanged":
        return f"<b>Unchanged</b>: {plan.unchanged_files:,} files are already identical in the backup (not listed)."
    return f"<b>{LABELS[key]}</b> ({shown:,})"


def has_changes(pr: PreviewResult) -> bool:
    return pr.plan is not None and not pr.plan.is_empty


def is_blocked(pr: PreviewResult) -> bool:
    """Pairs on the same drive share one space check, so a full drive only blocks those with something to write."""
    return pr.error is not None or (pr.blocking and pr.plan.write_bytes() > 0)


def has_unreadable(pr: PreviewResult) -> bool:
    return pr.plan is not None and bool(pr.plan.skipped or pr.plan.blocked)


def pair_status(pr: PreviewResult) -> str:
    """What the folder pair list says about a pair, e.g. "4 changes"."""
    if pr.error:
        return "blocked"
    plan = pr.plan
    parts = []
    if n := sum(map(len, (plan.copies, plan.updates, plan.moves, plan.quarantines, plan.attrs))):
        parts.append(f"{n:,} change{'s' if n != 1 else ''}")
    elif has_changes(pr):
        parts.append("folders only")
    elif not plan.blocked:
        parts.append("no changes")
    if plan.blocked:
        parts.append(f"{len(plan.blocked):,} not copied")
    if plan.skipped:
        parts.append(f"{len(plan.skipped):,} skipped")
    if is_blocked(pr):
        parts.append("blocked")
    return ", ".join(parts)


def overview_text(results: list[PreviewResult]) -> str:
    """One line for all pairs: the window shows only one at a time."""
    changed, blocked, unreadable = (sum(map(f, results)) for f in (has_changes, is_blocked, has_unreadable))
    parts = [f"{changed:,} with changes" if changed else "none with changes"]
    if blocked:
        parts.append(f"{blocked:,} blocked")
    if unreadable:
        parts.append(f"{unreadable:,} with files that can't be read")
    return f"<b>{len(results):,} folder pairs checked</b>: {', '.join(parts)}. Choose a pair to see its changes."


def first_to_show(results: list[PreviewResult]) -> PreviewResult:
    """Not simply the first pair: if that one has no changes, it looks as if there are none at all."""
    for wanted in (has_changes, is_blocked, has_unreadable):
        for pr in results:
            if wanted(pr):
                return pr
    return results[0]


class PreviewDialog(QDialog):
    #: PreviewResult, plan signature, allow mass removal, approved categories (None = everything),
    #: quarantine batch paths (None = all), allow mass replacement (many updates)
    run_requested = Signal(object, dict, bool, object, object, bool)

    def __init__(self, results: list[PreviewResult], source_roots: list[str], parent=None,
                 preselect: list[str] | None = None):
        super().__init__(parent)
        self.source_roots = source_roots
        self.preselect = preselect or []
        self.batches: list = []
        self.setWindowTitle("Preview" if len(results) > 1 else f"Preview: {results[0].pair.name}")
        self.resize(1000, 760)
        self.results = results
        first = first_to_show(results)
        self.current: PreviewResult = first
        self.current_key = "new"

        lay = QVBoxLayout(self)
        if len(results) > 1:
            self.overview = QLabel(overview_text(results))
            self.overview.setWordWrap(True)
            lay.addWidget(self.overview)
            pick = QHBoxLayout()
            pick.addWidget(QLabel("Folder pair:"))
            self.pair_box = QComboBox()
            for r in results:
                self.pair_box.addItem(f"{r.pair.name}  ({pair_status(r)})")
            self.pair_box.setCurrentIndex(results.index(first))
            # Not a lambda: one that holds ``self`` keeps the window alive, and FileSync can then crash as it quits.
            self.pair_box.currentIndexChanged.connect(self._pair_chosen)
            pick.addWidget(self.pair_box, 1)
            lay.addLayout(pick)

        self.header = QLabel()
        self.header.setWordWrap(True)
        lay.addWidget(self.header)
        self.space_label = QLabel()
        self.space_label.setWordWrap(True)
        self.space_label.setTextFormat(Qt.TextFormat.RichText)
        lay.addWidget(self.space_label)

        hint = QLabel(
            "Click rows to approve those changes (click again to deselect; several rows can be selected). "
            "With no rows selected, tick the box below to approve all changes. "
            "The sync runs in steps: 1. quarantine → 2. review & delete to free space → 3. write new files."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray")
        lay.addWidget(hint)

        self.batch_bar = QWidget()
        bl = QHBoxLayout(self.batch_bar)
        bl.setContentsMargins(0, 0, 0, 0)
        self.batch_label = QLabel()
        bl.addWidget(self.batch_label)
        self.batch_box = QComboBox()
        self.batch_box.currentIndexChanged.connect(self._batch_changed)
        bl.addWidget(self.batch_box, 1)
        lay.addWidget(self.batch_bar)

        self.split = split = QSplitter(Qt.Orientation.Vertical)
        self.summary = QTableWidget(0, 3)
        self.summary.setHorizontalHeaderLabels(["Change", "Count", "Size"])
        ui_state.draggable(self.summary.horizontalHeader(), {0: 560, 1: 100})
        self.summary.verticalHeader().hide()
        self.summary.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.summary.setSelectionMode(QTableWidget.SelectionMode.MultiSelection)  # click toggles a row
        # don't take focus on open: the focus outline on the first row looks like it's approved
        self.summary.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.summary.itemSelectionChanged.connect(self._update_buttons)
        self.summary.itemClicked.connect(self._row_clicked)
        split.addWidget(self.summary)

        detail = QWidget()
        dl = QVBoxLayout(detail)
        dl.setContentsMargins(0, 0, 0, 0)
        frow = QHBoxLayout()
        frow.addWidget(QLabel("Show:"))
        self.view_box = QComboBox()
        self.view_box.currentIndexChanged.connect(self._view_changed)
        frow.addWidget(self.view_box, 1)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter by path, action or details…")
        self.filter.textChanged.connect(self._fill_detail)
        frow.addWidget(self.filter, 1)
        dl.addLayout(frow)
        self.detail_title = QLabel()
        self.detail_title.setWordWrap(True)
        self.detail_title.setTextFormat(Qt.TextFormat.RichText)
        dl.addWidget(self.detail_title)
        self.detail = QTableWidget(0, 5)
        self.detail.setHorizontalHeaderLabels(["Step", "Action", "Path", "Size", "Details"])
        ui_state.draggable(self.detail.horizontalHeader(), {2: 460, 3: 90})
        self.detail.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)  # keep run order until a header is clicked
        self.detail.verticalHeader().hide()
        self.detail.setSortingEnabled(True)
        dl.addWidget(self.detail)
        self.cap_label = QLabel()
        self.cap_label.setStyleSheet("color: gray")
        dl.addWidget(self.cap_label)
        split.addWidget(detail)
        split.setSizes([360, 340])
        lay.addWidget(split, 1)
        ui_state.restore_geometry(self, "preview")
        ui_state.restore_splitter(split, "preview")
        ui_state.restore_header(self.summary.horizontalHeader(), "preview/summary")
        self._detail_layout_set = ui_state.restore_header(self.detail.horizontalHeader(), "preview/detail")
        self.detail.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)  # always open in run order

        self.selection_label = QLabel()
        self.selection_label.setWordWrap(True)
        lay.addWidget(self.selection_label)
        self.reviewed = QCheckBox()
        self.reviewed.toggled.connect(self._update_buttons)
        lay.addWidget(self.reviewed)

        btns = QHBoxLayout()
        self.export_btn = QPushButton("Export CSV…")
        self.export_btn.clicked.connect(self._export)
        btns.addWidget(self.export_btn)
        self.clear_btn = QPushButton("Clear selection")
        self.clear_btn.clicked.connect(self.summary.clearSelection)
        btns.addWidget(self.clear_btn)
        btns.addStretch()
        self.run_btn = QPushButton()
        self.run_btn.setDefault(True)
        self.run_btn.clicked.connect(self._run)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        btns.addWidget(self.run_btn)
        btns.addWidget(close)
        lay.addLayout(btns)
        self._show(first)

    def done(self, result: int) -> None:
        ui_state.save_geometry(self, "preview")
        ui_state.save_splitter(self.split, "preview")
        ui_state.save_header(self.summary.horizontalHeader(), "preview/summary")
        ui_state.save_header(self.detail.horizontalHeader(), "preview/detail")
        super().done(result)

    # ------------------------------------------------------------------ display
    def _pair_chosen(self, index: int) -> None:
        self._show(self.results[index])

    def _show(self, pr: PreviewResult) -> None:
        self.current = pr
        p = pr.pair
        self.header.setText(f"<b>{p.name}</b>: {p.source}  →  {p.backup}")
        self.reviewed.setChecked(False)
        nq = (len(pr.plan.quarantines) + len(pr.plan.updates)) if pr.plan else 0
        # The box only means something once the list it refers to has been shown.
        self.quarantine_seen = nq == 0
        large = [w for w, on in (("removal", pr.mass_delete), ("replacement", pr.mass_update)) if on]
        self.reviewed.setText(
            (f"I have reviewed the quarantine list ({nq:,} files)" if nq else "I have reviewed the changes")
            + (f" and allow this large {' and '.join(large)}" if large else "")
            + ". With no rows selected, this approves all changes."
        )
        self.summary.blockSignals(True)
        self.summary.clearSelection()
        self.summary.blockSignals(False)
        self._setup_batches(pr)
        if pr.error:
            self.space_label.setText(f"<span style='color:{text_color('red', self)}'><b>Blocked:</b> {pr.error.message}</span>")
            self.summary.setRowCount(0)
            self.detail.setRowCount(0)
            self.view_box.blockSignals(True)
            self.view_box.clear()
            self.view_box.blockSignals(False)
            self.detail_title.setText("")
            self.cap_label.setText("")
            self._update_buttons()
            return
        plan = pr.plan
        assert plan is not None
        s = plan.summary()
        counts = dict(s["files"])
        counts["skipped"] = [len(plan.skipped), 0]
        counts["folders_create"] = [s["folders"]["create"], 0]
        counts["folders_remove"] = [s["folders"]["remove"], 0]
        self.summary.setRowCount(len(ROWS))
        info_font = QFont(self.summary.font())
        info_font.setItalic(True)
        first_nonzero = None
        for i, (key, label, approvable) in enumerate(ROWS):
            n, b = counts[key]
            cells = [item(label, key), item(f"{n:,}", align_right=True), item(fmt_bytes(b) if b else "", align_right=True)]
            selectable = approvable and n > 0
            for c, cell in enumerate(cells):
                if not selectable:
                    cell.setFlags(Qt.ItemFlag.ItemIsEnabled)  # clickable for details, never approvable
                    cell.setForeground(QColor("gray"))
                    if not approvable:
                        cell.setFont(info_font)
                self.summary.setItem(i, c, cell)
            if first_nonzero is None and approvable and n > 0:
                first_nonzero = key
        parts = []
        if pr.space:
            sp = pr.space
            swatch = LEVEL_COLORS[sp.level]
            color = text_color(sp.level, self)
            parts.append(
                f"<span style='color:{swatch}'>■</span> <b>Disk space on {sp.volume}</b> ({sp.fs_name}): "
                f"{fmt_bytes(sp.free)} free of {fmt_bytes(sp.total)}. All changes need {fmt_bytes(sp.needed)} "
                f"(peak {fmt_bytes(sp.peak)}), leaving {fmt_bytes(sp.free_after)}."
            )
            parts += [f"<span style='color:{color if i == 0 else 'inherit'}'>• {m}</span>" for i, m in enumerate(sp.messages)]
        for reason in (pr.mass_delete, pr.mass_update):
            if reason:
                parts.append(f"<span style='color:{text_color('amber', self)}'><b>Needs review:</b> {reason}</span>")
        if pr.backup_created:
            parts.append(f"The backup folder {html.escape(pr.pair.backup)} doesn't exist yet. The sync creates it.")
        parts.append(f"<span style='color:gray'>NTFS last-access updates: {pr.last_access}</span>")
        self.space_label.setText("<br>".join(parts))
        self._fill_view_box(plan, counts)
        # Open on the quarantine list whenever anything goes to quarantine (in batch mode: the current batch).
        if nq:
            self.current_key = "quarantine_deleted" if self.batches else V_QUARANTINE
        else:
            self.current_key = V_ALL if not plan.is_empty else (first_nonzero or "unchanged")
        for key in self.preselect:  # e.g. reopening after a batch: keep the same rows approved
            r = next((i for i, (k, _, _) in enumerate(ROWS) if k == key), None)
            if r is not None and self.summary.item(r, 0).flags() & Qt.ItemFlag.ItemIsSelectable:
                self.summary.selectRow(r)
        # no focus outline on a row: it looks selected (approved) when it isn't
        from PySide6.QtCore import QItemSelectionModel, QModelIndex

        self.summary.selectionModel().setCurrentIndex(QModelIndex(), QItemSelectionModel.SelectionFlag.NoUpdate)
        self._set_view(self.current_key)
        self._update_buttons()

    # ------------------------------------------------------------------ file list views
    def _fill_view_box(self, plan: Plan, counts: dict) -> None:
        nq = len(plan.quarantines) + len(plan.updates)
        n_all = sum(len(detail_rows(plan, k)) for k in ALL_ORDER)
        self.view_box.blockSignals(True)
        self.view_box.clear()
        self.view_box.addItem(f"Quarantine list: files that will be moved to quarantine ({nq:,})", V_QUARANTINE)
        self.view_box.addItem(f"All changes, in the order they run ({n_all:,})", V_ALL)
        for key, label, _ in ROWS:
            self.view_box.addItem(f"{label} ({counts[key][0]:,})", key)
        self.view_box.blockSignals(False)

    def _set_view(self, key: str) -> None:
        self.current_key = key
        idx = self.view_box.findData(key)
        if idx >= 0 and idx != self.view_box.currentIndex():
            self.view_box.blockSignals(True)
            self.view_box.setCurrentIndex(idx)
            self.view_box.blockSignals(False)
        self._fill_detail()

    def _view_changed(self, idx: int) -> None:
        key = self.view_box.itemData(idx)
        if key:
            self.current_key = key
            self._fill_detail()

    # ------------------------------------------------------------------ batches
    def _setup_batches(self, pr: PreviewResult) -> None:
        from ..planner import quarantine_batches

        plan = pr.plan
        self.batch_box.blockSignals(True)
        self.batch_box.clear()
        self.batches = []
        if plan is not None and pr.quarantine_limit and len(plan.quarantines) > pr.quarantine_limit:
            self.batches = quarantine_batches(plan.quarantines, pr.quarantine_limit)
            n = len(self.batches)
            for i, b in enumerate(self.batches):
                first = os.path.dirname(b[0].old.rel) or "(top folder)"
                last = os.path.dirname(b[-1].old.rel) or "(top folder)"
                span = first if first == last else f"{first}  …  {last}"
                size = sum(q.old.size for q in b)
                self.batch_box.addItem(f"Batch {i + 1} of {n}: {len(b):,} files, {fmt_bytes(size)}  ({span})")
            self.batch_box.addItem(f"All {len(plan.quarantines):,} files at once (needs the review box ticked)")
            self.batch_label.setText(
                f"<b>Quarantine is over the {pr.quarantine_limit:,}-file limit for one run.</b> Approve it in batches:"
            )
        self.batch_box.blockSignals(False)
        self.batch_bar.setVisible(bool(self.batches))

    def _batch_index(self) -> int | None:
        """Index of the chosen batch, or None for 'all at once' or when there are no batches."""
        if not self.batches:
            return None
        i = self.batch_box.currentIndex()
        return i if 0 <= i < len(self.batches) else None

    def _batch_changed(self) -> None:
        r = next(i for i, (k, _, _) in enumerate(ROWS) if k == "quarantine_deleted")
        cell = self.summary.item(r, 0)
        if cell is not None and cell.flags() & Qt.ItemFlag.ItemIsSelectable and not self.summary.item(r, 0).isSelected():
            self.summary.selectRow(r)  # choosing a batch approves the quarantine row
        self._set_view("quarantine_deleted")
        self._update_buttons()

    def _row_clicked(self, it) -> None:
        self._set_view(self.summary.item(it.row(), 0).data(KEY_ROLE))

    def _fill_detail(self) -> None:
        plan = self.current.plan
        if not plan:
            return
        key = self.current_key
        needle = self.filter.text().lower()
        bi = self._batch_index()
        if key == "quarantine_deleted" and bi is not None:
            source = [(A_QUARANTINE, q.old.rel, q.old.size, f"deleted from source · batch {bi + 1}")
                      for q in self.batches[bi]]
            title = (f"<b>Quarantine list, batch {bi + 1} of {len(self.batches)}: {len(source):,} files</b> "
                     "deleted from the source will be moved from the backup into the hidden <i>_SyncTrash</i> "
                     "folder. Nothing is permanently deleted.")
        else:
            source = detail_rows(plan, key)
            title = view_description(plan, key, len(source))
        if self.batches and key == V_QUARANTINE:
            batch_of = {q.old.rel: i + 1 for i, b in enumerate(self.batches) for q in b}
            source = [(a, p, s, f"{d} · batch {batch_of[p]}" if p in batch_of else d) for a, p, s, d in source]
        self.detail_title.setText(title)
        if key in QUARANTINE_KEYS and not self.quarantine_seen:
            self.quarantine_seen = True
            self._update_buttons()
        rows = [r for r in source if needle in f"{r[0]} {r[1]} {r[3]}".lower()]
        shown = rows[:MAX_ROWS]
        quarantine_color = QColor(text_color("amber", self))
        bold = QFont(self.detail.font())
        bold.setBold(True)
        self.detail.setSortingEnabled(False)
        self.detail.setRowCount(len(shown))
        for i, (action, path, size, details) in enumerate(shown):
            a = item(action)
            if action == A_QUARANTINE:
                a.setForeground(quarantine_color)
                a.setFont(bold)
            self.detail.setItem(i, 0, item(step_for(action, details)))
            self.detail.setItem(i, 1, a)
            self.detail.setItem(i, 2, item(path))
            self.detail.setItem(i, 3, item(fmt_bytes(size) if size else "", size, align_right=True))
            self.detail.setItem(i, 4, item(details))
        self.detail.setSortingEnabled(True)
        if not self._detail_layout_set:
            self.detail.resizeColumnToContents(0)
            self.detail.resizeColumnToContents(1)
        if len(rows) > MAX_ROWS:
            self.cap_label.setText(f"Showing the first {MAX_ROWS:,} of {len(rows):,}. Use the filter, "
                                   "or Export CSV for the full list.")
        elif needle and len(rows) != len(source):
            self.cap_label.setText(f"{len(rows):,} of {len(source):,} match the filter.")
        else:
            self.cap_label.setText("")

    # ------------------------------------------------------------------ approval
    def selected_categories(self) -> list[str]:
        keys = {self.summary.item(ix.row(), 0).data(KEY_ROLE) for ix in self.summary.selectionModel().selectedRows()}
        return [k for k, _, approvable in ROWS if approvable and k in keys]

    def _update_buttons(self) -> None:
        pr = self.current
        plan = pr.plan
        sel = self.selected_categories()
        self.clear_btn.setEnabled(bool(sel))
        seen = getattr(self, "quarantine_seen", True)
        self.reviewed.setEnabled(seen)
        self.reviewed.setToolTip("" if seen else "Open the quarantine list first (Show: Quarantine list).")
        if not seen and self.reviewed.isChecked():
            self.reviewed.setChecked(False)
        if pr.blocking or plan is None:
            self.run_btn.setText("Run")
            self.run_btn.setEnabled(False)
            self.selection_label.setText("")
            return
        if plan.is_empty:
            self.run_btn.setText("Nothing to do")
            self.run_btn.setEnabled(False)
            self.selection_label.setText("The backup is already up to date.")
            return
        if sel:
            batch = self._batch_rels() if "quarantine_deleted" in sel else None
            sub = plan.restricted(set(sel), batch)
            n = sum(sub.category_count(c) for c in sel)
            to_write = sum(c.entry.size for c in sub.copies) + sum(u.entry.size for u in sub.updates)
            large = [w for w, on in (
                ("removal", bool(pr.mass_delete) and "quarantine_deleted" in sel and batch is None),
                ("replacement", bool(pr.mass_update) and "updated" in sel),
            ) if on]
            needs_mass_ok = bool(large)
            label = f"Sync selected ({n:,} changes)"
            if batch is not None:
                label = f"Sync selected ({n:,} changes, quarantine batch {self._batch_index() + 1} of {len(self.batches)})"
            self.run_btn.setText(label)
            self.run_btn.setEnabled(not needs_mass_ok or self.reviewed.isChecked())
            names = [LABELS[c] for c in sel]
            if batch is not None:
                names = [f"{LABELS[c]} (batch {self._batch_index() + 1} of {len(self.batches)}, {len(batch):,} files)"
                         if c == "quarantine_deleted" else LABELS[c] for c in sel]
            text = "<b>Approved:</b> " + ", ".join(names) + f". {n:,} changes, {fmt_bytes(to_write)} to write."
            if needs_mass_ok and not self.reviewed.isChecked():
                text += (f" <span style='color:{text_color('amber', self)}'>Tick the box to allow the large "
                         f"{' and '.join(large)}.</span>")
            self.selection_label.setText(text)
        else:
            self.run_btn.setText("Sync all changes")
            self.run_btn.setEnabled(self.reviewed.isChecked())
            self.selection_label.setText(
                "No rows selected. Tick the box to approve <b>all</b> changes." if not self.reviewed.isChecked()
                else "<b>All changes approved.</b>"
            )

    def _batch_rels(self) -> set[str] | None:
        bi = self._batch_index()
        return None if bi is None else {q.old.rel for q in self.batches[bi]}

    def _run(self) -> None:
        pr = self.current
        assert pr.plan is not None
        sel = self.selected_categories()
        only = sel or None
        batch = self._batch_rels() if "quarantine_deleted" in sel else None
        allow_mass = bool(pr.mass_delete) and self.reviewed.isChecked() and batch is None
        allow_update = bool(pr.mass_update) and self.reviewed.isChecked() and (not sel or "updated" in sel)
        self.run_requested.emit(pr, pr.plan.signature(), allow_mass, only, batch, allow_update)
        self.accept()

    def _export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export preview", os.path.expanduser("~/filesync-preview.csv"), "CSV (*.csv)")
        if not path:
            return
        try:
            ensure_outside_sources(path, self.source_roots)
        except SafetyError as e:
            QMessageBox.warning(self, "Not allowed", e.message)
            return
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["pair", "step", "action", "path", "size", "details"])
            for r in self.results:
                if r.plan:
                    for key in ALL_ORDER[:3] + ["quarantine_replaced"] + ALL_ORDER[3:]:
                        step = "1 quarantine" if key in ("quarantine_deleted", "moved", "folders_remove") else (
                            "-" if key in ("protected", "skipped") else "3 write")
                        for action, p, size, details in detail_rows(r.plan, key):
                            w.writerow([r.pair.name, step, action, p, size, details])
