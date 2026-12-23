"""Main window: page list | page image | receipt form."""
from __future__ import annotations

import html
import json
import random
import uuid
import traceback
from pathlib import Path

from PySide6.QtCore import QEvent, QSize, QThreadPool, QTimer, QUrl, Qt
from shiboken6 import isValid
from PySide6.QtGui import QAction, QBrush, QDesktopServices, QKeySequence, QPalette, QShortcut
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QFrame, QLabel, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
    QHBoxLayout, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSplitter, QStackedWidget,
    QToolBar,
    QVBoxLayout, QWidget,
)

from ..core import browse, checks, config, duplicates, pdf, reclog, recognize, upload
from ..core.learnings import Learnings
from ..core.ledger import Ledger
from ..core.config import Settings
from ..core.models import ME_ID, PageKind, PageState, PageStatus, ReceiptDraft, ReferenceData, Session
from ..core.session import open_session, save_session
from ..core.wint import WintClient, receipt_post_body
from . import empty_states as es
from . import icons as app_icons
from . import theme
from .address_book import AddressBookDialog
from .browser import BrowserWindow
from .image_view import ImagePane
from .receipt_form import ReceiptForm, format_amount
from .settings_dialog import SettingsDialog
from . import workers
from .workers import Job

STATUS_COLORS = theme.STATUS
STATUS_LABELS = {
    PageStatus.NEW: "waiting", PageStatus.RECOGNIZING: "AI reading", PageStatus.NEEDS_REVIEW: "needs review",
    PageStatus.APPROVED: "approved", PageStatus.SKIPPED: "skipped", PageStatus.UPLOADING: "uploading",
    PageStatus.UPLOADED: "uploaded", PageStatus.FAILED: "failed", PageStatus.DUPLICATE: "duplicate",
}
REFERENCE_CACHE = "reference.json"
DISPLAY_DPI = 150
DISPLAY_MAX_SIDE = 2400  # px; big scans would otherwise take seconds to render
RECOGNITION_MAX_SIDE = 2000  # px; Claude scales larger images down anyway


def _log_quietly(path: Path | None, entry: dict) -> None:
    """A recognition log write that fails must not turn a good recognition into a failed one."""
    try:
        reclog.write(path, entry)
    except OSError:
        traceback.print_exc()


class MainWindow(QMainWindow):
    def log_event(self, event: str, **fields) -> None:
        _log_quietly(self.settings.recognition_log_path(), {"event": event, **fields})

    def __init__(self, settings: Settings):
        super().__init__()
        self.settings = settings
        self.session: Session | None = None
        self.reference: ReferenceData | None = self._load_cached_reference()
        self._display_cache: dict[tuple[int, int], bytes] = {}  # (page, rotation) → PNG
        self._jobs: set[Job] = set()  # keep Python refs until the signals fire
        self._upload_queue: list[int] = []
        self._upload_total = self._upload_done = 0
        self._upload_cancelled = False
        self._browser: BrowserWindow | None = None
        workers.on_error = lambda tag, msg, tb: self.log_event("error", where="background job", job=tag,
                                                                error=msg, traceback=tb)
        self._allow_similar: set[str] = set()  # client ids the user chose to upload despite a similar receipt
        self._reference_loading = False
        self._recognize_after_reference = False  # a PDF was opened before the categories arrived
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(settings.parallel_recognitions)
        # Page images for the screen render on their own thread, so they never queue behind AI jobs.
        self.render_pool = QThreadPool(self)
        self.render_pool.setMaxThreadCount(1)
        self._rendering: set[tuple[int, int]] = set()
        self._save_timer = QTimer(self, singleShot=True, interval=400, timeout=self._save_now)

        self.setWindowTitle("Wint receipts")
        self.resize(1740, 1000)

        self.setStyleSheet(theme.STYLE_SHEET)
        self.setAcceptDrops(True)

        self.page_list = QListWidget()
        self.page_list.setObjectName("pages")
        self.page_list.setMinimumWidth(320)
        self.page_list.currentRowChanged.connect(self._show_page)
        self.page_list.itemSelectionChanged.connect(self._update_totals)
        self.page_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.page_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.page_list.customContextMenuRequested.connect(self._show_page_menu)
        self.image_pane = ImagePane()
        self.image_pane.rotate_requested.connect(self._rotate)
        self.image = self.image_pane.view
        self.image.setAcceptDrops(False)  # let PDF drops reach the window
        self.image.viewport().setAcceptDrops(False)
        self.form = ReceiptForm()
        self.form.set_reference(self.reference)
        self.form.changed.connect(self._form_changed)
        self.form.approve_requested.connect(self._approve)
        self.form.rerecognize_requested.connect(lambda: self._recognize([self._current_index()], force=True))
        self._deleted_stack: list[int] = []  # for Ctrl+Z, most recent last
        self.learnings = self._load_learnings()

        self._build_empty_states()
        self.list_stack = self._stack(self.list_empty, self.page_list)
        self.image_stack = self._stack(self.image_empty, self.image_pane)
        form_scroll = QScrollArea()
        form_scroll.setWidgetResizable(True)
        form_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        form_scroll.setFrameShape(QFrame.Shape.NoFrame)
        form_scroll.setWidget(self.form)
        self.form_stack = self._stack(self.form_empty, self.form_waiting, form_scroll)

        split = QSplitter()
        split.setHandleWidth(1)  # 1 px divider as in the design
        split.addWidget(self.list_stack)
        split.addWidget(self.image_stack)
        split.addWidget(self.form_stack)
        split.setStretchFactor(1, 3)
        split.setStretchFactor(2, 2)
        split.setSizes([420, 760, 560])
        self.setCentralWidget(split)

        self._build_toolbar()
        self.restore_btn = QPushButton()
        self.restore_btn.setFlat(True)
        self.restore_btn.setObjectName("link")
        self.restore_btn.clicked.connect(self._restore_all)
        self.restore_btn.hide()
        self.statusBar().addWidget(self.restore_btn)
        self.totals_label = QLabel()
        self.statusBar().addWidget(self.totals_label)
        self.ai_busy = QWidget()
        busy = QHBoxLayout(self.ai_busy)
        busy.setContentsMargins(0, 0, 8, 0)
        self.ai_busy_icon = QLabel()
        self.ai_busy_icon.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.ai_busy_bar = QProgressBar()
        self.ai_busy_bar.setRange(0, 0)  # indeterminate: moves while the AI works
        self.ai_busy_bar.setTextVisible(False)
        self.ai_busy_bar.setFixedWidth(self.fontMetrics().averageCharWidth() * 12)
        self.ai_busy_bar.setMaximumHeight(self.fontMetrics().height() // 2 + 2)
        self.ai_busy_label = QLabel()
        for w in (self.ai_busy_icon, self.ai_busy_bar, self.ai_busy_label):
            busy.addWidget(w)
        self.ai_busy.hide()
        self.statusBar().addPermanentWidget(self.ai_busy)
        self.upload_busy = QWidget()
        up = QHBoxLayout(self.upload_busy)
        up.setContentsMargins(0, 0, 8, 0)
        self.upload_busy_icon = QLabel()
        self.upload_busy_icon.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.upload_busy_bar = QProgressBar()
        self.upload_busy_bar.setTextVisible(False)
        self.upload_busy_bar.setFixedWidth(self.fontMetrics().averageCharWidth() * 12)
        self.upload_busy_bar.setMaximumHeight(self.fontMetrics().height() // 2 + 2)
        self.upload_busy_label = QLabel()
        self.upload_cancel_btn = QPushButton("Cancel")
        self.upload_cancel_btn.setFlat(True)
        self.upload_cancel_btn.setObjectName("link")
        self.upload_cancel_btn.clicked.connect(self._cancel_uploads)
        for w in (self.upload_busy_icon, self.upload_busy_bar, self.upload_busy_label, self.upload_cancel_btn):
            up.addWidget(w)
        self.upload_busy.hide()
        self.statusBar().addPermanentWidget(self.upload_busy)
        # Loading categories etc. from Wint; no steps to count, so the bar just moves.
        self.reference_busy = QWidget()
        ref_row = QHBoxLayout(self.reference_busy)
        ref_row.setContentsMargins(0, 0, 0, 0)
        ref_bar = QProgressBar()
        ref_bar.setRange(0, 0)
        ref_bar.setTextVisible(False)
        ref_bar.setFixedWidth(120)
        ref_row.addWidget(QLabel("Loading Wint data…"))
        ref_row.addWidget(ref_bar)
        self.reference_busy.hide()
        self.statusBar().addPermanentWidget(self.reference_busy)
        self.status_label = QLabel()
        self.status_label.setTextFormat(Qt.TextFormat.RichText)
        self.status_label.linkActivated.connect(self._open_event_log)
        self.statusBar().addPermanentWidget(self.status_label)
        self._update_status()
        self._sync_panes()
        QTimer.singleShot(0, self._refresh_reference)

    # ---- empty states

    @staticmethod
    def _stack(*widgets) -> QStackedWidget:
        s = QStackedWidget()
        for w in widgets:
            s.addWidget(w)
        return s

    def _build_empty_states(self) -> None:
        self.list_empty = es.EmptyState(
            es.PAGES_SVG, "Pages", "Every page of the PDF shows up here with its date, amount and supplier.",
            width_em=8)
        for s in (PageStatus.NEEDS_REVIEW, PageStatus.APPROVED, PageStatus.UPLOADED, PageStatus.DUPLICATE,
                  PageStatus.SKIPPED, PageStatus.FAILED):
            self.list_empty.add_row(STATUS_LABELS[s], icon=es.status_dot(STATUS_COLORS[s], 16, s is PageStatus.UPLOADED))
        self.image_empty = es.EmptyState(
            es.RECEIPTS_SVG, "Open a PDF of scanned receipts",
            "Drag a PDF onto this window, or click <b>Open PDF</b>. Each page should hold one receipt.",
            width_em=16)
        for lead, text in (("1 · Open", "Claude AI reads every page: date, amount, VAT, supplier, category."),
                           ("2 · Review", "check the AI's reading against the scan, fix what's marked, approve."),
                           ("3 · Upload", "each approved receipt goes to Wint with only its own page.")):
            self.image_empty.add_row(text, lead=lead)
        self.image_empty.add_button("Open PDF…", self._open_dialog, primary=True,
                                    icon=app_icons.icon("open"))
        self.image_empty.finish_buttons()
        self.form_empty = es.EmptyState(
            es.FORM_SVG, "Receipt details",
            "The fields Claude AI read from the selected page appear here, ready to check.<br><br>"
            f"<span style='color:{theme.WARNING_TEXT}'>Amber</span>: the AI wasn't sure, compare with the scan.<br>"
            f"<span style='color:{theme.ERROR_TEXT}'>Red</span>: must be fixed before approving.<br><br>"
            "<b>Ctrl+Enter</b> approve &nbsp;·&nbsp; <b>PgUp/PgDn</b> previous/next page<br>"
            "Scroll on the image to zoom, double-click to fit.",
            width_em=10)
        self.form_waiting = es.EmptyState(es.READING_SVG, "", "", width_em=10)
        self._waiting_buttons = [
            self.form_waiting.add_button("Read with AI", lambda: self._recognize([self._current_index()], force=True),
                                         primary=True),
        ]
        self.form_waiting.finish_buttons()

    def _sync_panes(self) -> None:
        """Show placeholders when there is nothing to show yet."""
        has_pdf = self.session is not None and bool(self.session.pages)
        self.list_stack.setCurrentIndex(1 if has_pdf else 0)
        self.image_stack.setCurrentIndex(1 if has_pdf else 0)
        p = self._page(self._current_index()) if has_pdf else None
        if p is None:
            self.form_stack.setCurrentIndex(0)
        elif p.draft is None:
            if p.status is PageStatus.RECOGNIZING:
                self.form_waiting.set_text("Claude AI is reading this receipt…",
                                           "Usually a few seconds per page. You can review other pages meanwhile.")
            elif p.status is PageStatus.FAILED:
                self.form_waiting.set_text("AI reading failed", f"{p.error or 'Unknown error'}<br><br>Try again, or skip the page.")
            elif p.status is PageStatus.SKIPPED:
                self.form_waiting.set_text("Page skipped", "Read it with AI if it does hold a receipt.")
            else:
                self.form_waiting.set_text("Not read yet", "Let the AI read this page to fill in the receipt fields.")
            busy = p.status is PageStatus.RECOGNIZING
            for b in self._waiting_buttons:
                b.setVisible(not busy)
            self.form_stack.setCurrentIndex(1)
        else:
            self.form_stack.setCurrentIndex(2)

    def _fit_icons(self) -> None:
        h = round(self.fontMetrics().height() * 1.15)
        gap = max(4, round(h * 0.3))  # icon-to-label gap (design: 6 px at 18 px icons)
        self._toolbar.setIconSize(QSize(h + gap, h))

    def changeEvent(self, event):  # noqa: N802 - Qt API
        if event.type() == QEvent.Type.FontChange and hasattr(self, "_toolbar"):
            self._fit_icons()
        super().changeEvent(event)

    def dragEnterEvent(self, event):  # noqa: N802 - Qt API
        if any(u.toLocalFile().lower().endswith(".pdf") for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):  # noqa: N802
        for u in event.mimeData().urls():
            if u.toLocalFile().lower().endswith(".pdf"):
                self.open_pdf(Path(u.toLocalFile()))
                event.acceptProposedAction()
                return

    # ---- toolbar

    def _build_toolbar(self) -> None:
        tb = QToolBar("Main")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._toolbar = tb
        self._fit_icons()
        self.addToolBar(tb)
        icons = {
            "Wint receipts": "browse", "Open PDF…": "open", "Read all with AI": "recognise", "Previous": "previous", "Next": "next",
            "Preview request": "preview", "Upload approved": "upload",
            "Address book": "people", "Reload Wint data": "reload", "Settings…": "settings",
        }

        def act(text, slot, shortcut=None, tip=None):
            a = QAction(app_icons.icon(icons[text]), text, self)
            a.triggered.connect(slot)
            if shortcut:
                a.setShortcut(QKeySequence(shortcut))
            if tip:
                a.setToolTip(tip)
            tb.addAction(a)
            tb.widgetForAction(a).setFocusPolicy(Qt.FocusPolicy.NoFocus)  # no focus frame on toolbar buttons
            return a

        act("Open PDF…", self._open_dialog, QKeySequence.StandardKey.Open)
        self.recognize_act = act("Read all with AI", self._read_with_ai,
                                 tip="Let Claude AI read the pages; asks before reading pages again")
        tb.addSeparator()
        act("Previous", lambda: self._step(-1), "PgUp")
        act("Next", lambda: self._step(1), "PgDown")
        tb.addSeparator()
        act("Preview request", self._preview_request, tip="Show the JSON that would be sent to Wint for this page")
        self.upload_act = act("Upload approved", lambda: self._upload_approved())
        tb.addSeparator()
        act("Wint receipts", self._open_browser, "Ctrl+B", tip="Browse the receipts already in Wint")
        act("Address book", self._open_address_book, tip="Add, edit or remove the people you pick as participants")
        self.reload_action = act("Reload Wint data", self._reload_reference, tip="Reload categories and payment methods from Wint")
        act("Settings…", self._open_settings, "Ctrl+,")
        undo = QAction(self)
        undo.setShortcut(QKeySequence.StandardKey.Undo)
        undo.triggered.connect(self._restore_last)
        self.addAction(undo)
        QShortcut(QKeySequence.StandardKey.Delete, self.page_list, self._delete_page,
                  context=Qt.ShortcutContext.WidgetShortcut)
        approve = QAction(self)
        approve.setShortcuts([QKeySequence("Ctrl+Return"), QKeySequence("Ctrl+Enter")])
        approve.triggered.connect(self._approve)
        self.addAction(approve)

    # ---- Wint

    def _client(self, allow_writes: bool = False) -> WintClient | None:
        creds = config.resolve_credentials(self.settings)
        if not creds.complete:
            return None
        return WintClient(creds, base_url=self.settings.wint_base_url, log_path=self.settings.request_log_path(),
                          allow_writes=allow_writes)

    def _load_cached_reference(self) -> ReferenceData | None:
        path = config.cache_dir() / REFERENCE_CACHE
        try:
            return ReferenceData.model_validate_json(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _reload_reference(self) -> None:
        """The toolbar button: a click must not end in nothing but a passing status message."""
        if self._client() is None:
            answer = QMessageBox.question(
                self, "Reload Wint data",
                "No Wint user name and API key are saved, so categories can't be loaded.\n\nOpen Settings now?")
            if answer == QMessageBox.StandardButton.Yes:
                self._open_settings()
            return
        self._refresh_reference()

    def _set_reference_loading(self, loading: bool) -> None:
        self._reference_loading = loading
        self.reference_busy.setVisible(loading)
        self.reload_action.setEnabled(not loading)

    def _refresh_reference(self) -> None:
        client = self._client()
        if client is None:
            self.statusBar().showMessage("Wint credentials are not set — open Settings")
            return
        self.statusBar().showMessage("Loading categories and payment methods from Wint…")
        self._set_reference_loading(True)

        def work():
            try:
                return client.reference_data()
            finally:
                client.close()

        self._run(Job("reference", work), self._reference_loaded, self._reference_failed)

    def _reference_loaded(self, _tag, ref: ReferenceData) -> None:
        self._set_reference_loading(False)
        self.reference = ref
        path = config.cache_dir() / REFERENCE_CACHE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(ref.model_dump_json(indent=2), encoding="utf-8")
        self.form.set_reference(ref)
        self.log_event("wint_data_loaded", company=ref.company_name, categories=len(ref.categories),
                       payment_methods=len(ref.payment_methods), persons=len(ref.persons))
        self.statusBar().showMessage(
            f"{ref.company_name}: {len(ref.categories)} categories, {len(ref.payment_methods)} payment methods", 6000)
        self._fill_default_payment_method()
        self._update_status()
        self._recognize_if_waiting()

    def _reference_failed(self, _tag, msg: str) -> None:
        self._set_reference_loading(False)
        self.log_event("wint_data_failed", error=msg)
        self.statusBar().showMessage(f"Could not load Wint data: {msg}")
        self._recognize_if_waiting()  # recognise without categories rather than not at all

    def _recognize_if_waiting(self) -> None:
        if self._recognize_after_reference:
            self._recognize_after_reference = False
            self._recognize(None)

    def _default_payment_method(self) -> int | None:
        """The configured default, otherwise the first available payment method."""
        if self.settings.default_payment_method_id is not None:
            return self.settings.default_payment_method_id
        methods = self.reference.payment_methods if self.reference else []
        return methods[0].id if methods else None

    def _fill_default_payment_method(self) -> None:
        default = self._default_payment_method()
        if default is None or not self.session:
            return
        for p in self.session.pages:
            if p.draft and p.draft.payment_method_id is None and p.status in (
                    PageStatus.NEEDS_REVIEW, PageStatus.FAILED, PageStatus.SKIPPED):
                p.draft.payment_method_id = default
                self._after_page_change(p.index)

    # ---- jobs

    def _run(self, job: Job, on_done, on_failed, pool: QThreadPool | None = None) -> None:
        self._jobs.add(job)

        def deliver(handler, tag, value):
            self._jobs.discard(job)
            if isValid(self):  # the window may be gone by the time a background job finishes
                handler(tag, value)

        job.signals.done.connect(lambda tag, res: deliver(on_done, tag, res))
        job.signals.failed.connect(lambda tag, msg: deliver(on_failed, tag, msg))
        (pool or self.pool).start(job)

    # ---- opening

    def _open_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Open PDF of receipts", str(Path.home()), "PDF files (*.pdf)")
        if path:
            self.open_pdf(Path(path))

    def open_pdf(self, path: Path) -> None:
        try:
            session = open_session(path)
        except Exception as e:  # noqa: BLE001
            self.log_event("open_failed", pdf=str(path), error=str(e), traceback=traceback.format_exc())
            QMessageBox.critical(self, "Open PDF", f"Could not open {path.name}: {e}")
            return
        self._restore_uploads(session)
        self.log_event("pdf_opened", pdf=session.pdf_path, pdf_sha256=session.pdf_sha256,
                       pages=len(session.pages), uploaded=sum(p.wint_receipt_id is not None for p in session.pages))
        self.session = session
        self._display_cache.clear()
        self._rendering.clear()
        self.setWindowTitle(f"Wint receipts — {path.name}")
        self.page_list.clear()
        self._deleted_stack = []
        for p in session.pages:
            self.page_list.addItem(QListWidgetItem())
            self._refresh_item(p.index)
        visible = [p for p in session.pages if not p.deleted]
        self.page_list.setCurrentRow(next((p.index for p in visible if p.status in (PageStatus.NEEDS_REVIEW, PageStatus.NEW)),
                                          visible[0].index if visible else -1))
        self._fill_default_payment_method()
        self._update_status()
        if any(p.status is PageStatus.NEW for p in session.pages):
            if self.reference is None and self._reference_loading:
                # Wait for the categories so Claude can suggest one.
                self._recognize_after_reference = True
                self.statusBar().showMessage("Waiting for Wint categories before recognising…")
            else:
                self._recognize(None)

    # ---- page list

    def _page(self, index: int) -> PageState | None:
        if self.session and 0 <= index < len(self.session.pages):
            return self.session.pages[index]
        return None

    def _current_index(self) -> int:
        return self.page_list.currentRow()

    def _owner_of(self, index: int) -> int | None:
        """Index of the receipt page this page is attached to, if it is attached to another one."""
        for p in self.session.pages if self.session else []:
            if p.index != index and p.draft and index in p.draft.pages:
                return p.index
        return None

    def _refresh_item(self, index: int) -> None:
        p = self._page(index)
        item = self.page_list.item(index)
        if p is None or item is None:
            return
        owner = self._owner_of(index)
        d = p.draft
        if owner is not None:
            detail = f"attached to page {owner + 1}"
        elif p.status is PageStatus.SKIPPED:
            detail = p.recognition.page_kind.value.replace("_", " ") if p.recognition else "skipped"
        elif p.status is PageStatus.DUPLICATE and p.duplicate_of is not None:
            slip = p.recognition is not None and p.recognition.page_kind is PageKind.PAYMENT_SLIP
            detail = f"duplicate of page {p.duplicate_of + 1}" + (" · payment slip" if slip else "")
        elif d and (d.date or d.amount):
            detail = " · ".join(x for x in (
                d.date.isoformat() if d.date else "?",
                f"{format_amount(d.amount)} {d.currency}" if d.amount is not None else "?",
                self._category_name(d.category_id)) if x)
        elif p.status is PageStatus.FAILED:
            detail = "failed"
        else:
            detail = STATUS_LABELS[p.status]
        if p.wint_receipt_id is not None:
            detail += f"  ·  ☁ Wint #{p.wint_receipt_id}"
        item.setText(f"{index + 1}.  {detail}")
        item.setIcon(es.status_dot(STATUS_COLORS[p.status], 14 if p.status is PageStatus.UPLOADED else 12,
                                   check=p.status is PageStatus.UPLOADED))
        dim = p.status in (PageStatus.SKIPPED, PageStatus.DUPLICATE) or owner is not None
        item.setForeground(QBrush(self.palette().color(
            QPalette.ColorRole.PlaceholderText if dim else QPalette.ColorRole.Text)))
        item.setToolTip(p.error or STATUS_LABELS[p.status])
        item.setHidden(p.deleted)

    def _fill_reason(self, p: PageState) -> None:
        """Representation gets the usual reason in the draft itself, not only in the form: pages approved
        from the list menu are never shown in the form."""
        d = p.draft
        if d is not None and not d.intent.strip() and checks.is_representation(self._category_name(d.category_id)):
            d.intent = checks.DEFAULT_REASON

    def _suggest_participants(self, p: PageState) -> bool:
        """Pre-tick one guest on a representation receipt: the last one for this supplier, else a random
        person from the address book. It stays marked as a suggestion until the user approves."""
        d, rec, ref = p.draft, p.recognition, self.reference
        if d is None or ref is None or d.participants_reviewed or d.participants_suggested \
                or not checks.is_representation(self._category_name(d.category_id)) \
                or any(q.id != ME_ID for q in d.persons) or p.status not in (PageStatus.NEEDS_REVIEW, PageStatus.FAILED):
            return False
        book = {q.id: q for q in ref.persons}
        remembered = self.learnings.participants_for(d.supplier_name, rec.supplier_org_number if rec else None) \
            if self.learnings else []
        guests = [book[pid] for pid, _ in remembered if pid in book][:1]
        if not guests:
            others = [q for q in ref.persons if q.id != ME_ID]
            guests = [random.choice(others)] if others else []
        if not guests:
            return False
        d.persons = ([ref.me] if ref.me else []) + guests
        d.participants_suggested = True
        return True

    def _category_name(self, category_id: int | None) -> str:
        cats = self.reference.categories if self.reference else []
        return next((c.name for c in cats if c.id == category_id), "")

    def _show_page(self, index: int) -> None:
        p = self._page(index)
        if p is None:
            self.image.set_png(None)
            self.form.set_page(None, None)
            self._sync_panes()
            return
        if self._suggest_participants(p):
            self._schedule_save()
        self._show_image(p)
        self.image_pane.set_rotation_enabled(p.wint_receipt_id is None and p.status is not PageStatus.UPLOADING)
        if p.draft and p.draft.payment_method_id is None and p.status is not PageStatus.UPLOADED:
            if (default := self._default_payment_method()) is not None:
                p.draft.payment_method_id = default
                self._schedule_save()
        self.form.set_page(p, self._owner_of(index))
        self._run_checks()
        self._sync_panes()

    def _show_image(self, p: PageState, keep_view: bool = False) -> None:
        """Show the page image; renders it in the background if it isn't cached yet."""
        key = (p.index, p.rotation)
        if key in self._display_cache:
            self.image.set_png(self._display_cache[key], keep_view=keep_view)
            self._prefetch(p.index + 1)
            return
        self.image.set_png(None)  # don't keep showing the previous page while this one renders
        self._render_async(key)

    def _render_async(self, key: tuple[int, int]) -> None:
        if key in self._rendering or key in self._display_cache or not self.session:
            return
        self._rendering.add(key)
        path, (index, rotation) = Path(self.session.pdf_path), key
        job = Job(key, lambda: pdf.render_png(path, index, DISPLAY_DPI, rotation, DISPLAY_MAX_SIDE))
        self._run(job, self._rendered, self._render_failed, pool=self.render_pool)

    def _prefetch(self, index: int) -> None:
        p = self._page(index)
        if p is not None and not p.deleted:
            self._render_async((p.index, p.rotation))

    def _rendered(self, key: tuple[int, int], png: bytes) -> None:
        self._rendering.discard(key)
        self._display_cache[key] = png
        p = self._page(self._current_index())
        if p is not None and (p.index, p.rotation) == key:
            self.image.set_png(png)
            self._prefetch(p.index + 1)

    def _render_failed(self, key: tuple[int, int], msg: str) -> None:
        self._rendering.discard(key)
        self.log_event("error", where="render page", page=key[0] + 1, error=msg)
        self.statusBar().showMessage(f"Could not render page {key[0] + 1}: {msg}", 8000)

    def _rotate(self, delta: int) -> None:
        """Turn the current page; applies to the view, the next AI reading, and the uploaded PDF page."""
        p = self._page(self._current_index())
        if p is None or p.wint_receipt_id is not None or p.status is PageStatus.UPLOADING:
            return
        p.rotation = (p.rotation + delta) % 360
        self.log_event("page_rotated", page=p.index + 1, rotation=p.rotation)
        self._show_image(p)
        self._schedule_save()
        hint = " — use “Read again with AI” if it was read sideways" if p.recognition else ""
        self.statusBar().showMessage(f"Page {p.index + 1} turned to {p.rotation}°{hint}", 6000)

    def _rotations(self) -> dict[int, int]:
        return {q.index: q.rotation for q in self.session.pages if q.rotation} if self.session else {}

    def _step(self, delta: int) -> None:
        """Move to the next/previous page that is not deleted."""
        if not self.session:
            return
        i = self._current_index() + delta
        while 0 <= i < len(self.session.pages):
            if not self.session.pages[i].deleted:
                self.page_list.setCurrentRow(i)
                return
            i += delta

    def _next_needing_review(self) -> None:
        if not self.session:
            return
        n = len(self.session.pages)
        cur = self._current_index()
        for k in range(1, n + 1):
            p = self.session.pages[(cur + k) % n]
            if p.status is PageStatus.NEEDS_REVIEW and not p.deleted and self._owner_of(p.index) is None:
                self.page_list.setCurrentRow(p.index)
                return
        self._step(1)

    # ---- recognition

    def _restore_uploads(self, session: Session) -> None:
        """Pages uploaded before stay uploaded, even if the session file was lost or recreated."""
        ledger = Ledger(config.ledger_path())
        cancelled = ledger.cancelled_ids()
        for p in session.pages:
            if p.wint_receipt_id is not None and p.wint_receipt_id in cancelled:
                p.error = f"Its Wint receipt #{p.wint_receipt_id} was cancelled; it can be uploaded again"
                p.status, p.wint_receipt_id, p.client_id = PageStatus.APPROVED, None, str(uuid.uuid4())
            elif p.wint_receipt_id is None and (e := ledger.for_page(session.pdf_sha256, p.index)):
                p.status, p.wint_receipt_id, p.client_id, p.deleted = PageStatus.UPLOADED, e.wint_receipt_id, e.client_id, False

    def _read_with_ai(self) -> None:
        """Toolbar action: read unread pages; when everything is read, offer to read pages again."""
        if not self.session:
            return
        candidates = [p for p in self.session.pages if not p.deleted and p.wint_receipt_id is None
                      and self._owner_of(p.index) is None
                      and p.status not in (PageStatus.RECOGNIZING, PageStatus.UPLOADING, PageStatus.UPLOADED)]
        if any(p.status in (PageStatus.NEW, PageStatus.FAILED) for p in candidates):
            self._recognize(None)
            return
        unapproved = [p.index for p in candidates if p.status is not PageStatus.APPROVED]
        everything = [p.index for p in candidates]
        if not everything:
            self.statusBar().showMessage("Nothing to read: every page is uploaded or being read", 6000)
            return
        choice = self._ask_read_again(len(unapproved), len(everything))
        if choice == "unapproved":
            self._recognize(unapproved, force=True)
        elif choice == "all":
            self._recognize(everything, force=True)

    def _ask_read_again(self, unapproved: int, everything: int) -> str | None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Read all with AI")
        box.setText("Read the pages with AI again?")
        box.setInformativeText(
            "All pages have already been read. Reading again replaces what the AI read and any changes you "
            "made on those pages.\n\nUploaded pages are never touched. It costs about $0.03 per page.")
        plural = lambda n: f"{n} page{'s' if n != 1 else ''}"  # noqa: E731
        some = box.addButton(f"Read {plural(unapproved)} not approved yet", QMessageBox.ButtonRole.AcceptRole) \
            if unapproved else None
        every = box.addButton(f"Read all {plural(everything)} again", QMessageBox.ButtonRole.DestructiveRole) \
            if everything != unapproved else None
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        if some:
            some.setObjectName("primary")
            box.setStyleSheet(theme.STYLE_SHEET)
        box.setDefaultButton(some or cancel)
        box.exec()
        clicked = box.clickedButton()
        return "unapproved" if clicked is some and some else "all" if clicked is every and every else None

    def _recognize(self, indices: list[int] | None, force: bool = False) -> None:
        if not self.session:
            return
        if indices is None:
            indices = [p.index for p in self.session.pages if p.status in (PageStatus.NEW, PageStatus.FAILED)
                       and p.wint_receipt_id is None and not p.deleted]
        if indices:
            self.log_event("reading_started", pages=[i + 1 for i in indices], again=force, model=self.settings.claude_model)
        categories = list(self.reference.categories) if self.reference else []
        learnings_text = self.learnings.prompt_section() if self.learnings else ""
        pdf_path = Path(self.session.pdf_path)
        sha = self.session.pdf_sha256
        s = self.settings
        log = s.recognition_log_path()
        for i in indices:
            p = self._page(i)
            if p is None or p.status in (PageStatus.RECOGNIZING, PageStatus.UPLOADING, PageStatus.UPLOADED):
                continue
            if not force and p.recognition is not None:
                continue
            p.status = PageStatus.RECOGNIZING
            p.error = None
            self._refresh_item(i)

            def work(i=i, rotation=p.rotation):
                context = {"pdf": str(pdf_path), "pdf_sha256": sha, "page": i + 1, "model": s.claude_model,
                           "dpi": s.recognition_dpi, "rotation": rotation, "categories": len(categories)}
                try:
                    png = pdf.render_png(pdf_path, i, s.recognition_dpi, rotation, RECOGNITION_MAX_SIDE)
                    res = recognize.recognize_png(png, categories, claude_path=s.claude_path, model=s.claude_model,
                                                  learnings=learnings_text)
                except Exception as e:
                    _log_quietly(log, {"event": "failed", **context, "error": str(e) or type(e).__name__})
                    raise
                res.rotation_used = rotation
                _log_quietly(log, {"event": "recognized", **context, "seconds": res.seconds, "cost_usd": res.cost_usd,
                                   "turns": res.num_turns, "usage": res.usage,
                                   "recognition": res.recognition.model_dump(mode="json")})
                return res

            self._run(Job(i, work), self._recognized, self._recognition_failed)
        self._schedule_save()
        self._update_status()
        if 0 <= self._current_index() < len(self.session.pages):
            self.form.set_page(self._page(self._current_index()), self._owner_of(self._current_index()))
        self._sync_panes()

    def _recognized(self, index: int, result: recognize.RecognitionResult) -> None:
        p = self._page(index)
        if p is None:
            return
        rec = result.recognition
        p.recognition = rec
        p.recognition_cost_usd = result.cost_usd
        keep_pages = p.draft.pages if p.draft and len(p.draft.pages) > 1 else None
        p.draft = ReceiptDraft.from_recognition(rec, index, self._default_payment_method())
        if keep_pages:
            p.draft.pages = keep_pages
        if self.learnings and rec.page_kind in (PageKind.RECEIPT, PageKind.PAYMENT_SLIP):
            applied = self.learnings.apply(p.draft.supplier_name, rec.supplier_org_number, p.draft.category_id)
            p.draft.supplier_name = applied.supplier_name or ""
            p.draft.category_id = applied.category_id
            if applied.notes:
                rec.notes = " ".join(([rec.notes] if rec.notes else []) + applied.notes)
        if rec.rotation_needed % 360 and rec.page_kind is not PageKind.BLANK:
            # The AI saw the page sideways or upside down: turn it, relative to how it was shown to the AI.
            p.rotation = (result.rotation_used + rec.rotation_needed) % 360
            note = f"Page turned {rec.rotation_needed}° automatically so it reads upright."
            rec.notes = " ".join(x for x in (rec.notes, note) if x)
            if index == self._current_index():
                self._show_image(p)
        p.status = PageStatus.SKIPPED if rec.page_kind in (PageKind.BLANK, PageKind.BACK_SIDE) else PageStatus.NEEDS_REVIEW
        if rec.page_kind is PageKind.BLANK:
            # Blank pages don't get a row; they can still be brought back with "Restore deleted pages".
            p.deleted = True
            if index == self._current_index():
                self._step_away_from(index)
            self.statusBar().showMessage(f"Page {index + 1} is blank and was left out of the list", 6000)
        p.duplicate_of = None
        self._suggest_participants(p)
        self._fill_reason(p)
        self._after_page_change(index)
        self._mark_duplicates()

    def _mark_duplicates(self) -> None:
        """A payment slip next to its receipt, or a receipt scanned twice, becomes a duplicate and isn't
        uploaded. Only pages still waiting for review change; approving a duplicate overrides it."""
        if not self.session:
            return
        dups = duplicates.find_duplicates(self.session.pages)
        for p in self.session.pages:
            keep = dups.get(p.index)
            if keep is not None and p.status is PageStatus.NEEDS_REVIEW:
                p.status, p.duplicate_of = PageStatus.DUPLICATE, keep
            elif p.status is PageStatus.DUPLICATE and keep is None:
                p.status, p.duplicate_of = PageStatus.NEEDS_REVIEW, None
            elif p.status is PageStatus.DUPLICATE:
                p.duplicate_of = keep
            else:
                continue
            self._after_page_change(p.index)

    def _recognition_failed(self, index: int, msg: str) -> None:
        p = self._page(index)
        if p is None:
            return
        p.status = PageStatus.FAILED
        p.error = msg
        self._after_page_change(index)

    # ---- review

    def _form_changed(self) -> None:
        p = self._page(self._current_index())
        if p is None or p.draft is None:
            return
        p.draft = self.form.read_draft(p.draft)
        if p.status is PageStatus.APPROVED:
            p.status = PageStatus.NEEDS_REVIEW  # edits after approval need another look
        if self._suggest_participants(p):  # e.g. the category was just changed to Representation
            self.form.set_page(p, self._owner_of(p.index))
        self._refresh_item(p.index)
        self._run_checks()
        self._schedule_save()
        self._update_status()

    def _issues(self, p: PageState) -> list[checks.Issue]:
        if p.draft is None:
            return []
        issues = checks.check(p.draft, self.reference, p.recognition)
        if p.status is PageStatus.DUPLICATE and p.duplicate_of is not None:
            issues.insert(0, checks.Issue(
                checks.Level.WARNING, "pages",
                f"Same purchase as page {p.duplicate_of + 1} (same date and amount), so this page won't be "
                "uploaded. Approve it only if it's a separate purchase"))
        return issues

    def _run_checks(self) -> None:
        p = self._page(self._current_index())
        issues = self._issues(p) if p else []
        if p and self.form.date_text_invalid():
            issues.insert(0, checks.Issue(checks.Level.ERROR, "date", "Date must be YYYY-MM-DD"))
        self.form.show_issues(issues if p and p.draft else [])

    def _approve(self) -> None:
        """Approve the page shown in the form and move on to the next one needing review."""
        index = self._current_index()
        p = self._page(index)
        if p is None or p.draft is None or self._owner_of(index) is not None:
            return
        if p.status not in (PageStatus.NEEDS_REVIEW, PageStatus.FAILED, PageStatus.APPROVED, PageStatus.DUPLICATE):
            return
        p.draft = self.form.read_draft(p.draft)
        if self.form.date_text_invalid() or not self._approve_page(p):
            self._run_checks()
            self.statusBar().showMessage("Fix the errors marked in red before approving", 6000)
            return
        self._next_needing_review()

    def _approvable(self, p: PageState) -> bool:
        return (p.draft is not None and not p.deleted and self._owner_of(p.index) is None
                and p.status in (PageStatus.NEEDS_REVIEW, PageStatus.FAILED))

    def _approve_selected(self, indices: list[int]) -> None:
        """Approve several pages from the list menu; pages with red errors stay as they are."""
        if indices == [self._current_index()]:
            self._approve()
            return
        current = self._page(self._current_index())
        if current is not None and current.index in indices and current.draft is not None:
            current.draft = self.form.read_draft(current.draft)
        done, blocked = 0, []
        for i in indices:
            p = self._page(i)
            if p is not None and self._approvable(p):
                if self._approve_page(p):
                    done += 1
                else:
                    first = next(x.message for x in self._issues(p) if x.level is checks.Level.ERROR)
                    blocked.append(f"Page {i + 1}: {first}")
        self.statusBar().showMessage(f"Approved {done} page{'s' if done != 1 else ''}", 8000)
        if blocked:
            QMessageBox.warning(self, "Approve", f"Approved {done}. Not approved, fix these first:\n\n"
                                + "\n".join(blocked))

    def _approve_page(self, p: PageState) -> bool:
        self._fill_reason(p)
        if checks.blocking(self._issues(p)):
            return False
        p.status = PageStatus.APPROVED
        p.error = None
        p.duplicate_of = None
        if p.draft.participants_suggested:  # approving is the user's confirmation
            p.draft.participants_suggested, p.draft.participants_reviewed = False, True
        learned = self._learn_from(p)
        self._log_approval(p, learned)
        self._after_page_change(p.index)
        return True

    def _load_learnings(self) -> Learnings | None:
        path = self.settings.learnings_path()
        return Learnings(path) if path else None

    def _learn_from(self, p: PageState) -> list[str]:
        """Remember the user's corrections to the AI's reading, for the next readings."""
        rec, d = p.recognition, p.draft
        if not self.learnings or rec is None or d is None or rec.page_kind is not PageKind.RECEIPT:
            return []
        learned = []
        try:
            supplier = d.supplier_name or rec.supplier_name
            guests = [(q.id, q.name) for q in d.persons if q.id != ME_ID]
            if supplier and guests and checks.is_representation(self._category_name(d.category_id)):
                learned.append(self.learnings.learn_participants(supplier, rec.supplier_org_number, guests))
            if supplier and d.category_id is not None and d.category_id != rec.category_id:
                name = self._category_name(d.category_id) or str(d.category_id)
                learned.append(self.learnings.learn_category(supplier, rec.supplier_org_number, d.category_id, name))
        except OSError as e:
            self.log_event("error", where="AI learnings file", error=str(e))
            self.statusBar().showMessage(f"Could not update the AI learnings file: {e}", 8000)
            return []
        if learned:
            self.statusBar().showMessage("Learned for next time: " + "; ".join(l.split("   #")[0] for l in learned), 8000)
        return learned

    def _log_approval(self, p: PageState, learned: list[str] | None = None) -> None:
        log = self.settings.recognition_log_path()
        try:
            reclog.write(log, {
                "event": "approved", "pdf": self.session.pdf_path, "pdf_sha256": self.session.pdf_sha256,
                "page": p.index + 1, "pages": [i + 1 for i in p.draft.pages], "client_id": p.client_id,
                "changed": reclog.changed_fields(p.recognition, p.draft),
                "uncertain": p.recognition.uncertain_fields if p.recognition else [],
                "final": p.draft.model_dump(mode="json", exclude={"pages"}),
                "learned": [l.split("   #")[0] for l in learned or []],
            })
        except OSError as e:
            self.statusBar().showMessage(f"Could not write recognition log: {e}", 8000)

    def _can_delete(self, p: PageState) -> bool:
        return not p.deleted and p.wint_receipt_id is None and p.status not in (PageStatus.UPLOADING, PageStatus.RECOGNIZING)

    def _selected_indices(self) -> list[int]:
        rows = sorted(self.page_list.row(it) for it in self.page_list.selectedItems() if not it.isHidden())
        if not rows and self._current_index() >= 0:
            rows = [self._current_index()]
        return rows

    def _page_menu(self) -> QMenu:
        """Context menu for the selected pages; each action applies to the pages it fits."""
        menu = QMenu(self.page_list)
        pages = [p for i in self._selected_indices() if (p := self._page(i)) is not None]
        count = lambda items, one, many: one if len(pages) == 1 else f"{many} ({len(items)})"  # noqa: E731

        readable = [p.index for p in pages if not p.deleted and p.wint_receipt_id is None and p.status not in (
            PageStatus.RECOGNIZING, PageStatus.UPLOADING, PageStatus.UPLOADED)]
        again = any(p.recognition for p in pages)
        read = menu.addAction(app_icons.icon("recognise"),
                              count(readable, "Read again with AI" if again else "Read with AI", "Read with AI"),
                              lambda: self._recognize(readable, force=True))
        read.setEnabled(bool(readable))
        approvable = [p.index for p in pages if self._approvable(p)]
        approve = menu.addAction(count(approvable, "Approve", "Approve"), lambda: self._approve_selected(approvable))
        approve.setShortcut(QKeySequence("Ctrl+Return"))  # shown as a hint
        approve.setEnabled(bool(approvable))
        uploadable = [p.index for p in pages if p.status is PageStatus.APPROVED and p.wint_receipt_id is None
                      and not p.deleted and self._owner_of(p.index) is None]
        send = menu.addAction(app_icons.icon("upload"), count(uploadable, "Upload to Wint", "Upload to Wint"),
                              lambda: self._upload_approved(only=uploadable))
        send.setEnabled(bool(uploadable) and self.upload_act.isEnabled())
        menu.addSeparator()
        deletable = [p.index for p in pages if self._can_delete(p)]
        delete = menu.addAction("Delete page" if len(pages) == 1 else f"Delete {len(deletable)} pages",
                                lambda: self._delete_pages(deletable))
        delete.setShortcut(QKeySequence.StandardKey.Delete)  # shown as a hint; the shortcut lives on the list
        delete.setEnabled(bool(deletable))
        if pages and not deletable:
            delete.setToolTip("Uploaded pages and pages being processed can't be deleted")
        deleted = sum(q.deleted for q in self.session.pages) if self.session else 0
        if deleted:
            menu.addSeparator()
            menu.addAction(f"Restore deleted pages ({deleted})", self._restore_all)
        return menu

    def _show_page_menu(self, pos) -> None:
        item = self.page_list.itemAt(pos)
        if item is not None and not item.isSelected():
            self.page_list.setCurrentItem(item)  # right-click outside the selection acts on that page only
        self._page_menu().exec(self.page_list.viewport().mapToGlobal(pos))

    def _delete_page(self) -> None:
        """Delete key / menu: delete the selected pages (or the current one)."""
        self._delete_pages(self._selected_indices())

    def _delete_pages(self, indices: list[int]) -> None:
        targets = [i for i in indices if (p := self._page(i)) is not None and self._can_delete(p)]
        if not targets:
            self.statusBar().showMessage("These pages can't be deleted while they're processed or after upload", 6000)
            return
        for i in targets:
            self._delete_one(i)
        self.log_event("pages_deleted", pages=[i + 1 for i in targets])
        if self._current_index() in targets or self._current_index() < 0:
            self._step_away_from(self._current_index() if self._current_index() >= 0 else targets[0])
        for q in self.session.pages:
            self._refresh_item(q.index)
        self._update_status()
        which = f"Page {targets[0] + 1}" if len(targets) == 1 else f"{len(targets)} pages"
        self.statusBar().showMessage(f"{which} deleted — Ctrl+Z to restore", 6000)

    def _delete_one(self, index: int) -> None:
        p = self._page(index)
        # Detach from the receipt it belongs to, and release pages attached to it.
        owner_index = self._owner_of(index)
        if owner_index is not None:
            owner = self._page(owner_index)
            owner.draft.pages = [i for i in owner.draft.pages if i != index]
            if owner.status is PageStatus.APPROVED:
                owner.status = PageStatus.NEEDS_REVIEW
            self._refresh_item(owner_index)
        if p.draft and len(p.draft.pages) > 1:
            for i in p.draft.pages:
                q = self._page(i)
                if i != index and q is not None:
                    q.status = PageStatus.NEEDS_REVIEW if q.draft else PageStatus.NEW
            p.draft.pages = [index]
        p.deleted = True
        self._deleted_stack.append(index)
        self._schedule_save()

    def _step_away_from(self, index: int) -> bool:
        for delta in (1, -1):
            i = index + delta
            while 0 <= i < len(self.session.pages):
                if not self.session.pages[i].deleted:
                    self.page_list.setCurrentRow(i)
                    return True
                i += delta
        self.page_list.setCurrentRow(-1)
        return False

    def _restore(self, indices: list[int]) -> None:
        if indices:
            self.log_event("pages_restored", pages=[i + 1 for i in indices])
        for i in indices:
            p = self._page(i)
            if p is not None and p.deleted:
                p.deleted = False
                self._refresh_item(i)
        if indices:
            self.page_list.setCurrentRow(indices[-1])
            self._after_page_change(indices[-1])

    def _restore_last(self) -> None:
        while self._deleted_stack:
            i = self._deleted_stack.pop()
            if self._page(i) is not None and self._page(i).deleted:
                self._restore([i])
                return

    def _restore_all(self) -> None:
        if self.session:
            self._deleted_stack.clear()
            self._restore([p.index for p in self.session.pages if p.deleted])

    def _after_page_change(self, index: int) -> None:
        self._refresh_item(index)
        if index == self._current_index():
            self.form.set_page(self._page(index), self._owner_of(index))
            self._run_checks()
            self._sync_panes()
        self._schedule_save()
        self._update_status()

    # ---- upload

    def _approved(self) -> list[PageState]:
        return [p for p in self.session.pages if p.status is PageStatus.APPROVED and not p.deleted
                and self._owner_of(p.index) is None] if self.session else []

    def _preview_request(self) -> None:
        p = self._page(self._current_index())
        if p is None or p.draft is None:
            return
        try:
            atts = upload.build_attachments(Path(self.session.pdf_path), p.draft.pages or [p.index], self._rotations(),
                                            self.settings.attachment_format)
            body = receipt_post_body(p.draft, atts, p.client_id)
        except ValueError as e:
            QMessageBox.information(self, "Preview request", str(e))
            return
        for a, b in zip(atts, body["Attachments"]):
            b["Data"] = f"<base64, {len(a.data):,} bytes of {a.content_type}>"
        text = "POST /api/Receipt\n\n" + json.dumps(body, indent=2, ensure_ascii=False)
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Request for page {p.index + 1}")
        dlg.resize(620, 560)
        view = QPlainTextEdit(text)
        view.setReadOnly(True)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(dlg.reject)
        lay = QVBoxLayout(dlg)
        lay.addWidget(view)
        lay.addWidget(bb)
        dlg.exec()

    def _upload_approved(self, only: list[int] | None = None) -> None:
        """Upload every approved receipt, or only the given pages."""
        # Pages uploaded meanwhile (e.g. from another window) are in the ledger: mark them before choosing.
        self._restore_uploads(self.session)
        for q in self.session.pages:
            self._refresh_item(q.index)
        self._update_status()
        pages = [p for p in self._approved() if only is None or p.index in only]
        if not pages:
            QMessageBox.information(self, "Upload", "No approved receipts to upload.")
            return
        if not self.settings.uploads_enabled:
            QMessageBox.information(self, "Upload", "Uploads are turned off in Settings → Upload.\n\n"
                                    "“Preview request” shows what would be sent.")
            return
        bad = [p.index + 1 for p in pages if checks.blocking(self._issues(p))]
        if bad:
            QMessageBox.warning(self, "Upload", f"Pages {', '.join(map(str, bad))} have errors; fix them first.")
            return
        totals: dict[str, float] = {}
        for p in pages:
            totals[p.draft.currency] = totals.get(p.draft.currency, 0) + (p.draft.amount or 0)
        summary = ", ".join(f"{format_amount(v)} {k}" for k, v in totals.items())
        company = self.reference.company_name if self.reference else "Wint"
        if QMessageBox.question(self, "Upload to Wint",
                                f"Create {len(pages)} receipt(s) in {company}, total {summary}?\n\n"
                                "This writes to your real bookkeeping.") != QMessageBox.StandardButton.Yes:
            return
        self._upload_queue = [p.index for p in pages]
        self._upload_total, self._upload_done, self._upload_cancelled = len(pages), 0, False
        self.log_event("upload_started", pdf=self.session.pdf_path, pages=[p.index + 1 for p in pages],
                       total=summary)
        self.upload_act.setEnabled(False)
        self._upload_next()

    def _cancel_uploads(self) -> None:
        if not self._upload_queue:
            return
        self._upload_cancelled = True
        self._upload_queue.clear()
        self.upload_cancel_btn.setEnabled(False)
        self.upload_busy_label.setText("Cancelling — finishing the receipt being sent…")

    def _show_upload_progress(self, index: int | None) -> None:
        if index is None:
            self.upload_busy.hide()
            return
        h = self.fontMetrics().height()
        self.upload_busy_icon.setPixmap(app_icons.icon("upload").pixmap(QSize(h, h), self.devicePixelRatioF()))
        self.upload_busy_icon.setFixedSize(h, h)
        self.upload_busy_bar.setRange(0, self._upload_total)
        self.upload_busy_bar.setValue(self._upload_done)
        self.upload_busy_label.setText(
            f"Uploading {self._upload_done + 1} of {self._upload_total} · page {index + 1}…")
        self.upload_cancel_btn.setEnabled(True)
        self.upload_busy.show()

    def _upload_next(self) -> None:
        if not self._upload_queue:
            self._show_upload_progress(None)
            self.upload_act.setEnabled(True)
            self.log_event("upload_finished", uploaded=self._upload_done,
                           not_sent=self._upload_total - self._upload_done, cancelled=self._upload_cancelled)
            if self._upload_cancelled:
                left = self._upload_total - self._upload_done
                self.statusBar().showMessage(
                    f"Upload cancelled: {self._upload_done} uploaded, {left} not sent", 8000)
            else:
                self.statusBar().showMessage(f"Upload finished: {self._upload_done} uploaded", 8000)
            return
        index = self._upload_queue.pop(0)
        p = self._page(index)
        client = self._client(allow_writes=True)
        if p is None or client is None:
            self._upload_queue.clear()
            self._show_upload_progress(None)
            self.upload_act.setEnabled(True)
            return
        self._show_upload_progress(index)
        snapshot = p.model_copy(deep=True)
        rotations = self._rotations()
        pdf_path = Path(self.session.pdf_path)
        p.status = PageStatus.UPLOADING
        self._after_page_change(index)
        self._save_now()  # so a crash mid-upload is recoverable

        def work():
            try:
                return upload.upload_page(client, pdf_path, snapshot, rotations,
                                          allow_similar=snapshot.client_id in self._allow_similar,
                                          fmt=self.settings.attachment_format)
            except upload.DuplicateSuspected as e:
                return ("duplicate", [r.get("Id") for r in e.receipts])
            finally:
                client.close()

        self._run(Job(index, work), self._uploaded, self._upload_failed)

    def _uploaded(self, index: int, receipt_id) -> None:
        p = self._page(index)
        if isinstance(receipt_id, tuple):  # Wint already has a receipt with this date and amount
            ids = ", ".join(f"#{i}" for i in receipt_id[1])
            d = p.draft
            if QMessageBox.question(
                    self, "Possible duplicate",
                    f"Wint already has a receipt of {format_amount(d.amount)} {d.currency} on {d.date} ({ids}).\n\n"
                    f"Upload page {index + 1} anyway?") == QMessageBox.StandardButton.Yes:
                self.log_event("upload_duplicate", page=index + 1, wint_ids=receipt_id[1], uploaded_anyway=True)
                self._allow_similar.add(p.client_id)
                p.status = PageStatus.APPROVED
                if not self._upload_cancelled:
                    self._upload_queue.insert(0, index)
            else:
                self.log_event("upload_duplicate", page=index + 1, wint_ids=receipt_id[1], uploaded_anyway=False)
                p.status, p.error = PageStatus.APPROVED, f"Not uploaded: Wint already has {ids}"
                self._upload_total -= 1
            self._after_page_change(index)
            self._upload_next()
            return
        if p:
            try:
                Ledger(config.ledger_path()).add(
                    pdf_sha256=self.session.pdf_sha256, pdf=self.session.pdf_path, page=index, client_id=p.client_id,
                    wint_receipt_id=receipt_id, date=p.draft.date.isoformat() if p.draft and p.draft.date else None,
                    amount=p.draft.amount if p.draft else None, currency=p.draft.currency if p.draft else "",
                    supplier=p.draft.supplier_name if p.draft else "",
                    org=(p.recognition.supplier_org_number or "") if p.recognition else "")
            except OSError as e:
                self.log_event("error", where="upload ledger", page=index + 1, wint_receipt_id=receipt_id, error=str(e))
                QMessageBox.warning(self, "Upload", f"Uploaded, but the upload ledger couldn't be written: {e}")
            p.status = PageStatus.UPLOADED
            p.wint_receipt_id = receipt_id
            p.error = None
            self.log_event("uploaded", pdf=self.session.pdf_path, page=index + 1, wint_receipt_id=receipt_id,
                           client_id=p.client_id, date=p.draft.date if p.draft else None,
                           amount=p.draft.amount if p.draft else None, currency=p.draft.currency if p.draft else None)
            self._upload_done += 1
            self._after_page_change(index)
            if p.draft:
                for i in p.draft.pages:
                    self._refresh_item(i)
        self._upload_next()

    def _upload_failed(self, index: int, msg: str) -> None:
        self.log_event("upload_failed", page=index + 1, error=msg)
        p = self._page(index)
        if p:
            p.status = PageStatus.APPROVED
            p.error = f"Upload failed: {msg}"
            self._after_page_change(index)
        self._upload_queue.clear()
        self._show_upload_progress(None)
        self.upload_act.setEnabled(True)
        QMessageBox.warning(self, "Upload", f"Page {index + 1} failed to upload; remaining uploads stopped.\n\n{msg}")

    # ---- settings

    def _open_browser(self) -> None:
        if self._browser is not None and isValid(self._browser):
            self._browser.raise_()
            self._browser.activateWindow()
            return
        self._browser = BrowserWindow(self._client, self.reference, self,
                                      write_client_factory=lambda: self._client(allow_writes=True))
        self._browser.receipts_cancelled.connect(self._receipts_cancelled)
        self.log_event("browser_opened")
        self._browser.show()

    def _receipts_cancelled(self, ids: list[int]) -> None:
        """Receipts cancelled in the browser: pages of the open PDF that became them can be uploaded again."""
        self.log_event("receipts_cancelled", wint_receipt_ids=ids)
        if not self.session:
            return
        before = {p.index: p.wint_receipt_id for p in self.session.pages}
        self._restore_uploads(self.session)
        for p in self.session.pages:
            if before[p.index] != p.wint_receipt_id:
                self._after_page_change(p.index)

    def _open_address_book(self) -> None:
        if self.reference is None:
            QMessageBox.information(self, "Address book", "Wint data isn't loaded yet; check Settings → Wint API.")
            return
        dlg = AddressBookDialog(self.reference.persons, self.reference.common_person_ids,
                                lambda: self._client(allow_writes=True), self)
        dlg.exec()
        if dlg.changed:
            self._refresh_reference()

    def _open_settings(self) -> None:
        dlg = SettingsDialog(self.settings, self.reference, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self.settings = dlg.apply()
        self.log_event("settings_saved", model=self.settings.claude_model, uploads_enabled=self.settings.uploads_enabled,
                       attachment_format=self.settings.attachment_format, font_scale=self.settings.font_scale)
        self.learnings = self._load_learnings()
        self.pool.setMaxThreadCount(self.settings.parallel_recognitions)
        self._update_status()
        self._refresh_reference()

    # ---- persistence and status

    def _schedule_save(self) -> None:
        self._save_timer.start()

    def _save_now(self) -> None:
        if self.session:
            try:
                save_session(self.session)
            except OSError as e:
                self.log_event("error", where="save session", error=str(e))
                self.statusBar().showMessage(f"Could not save session: {e}", 10000)

    def _open_event_log(self, _link: str = "") -> None:
        """The failed count links here: the event log has each failure's error and traceback."""
        path = self.settings.recognition_log_path()
        if path is None or not path.exists():
            QMessageBox.information(self, "Event log", "There is no event log yet; it's turned on in Settings.")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _update_status(self) -> None:
        ref = self.reference
        parts = [html.escape(ref.company_name) if ref else "not connected to Wint"]
        if self.session:
            counts: dict[PageStatus, int] = {}
            for p in self.session.pages:
                if not p.deleted:
                    counts[p.status] = counts.get(p.status, 0) + 1
            log = self.settings.recognition_log_path()

            def count(s: PageStatus, n: int) -> str:
                text = f"{n} {STATUS_LABELS[s]}"
                if s is PageStatus.FAILED and log is not None:
                    return f"<a href='event-log' style='color:{theme.ERROR_TEXT}'>{text}</a>"
                return html.escape(text)

            parts.append(", ".join(count(s, n) for s, n in counts.items()))
            cost = sum(p.recognition_cost_usd or 0 for p in self.session.pages)
            if cost:
                parts.append(f"AI cost ${cost:.2f}")
        parts.append("uploads ON" if self.settings.uploads_enabled else "uploads off")
        deleted = sum(p.deleted for p in self.session.pages) if self.session else 0
        self.restore_btn.setText(f"Restore deleted pages ({deleted})")
        self.restore_btn.setVisible(deleted > 0)
        self.status_label.setText("   |   ".join(parts))
        reading = sum(p.status is PageStatus.RECOGNIZING and not p.deleted for p in self.session.pages) if self.session else 0
        if reading:
            h = self.fontMetrics().height()
            self.ai_busy_icon.setPixmap(app_icons.icon("recognise").pixmap(QSize(h, h), self.devicePixelRatioF()))
            self.ai_busy_icon.setFixedSize(h, h)
            self.ai_busy_label.setText(f"AI is reading {reading} page{'s' if reading != 1 else ''}…")
        self.ai_busy.setVisible(bool(reading))
        self.upload_act.setText(f"Upload approved ({len(self._approved())})")
        self._update_totals()

    def _update_totals(self) -> None:
        """Number of receipts and their total per currency: of the selection when two or more pages are
        selected, else of the whole PDF."""
        if not self.session:
            self.totals_label.setText("")
            return
        selected = sorted(self.page_list.row(it) for it in self.page_list.selectedItems() if not it.isHidden())
        indices = selected if len(selected) > 1 else [p.index for p in self.session.pages]
        receipts = [p for i in indices if (p := self._page(i)) is not None and not p.deleted and p.draft
                    and p.draft.amount is not None and self._owner_of(i) is None]
        totals = browse.format_totals(browse.sum_by_currency((p.draft.currency, p.draft.amount) for p in receipts))
        what = f"{len(selected)} selected" if len(selected) > 1 else f"{len(receipts)} receipts"
        self.totals_label.setText(f"{what}: {totals}" if receipts else f"{what}: no amounts yet")

    def closeEvent(self, event):  # noqa: N802
        self._save_timer.stop()
        self._save_now()
        if any(p.status in (PageStatus.RECOGNIZING, PageStatus.UPLOADING) for p in (self.session.pages if self.session else [])):
            if QMessageBox.question(self, "Quit", "Work is still running. Quit anyway?") != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self.log_event("app_closed")
        workers.on_error = None
        self.pool.clear()
        recognize.cancel_all()  # running claude processes would otherwise outlive the app
        self.pool.waitForDone(5000)
        self.render_pool.clear()
        self.render_pool.waitForDone(2000)  # a page render takes well under a second
        event.accept()
