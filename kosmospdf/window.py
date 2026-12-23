"""Main window, document tabs, and detachable tab bar."""
import itertools
import os
import sys
import tempfile

import pymupdf as fitz
from PySide6.QtCore import (QByteArray, QEvent, QMimeData, QPoint, QProcess, QProcessEnvironment, QRect, QSize, Qt, QTimer,
                            QUrl, qVersion)
from PySide6.QtGui import (QAction, QActionGroup, QCursor, QDesktopServices, QDrag, QGuiApplication, QIcon,
                           QIntValidator, QPalette, QKeySequence, QMouseEvent)
from PySide6.QtWidgets import (QApplication, QComboBox, QDoubleSpinBox, QFileDialog, QHBoxLayout, QWidgetAction,
                               QInputDialog, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
                               QProgressDialog, QSizePolicy, QSplitter, QStyle, QTabBar, QTabWidget,
                               QToolBar, QToolButton, QVBoxLayout, QWidget)

from . import dialogs, labels, printing, renderer, updates
from .core import (MIME_PAGES, MIME_TAB, REDACT_STYLES, PdfDocument, carried, claim_store, in_portal, is_image, is_signed, load_any, mark_redaction, mime_pdf_bytes,
                   pages_mime)
from .pageview import HIGHLIGHT_COLORS, PageView
from . import theme
from .menupanel import MenuPanel
from .theme import Colors, lucide, stylesheet, swatch
from .thumbs import ThumbPane

WINDOWS = []   # every open MainWindow, so tabs can find their way between them
_uses = itertools.count(1)     # a window's last_used: higher is more recent (see MainWindow.changeEvent)
RECENT_MAX = 12
THUMBS_WIDTH = 170      # px, the page panel's width until it is dragged wider or narrower
EMPTY_TEXT = "Open a PDF (Ctrl+O), or drop files here."


def recent_files():
    return [p for p in dialogs.settings().value("recent_files", [], type=list) if p]


def remember_recent(path):
    files = [path] + [p for p in recent_files() if p != path]
    dialogs.settings().setValue("recent_files", files[:RECENT_MAX])


def short_folder(path):
    """The last two folders of a file's location, e.g. 'Smith v Jones/Drafts'."""
    parts = os.path.dirname(path).replace(os.path.expanduser("~"), "~", 1).split(os.sep)
    return os.sep.join(parts[-2:]) if len(parts) > 2 else os.sep.join(parts)


# Lucide icon for each action (bundled in kosmospdf/icons).
LUCIDE = {
    "open": "folder-open", "save": "save", "save_as": "save", "print": "printer", "close_tab": "x",
    "new_window": "app-window",
    "combine": "combine", "images": "image", "quit": "log-out", "undo": "undo-2", "redo": "redo-2",
    "copy": "copy", "cut": "scissors", "paste": "clipboard-paste", "find": "search", "find_bar": "search",
    "cut_pages": "scissors", "copy_pages": "copy", "paste_pages": "clipboard-paste", "delete_pages": "trash-2",
    "rotate_left": "rotate-ccw", "rotate_right": "rotate-cw", "rotate_180": "refresh-ccw",
    "extract": "file-output", "insert_blank": "file-plus", "insert_file": "file-input",
    "zoom_in": "zoom-in", "zoom_out": "zoom-out", "fit_width": "move-horizontal", "fit_page": "maximize",
    "thumbs": "panel-left", "clean": "presentation", "bates": "hash", "bates_files": "files", "ocr": "scan-text", "pdfa": "file-check", "flatten": "layers",
    "redact_search": "text-search", "apply_redactions": "check-check", "redact_done": "x", "about": "info", "updates": "download",
    "redact_text": "text-select", "redact_area": "square-dashed",
    "mode_select": "text-cursor", "mode_highlight": "highlighter", "mode_typewriter": "type", "mode_redact": "eye-off",
    "mode_label": "stamp", "label_files": "stamp", "mode_hand": "hand",
}


# What each item of the toolbar (dialogs.TOOLBAR_ITEMS, arranged in Preferences) puts on
# it: actions by name, or one of the widgets kept in MainWindow._toolbar_widgets.
TOOLBAR_MEMBERS = {"thumbs": ["thumbs"], "clean": ["clean"], "open": ["open"], "save": ["save"], "print": ["print"], "ocr": ["ocr"],
                   "find": ["find_bar"], "undo": ["undo", "redo"], "page": ["page_box", "page_total"],
                   "zoom": ["zoom_out", "zoom_box", "zoom_in"], "fit": ["fit_width", "fit_page"],
                   "rotate": ["rotate_left", "rotate_right"], "pages": ["delete_pages", "extract", "insert_file"],
                   "hand": ["mode_hand"], "select": ["mode_select"], "highlight": ["highlight_button"],
                   "typewriter": ["mode_typewriter", "font_size"], "label": ["mode_label"],
                   "redact": ["mode_redact"], "bates": ["bates"], "bates_files": ["bates_files"],
                   "label_files": ["label_files"], "combine": ["combine"]}


class MainToolBar(QToolBar):
    """The main toolbar. When the window is too narrow for all of it, Qt leaves out the
    items that don't fit, starting from the right. The menu button is the first item, at
    the left, so it never goes. The Presentation View button, while it is the toolbar's
    last item, stands at the right edge outside the toolbar's layout, in room kept for it
    there, so that it stays too (see MainWindow.apply_toolbar). The » button Qt would offer for the items left out is not shown."""

    def __init__(self, title, *pinned):
        super().__init__(title)
        self.pinned = pinned              # from the right edge inwards; those hidden take no room
        for w in pinned:
            w.setParent(self)
        self.extension = self.findChild(QToolButton, "qt_toolbar_ext_button")
        if self.extension:
            self.extension.setFixedSize(0, 0)
        self.place_pinned()

    def hidden_actions(self):
        """The actions left out for want of room."""
        return [a for a in self.actions() if a.isVisible() and (w := self.widgetForAction(a)) and w.isHidden()]

    def place_pinned(self):
        shown = [w for w in self.pinned if not w.isHidden()]
        gap = self.layout().spacing()
        room = sum(w.sizeHint().width() + gap for w in shown)
        if self.contentsMargins().right() != room:
            self.setContentsMargins(0, 0, room, 0)
        inner = self.rect().marginsRemoved(self.layout().contentsMargins())
        right = inner.right()
        for w in shown:
            size = w.sizeHint()
            rect = QRect(0, 0, size.width(), min(size.height(), inner.height()))
            rect.moveCenter(inner.center())
            rect.moveRight(right)
            w.setGeometry(QStyle.visualRect(self.layoutDirection(), self.rect(), rect))
            right -= size.width() + gap

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.place_pinned()

    def event(self, e):
        done = super().event(e)
        if e.type() in (QEvent.LayoutRequest, QEvent.StyleChange, QEvent.Polish, QEvent.LayoutDirectionChange):
            self.place_pinned()
        return done


class FindBar(QToolBar):
    """Find in the document, in a bar that opens under the toolbar, near the button that
    opens it. The search starts as you type and runs a few pages at a time, beginning with the
    page in view, so a long document doesn't hold up the window."""

    def __init__(self, win):
        super().__init__("Find")
        self.win = win
        self.tab = None
        self.setObjectName("findBar")
        self.setMovable(False)
        self.setIconSize(QSize(theme.TOOLBAR_ICON, theme.TOOLBAR_ICON))
        self.toggleViewAction().setVisible(False)       # not offered in the toolbar menu
        self.edit = QLineEdit(placeholderText="Find in document")
        self.edit.setFixedWidth(300)
        self.edit.setClearButtonEnabled(True)
        self.edit.installEventFilter(self)
        self.search_icon = self.edit.addAction(QIcon(), QLineEdit.LeadingPosition)
        self.addWidget(self.edit)
        self.prev = self.addAction("Previous", lambda: self.step(-1))
        self.prev.setToolTip("Previous match (Shift+Enter)")
        self.next = self.addAction("Next", lambda: self.step(1))
        self.next.setToolTip("Next match (Enter)")
        self.addSeparator()
        self.case = self.addAction("Match Case")
        self.whole = self.addAction("Whole Words")
        for a, tip in ((self.case, "Only matches with the same capitals"),
                       (self.whole, "Only whole words, so “art” doesn't find “party”")):
            a.setCheckable(True)
            a.setToolTip(tip)
            a.toggled.connect(lambda _: self.restart())
            self.widgetForAction(a).setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.addSeparator()
        self.label = QLabel()
        self.addWidget(self.label)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.addWidget(spacer)
        self.close_action = self.addAction("Close", self.close_bar)
        self.close_action.setToolTip("Close (Esc)")
        self.typing = QTimer(self, singleShot=True, interval=250)
        self.typing.timeout.connect(self.restart)
        # Search once typing pauses; emptying the field (e.g. with its ×) clears the marks at once.
        self.edit.textChanged.connect(lambda text: self.typing.start() if text.strip() else self.restart())
        self.edit.returnPressed.connect(
            lambda: self.step(-1 if QApplication.keyboardModifiers() & Qt.ShiftModifier else 1))
        self.searching = QTimer(self, interval=0)
        self.searching.timeout.connect(self._search_more)
        self._jump = False
        self.hide()

    def apply_colors(self, colors):
        self.search_icon.setIcon(lucide("search", colors.text))
        self.prev.setIcon(lucide("chevron-up", colors.text))
        self.next.setIcon(lucide("chevron-down", colors.text))
        self.close_action.setIcon(lucide("x", colors.text))

    def eventFilter(self, obj, e):
        if obj is self.edit and e.type() == QEvent.KeyPress and e.key() == Qt.Key_Escape:
            self.close_bar()
            return True
        return super().eventFilter(obj, e)

    def open_bar(self):
        was_open = self.isVisible()
        self.show()
        self.edit.setFocus()
        self.edit.selectAll()
        if not was_open and self.edit.text().strip():
            self.restart(jump=False)        # bring back the last search's matches

    def close_bar(self):
        self.hide()
        self.searching.stop()
        self.typing.stop()
        if self.tab:
            self.tab.view.find("")
            self.tab.view.canvas.setFocus()
        self.label.clear()

    def set_tab(self, tab):
        """The window now shows this tab (or none)."""
        if tab is self.tab:
            return
        if self.tab:
            self.tab.pdoc.structure_changed.disconnect(self._restructured)
            self.tab.view.find("")
        self.tab = tab
        self.searching.stop()
        if tab:
            tab.pdoc.structure_changed.connect(self._restructured)
        if self.isVisible() and self.edit.text().strip():
            self.restart(jump=False)
        else:
            self.label.clear()

    def _restructured(self):
        # Pages were added, removed or moved, which clears the view's matches; find them again.
        if self.isVisible() and self.edit.text().strip():
            self.restart(jump=False)

    def restart(self, jump=True):
        self.typing.stop()
        if not self.tab:
            return
        self.tab.view.find(self.edit.text(), self.case.isChecked(), self.whole.isChecked())
        self._jump = jump
        self.searching.start()
        self._search_more()

    def _search_more(self):
        view = self.tab.view if self.tab else None
        if view is None:
            self.searching.stop()
            return
        done = view.find_more()
        if self._jump and view.find_hits:
            self._jump = False
            view.find_step(1)
        if done:
            self.searching.stop()
        self.show_count()

    def step(self, d):
        if not self.tab:
            return
        if self.typing.isActive() or (self.edit.text().strip() and not self.tab.view.find_hits
                                      and not self.searching.isActive()):
            self.restart(jump=d > 0)        # Enter pressed before the search began
            if d < 0:
                self.tab.view.find_step(-1)
        else:
            self.tab.view.find_step(d)
        self.show_count()

    def show_count(self):
        view = self.tab.view if self.tab else None
        n = len(view.find_hits) if view else 0
        searching = self.searching.isActive()
        if not view or not self.edit.text().strip():
            text = ""
        elif view.find_index >= 0:
            text = f"{view.find_index + 1} of {n}" + ("…" if searching else "")
        elif searching:
            text = f"Searching… {n} found" if n else "Searching…"
        else:
            text = "No matches" if not n else f"{n} match{'es' if n != 1 else ''}"
        self.label.setText(text)
        not_found = bool(view and self.edit.text().strip() and not n and not searching)
        if self.edit.property("notFound") != not_found:
            self.edit.setProperty("notFound", not_found)
            self.edit.style().unpolish(self.edit)
            self.edit.style().polish(self.edit)


def tab_text(pdoc):
    """The document's name for a tab, where a "&" would otherwise be taken as marking a
    shortcut letter and vanish: "Smith&Jones.pdf" shown as "SmithJones.pdf"."""
    return pdoc.display_name().replace("&", "&&")


def setting(key, default, allowed=None):
    """A stored choice, or the default if what is stored is damaged (a list where a word
    should be, a name no longer offered)."""
    value = dialogs.settings().value(key, default)
    if not isinstance(value, type(default)) or (allowed is not None and value not in allowed):
        return default
    return value


class DocTab(QWidget):
    """One open document: thumbnails on the left, pages on the right."""

    def __init__(self, pdoc):
        super().__init__()
        self.pdoc = pdoc
        self.thumbs = ThumbPane(pdoc)
        self.view = PageView(pdoc)
        self.splitter = QSplitter()
        self.splitter.addWidget(self.thumbs)
        self.splitter.addWidget(self.view)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setHandleWidth(1)
        self.splitter.setCollapsible(1, False)    # the panel folds away when dragged to the edge; the pages don't
        self.splitter.setSizes([THUMBS_WIDTH, 900])
        self.splitter.splitterMoved.connect(lambda *_: self.main_window() and
                                            self.main_window().thumbs_dragged(self.splitter.sizes()[0]))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.splitter)

        self.thumbs.page_clicked.connect(self.view.go_to_page)
        self.view.current_page_changed.connect(self.thumbs.follow_page)
        self.thumbs.pages_dropped.connect(self.insert_pdf_bytes)
        self.view.pages_dropped.connect(self.insert_pdf_bytes)
        self.thumbs.files_dropped.connect(self.insert_files)
        self.view.files_dropped.connect(lambda files: self.main_window().open_files(files))
        self.thumbs.context_requested.connect(self.thumb_menu)
        self.thumbs.command.connect(lambda c: {"copy": self.copy_pages, "cut": self.cut_pages,
                                               "paste": self.paste_pages, "delete": self.delete_pages}[c]())
        pdoc.modified_changed.connect(lambda _: self.update_title())

    def main_window(self):
        w = self.window()
        return w if isinstance(w, MainWindow) else None

    def update_title(self):
        w = self.main_window()
        if w:
            i = w.tabs.indexOf(self)
            if i >= 0:
                w.tabs.setTabText(i, tab_text(self.pdoc))
                w.tabs.setTabToolTip(i, self.pdoc.path or "Not saved yet")
            w.update_window_title()
            w.update_badges()

    # --- page selection helpers ---------------------------------------------------
    def target_pages(self):
        """Pages selected in the thumbnail pane, or the current page."""
        # With the panel hidden its selection can't be seen, so it isn't what a command means.
        chosen = [] if self.thumbs.isHidden() else self.thumbs.selected_pages()
        return chosen or ([self.view.current_page] if self.pdoc.page_count else [])

    def insert_point(self):
        sel = [] if self.thumbs.isHidden() else self.thumbs.selected_pages()
        return (sel[-1] + 1) if sel else min(self.view.current_page + 1, self.pdoc.page_count)

    # --- page operations ------------------------------------------------------------
    def rotate(self, delta):
        pages = self.target_pages()
        if pages:
            self.pdoc.rotate(pages, delta)
            self.thumbs.select_pages(pages)

    def copy_pages(self):
        pages = self.target_pages()
        if pages:
            QGuiApplication.clipboard().setMimeData(pages_mime(self.pdoc, pages))
            self.status(f"Copied {len(pages)} page(s).")

    def cut_pages(self):
        pages = self.target_pages()
        if not pages:
            return
        if len(pages) >= self.pdoc.page_count:
            self.status("A PDF must keep at least one page; copy instead, or close the file.")
            return
        self.copy_pages()
        self.pdoc.delete_pages(pages)
        self.status(f"Cut {len(pages)} page(s).")

    def delete_pages(self):
        pages = self.target_pages()
        if not pages:
            return
        if len(pages) >= self.pdoc.page_count:
            QMessageBox.information(self, "Delete pages", "A PDF must keep at least one page.")
            return
        self.pdoc.delete_pages(pages)
        self.status(f"Deleted {len(pages)} page(s).")

    def paste_pages(self):
        mime = QGuiApplication.clipboard().mimeData()
        at = self.insert_point()
        data = mime_pdf_bytes(mime)
        if data:
            self.insert_pdf_bytes(data, at, "What is on the clipboard")
        elif mime.hasImage():
            img = QGuiApplication.clipboard().image()
            with tempfile.TemporaryDirectory(prefix="kosmospdf-") as folder:     # (the picture isn't left behind)
                path = os.path.join(folder, "clipboard.png")
                img.save(path)
                self.insert_files([path], at)
        elif mime.hasUrls():
            self.insert_files([u.toLocalFile() for u in mime.urls() if u.isLocalFile()], at)
        else:
            self.status("The clipboard has no pages to paste.")

    def insert_pdf_bytes(self, data, at, what="What was dropped"):
        try:
            with fitz.open("pdf", data) as src:
                if src.needs_pass:
                    self.status(f"{what} is protected with a password, so its pages could not be inserted.")
                    return
                new = self.pdoc.insert_doc(src, at)
        except Exception:               # another program's data, which isn't a PDF or is a damaged one
            self.status(f"{what} could not be read as pages.")
            return
        self.thumbs.select_pages(new)
        self.status(f"Inserted {len(new)} page(s).")

    def insert_files(self, files, at):
        size = dialogs.setting("images/page_size", "Letter")
        size = "Image" if size.startswith("Image") else size
        done = 0
        for f in files:
            try:
                src = load_any(f, size)
                win = self.main_window()
                if src.needs_pass and (win is None or win.unlock(src, f) is None):
                    continue
                new = self.pdoc.insert_doc(src, at)
            except Exception as exc:
                QMessageBox.warning(self, "Insert", f"Could not read {os.path.basename(f)}:\n{exc}")
                continue
            at += len(new)
            done += 1
        self.status(f"Inserted {done} file(s).")

    def insert_from_file(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Insert pages from", dialogs.settings().value("last_dir", ""),
                                                "PDFs and images (*.pdf *.png *.jpg *.jpeg *.tif *.tiff *.bmp *.gif *.webp)")
        if files:
            self.insert_files(files, self.insert_point())

    def extract_to_new(self):
        pages = self.target_pages()
        if pages:
            pdoc = PdfDocument(fitz.open("pdf", self.pdoc.extract_bytes(pages)),
                               title=f"Pages from {os.path.splitext(self.pdoc.title)[0]}")
            pdoc.set_modified(True)
            self.main_window().add_doc(pdoc)

    def thumb_menu(self, pos):
        w = self.main_window()
        m = QMenu(self)
        for name in ("cut_pages", "copy_pages", "paste_pages", "delete_pages", None,
                     "rotate_left", "rotate_right", "rotate_180", None,
                     "extract", "insert_blank", "insert_file", None, "select_all_pages"):
            if name is None:
                m.addSeparator()
            else:
                m.addAction(w.actions_by_name[name])
        m.exec(self.thumbs.viewport().mapToGlobal(pos))

    def status(self, msg):
        w = self.main_window()
        if w:
            w.statusBar().showMessage(msg, 5000)


class DetachableTabBar(QTabBar):
    """Tabs can be reordered, dropped on another window, or dragged out to a new one.
    Dragging pages over a tab switches to it, so pages can be dropped into its thumbnails."""

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.setMovable(True)
        self.setTabsClosable(True)
        self.setAcceptDrops(True)
        self.setElideMode(Qt.ElideMiddle)
        self.setExpanding(False)
        self._press_pos = None

    def mousePressEvent(self, e):
        self._press_pos = e.position().toPoint() if e.button() == Qt.LeftButton else None
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        pos = e.position().toPoint()
        if self._press_pos is not None and e.buttons() & Qt.LeftButton and self.count():
            if not self.rect().adjusted(-20, -25, 20, 25).contains(pos):
                # Leave QTabBar's own drag-to-reorder cleanly before starting ours.
                release = QMouseEvent(QEvent.MouseButtonRelease, e.position(), e.globalPosition(),
                                      Qt.LeftButton, Qt.NoButton, e.modifiers())
                super().mouseReleaseEvent(release)
                self._press_pos = None
                self.win.drag_tab_out(self.win.tabs.currentWidget())
                return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._press_pos = None
        super().mouseReleaseEvent(e)

    def dragEnterEvent(self, e):
        m = e.mimeData()
        if m.hasFormat(MIME_TAB) or m.hasFormat(MIME_PAGES) or m.hasUrls():
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragMoveEvent(self, e):
        m = e.mimeData()
        i = self.tabAt(e.position().toPoint())
        if (m.hasFormat(MIME_PAGES)) and i >= 0 and i != self.currentIndex():
            self.setCurrentIndex(i)
        e.setDropAction(Qt.MoveAction if m.hasFormat(MIME_TAB) else Qt.CopyAction)
        e.accept()

    def dropEvent(self, e):
        m = e.mimeData()
        i = self.tabAt(e.position().toPoint())
        if m.hasFormat(MIME_TAB):
            self.win.accept_tab_drop(m, i)
            e.setDropAction(Qt.MoveAction)
        elif m.hasFormat(MIME_PAGES) and i >= 0:
            tab = self.win.tabs.widget(i)
            tab.insert_pdf_bytes(mime_pdf_bytes(m), tab.pdoc.page_count)
            e.setDropAction(Qt.CopyAction)
        elif m.hasUrls():
            self.win.open_files([u.toLocalFile() for u in m.urls() if u.isLocalFile()])
            e.setDropAction(Qt.CopyAction)
        e.accept()


class ExternalJob:
    """Run ocrmypdf on a document's current bytes and swap in the result."""

    def __init__(self, win, tab, args, label):
        self.win, self.tab, self.label = win, tab, label
        self.tmp = tempfile.TemporaryDirectory(prefix="kosmospdf-", ignore_cleanup_errors=True)
        self.src = os.path.join(self.tmp.name, "in.pdf")
        self.dst = os.path.join(self.tmp.name, "out.pdf")
        with open(self.src, "wb") as f:
            f.write(tab.pdoc.to_bytes())
        self.proc = QProcess(win)
        self.cancelled = self.over = False
        env = QProcessEnvironment()          # as the app sees it now, including the bundled tools' PATH
        for k, v in os.environ.items():
            env.insert(k, v)
        # Its working files (pictures of every page, the text it reads off them) go in the
        # job's own folder, which is removed at the end: stopped part-way, it has no chance
        # to clear them out of the shared temporary folder itself.
        work = os.path.join(self.tmp.name, "work")
        os.mkdir(work)
        for k in ("TMPDIR", "TEMP", "TMP"):
            env.insert(k, work)
        self.proc.setProcessEnvironment(env)
        self.proc.setProcessChannelMode(QProcess.MergedChannels)
        self.proc.readyReadStandardOutput.connect(self._output)
        self.proc.finished.connect(self._finished)
        self.proc.errorOccurred.connect(self._error)
        self.log = []
        self.dlg = QProgressDialog(f"{label}…", "Cancel", 0, 0, win)
        self.dlg.setWindowTitle(label)
        self.dlg.setMinimumWidth(460)
        self.dlg.setWindowModality(Qt.WindowModal)
        self.dlg.canceled.connect(self.cancel)
        self.dlg.show()
        if sys.platform == "win32":
            args = ["--use-threads"] + args   # worker threads, not processes: each process would open a console window
        self.proc.start("ocrmypdf", args + [self.src, self.dst])

    def _output(self):
        text = bytes(self.proc.readAllStandardOutput()).decode(errors="replace")
        for line in text.replace("\r", "\n").splitlines():
            line = line.strip()
            if line:
                self.log.append(line)
                self.dlg.setLabelText(f"{self.label}…\n{line[:90]}")

    def cancel(self):
        """Ask it to stop, so that it can end the programs it started, and make it if it hasn't shortly."""
        self.cancelled = True
        self.proc.terminate()
        QTimer.singleShot(3000, self.proc, self.proc.kill)

    def _error(self, error):
        if error == QProcess.FailedToStart:       # Qt reports this in place of finished()
            self._finished(-1, QProcess.CrashExit, "ocrmypdf could not be started.")

    def _finished(self, code, status, problem=None):
        if self.over:
            return
        self.over = True
        self.dlg.reset()
        self.win.jobs.discard(self)
        if self.cancelled:
            pass
        elif status == QProcess.NormalExit and code == 0 and os.path.exists(self.dst):
            try:
                with open(self.dst, "rb") as f:
                    self.tab.pdoc.replace(f.read())
                self.tab.status(f"{self.label} finished. Save to keep the result.")
            except Exception as exc:        # what it wrote can't be opened: the document stays as it was
                QMessageBox.warning(self.win, self.label, f"{self.label} did not give a usable file:\n{exc}")
        elif code == 6:   # ocrmypdf: page already has text
            QMessageBox.information(self.win, self.label, "Every page already has text, so there was nothing to OCR.\n"
                                    "Choose Redo or Force in the OCR options if the existing text is poor.")
        elif status == QProcess.NormalExit:
            QMessageBox.warning(self.win, self.label, f"{self.label} did not finish (exit code {code}).\n\n"
                                + "\n".join(self.log[-12:]))
        else:
            QMessageBox.warning(self.win, self.label, f"{self.label} did not finish: "
                                + (problem or "ocrmypdf stopped unexpectedly.") + "\n\n" + "\n".join(self.log[-12:]))
        if self.cancelled:
            # The programs it started may write for a moment yet; the folder goes once they are done.
            QTimer.singleShot(8000, self.win, self._clear)
        else:
            self._clear()

    def _clear(self):
        try:
            self.tmp.cleanup()
        except OSError:
            pass


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        WINDOWS.append(self)
        self.last_used = next(_uses)      # opening a window counts as using it
        self.setAttribute(Qt.WA_DeleteOnClose)
        # A window opens the size the last one closed was, and maximized if that one was.
        size = dialogs.settings().value("window/size")
        self.resize(size if isinstance(size, QSize) and size.width() >= 400 and size.height() >= 300 else QSize(1200, 860))
        if dialogs.settings().value("window/maximized", False, type=bool):
            self.setWindowState(Qt.WindowMaximized)       # show() then shows it maximized
        self.setAcceptDrops(True)
        self.jobs = set()
        self.mode = dialogs.opening_tool()    # Move, unless Preferences says otherwise: a file opens ready to be looked through
        self.tabs = QTabWidget()
        self.tabs.setTabBar(DetachableTabBar(self))
        self.tabs.setDocumentMode(True)
        self.tabs.tabBar().setDrawBase(False)   # Fusion's bevelled base line, which the tabs cut into (document mode turns it on)
        self.tabs.tabCloseRequested.connect(lambda i: self.close_tab(self.tabs.widget(i)))
        self.tabs.currentChanged.connect(self._tab_changed)
        self.tabs.tabBar().setContextMenuPolicy(Qt.CustomContextMenu)
        self.tabs.tabBar().customContextMenuRequested.connect(self._tab_menu)
        self.empty = QLabel(EMPTY_TEXT)
        self._pending_files = None
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setStyleSheet("font-size:16px;")
        self.empty.setForegroundRole(QPalette.PlaceholderText)
        holder = QWidget()
        hl = QVBoxLayout(holder)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.addWidget(self.tabs)
        hl.addWidget(self.empty)
        self.setCentralWidget(holder)
        self.page_box = QLineEdit()       # a plain page-number field, as in Xreader
        self.page_box.setAlignment(Qt.AlignCenter)
        self.page_box.setFixedWidth(52)
        self.page_box.setValidator(QIntValidator(1, 1, self.page_box))
        self.page_box.returnPressed.connect(lambda: self.tab and self.tab.view.go_to_page(int(self.page_box.text()) - 1))
        self.page_total = QLabel(" / 0 ")
        self.zoom_box = QComboBox(editable=True)
        self.zoom_box.addItems(dialogs.ZOOM_CHOICES)
        self.zoom_box.setMinimumContentsLength(8)
        self.zoom_box.textActivated.connect(self._zoom_chosen)
        # The typewriter's size and the highlighter's colour start as they were last used.
        self.font_size = QDoubleSpinBox(minimum=4, maximum=72, suffix=" pt", decimals=1)
        self.font_size.setValue(dialogs.settings().value("tools/typewriter_size", 12.0, type=float))
        self.font_size.setToolTip("Typewriter font size")
        self.font_size.setMaximumWidth(84)
        self.font_size.setKeyboardTracking(False)          # apply on Enter or arrow click, not every keystroke
        self.font_size.setProperty("keepsTypewriterOpen", True)
        self.font_size.valueChanged.connect(lambda v: self.tab and self.tab.view.set_font_size(v))
        self.font_size.valueChanged.connect(lambda v: dialogs.settings().setValue("tools/typewriter_size", v))
        self.hl_color = HIGHLIGHT_COLORS[setting("tools/highlight", "Yellow", HIGHLIGHT_COLORS)]
        self.label_params = None          # the exhibit label being placed, while in "label" mode
        self.colors = None
        self.ocr_needed = False
        self._badges = {}                 # action name -> whether its icon has the red dot
        self._ocr_check = QTimer(self, singleShot=True, interval=10)
        self._ocr_check.timeout.connect(self._check_ocr)
        self.build_actions()
        self.build_menus()
        self.build_toolbar()
        self.apply_theme()
        self.update_state()

    # --- helpers -------------------------------------------------------------
    @property
    def tab(self):
        return self.tabs.currentWidget()

    def doc_tabs(self):
        return [self.tabs.widget(i) for i in range(self.tabs.count())]

    def act(self, name, text, slot, shortcut=None, tip=None, checkable=False):
        a = QAction(text, self)
        if shortcut:
            a.setShortcuts(shortcut if isinstance(shortcut, list) else [QKeySequence(shortcut)])
        a.setToolTip(tip or text.replace("&", "").replace("…", ""))
        a.setCheckable(checkable)
        a.triggered.connect(slot)
        self.actions_by_name[name] = a
        return a

    def on_tab(self, method, *args):
        """Slot that calls a DocTab method on the current tab, if any."""
        return lambda: self.tab and getattr(self.tab, method)(*args)

    def build_actions(self):
        self.actions_by_name = {}
        A = self.act
        A("open", "&Open…", self.open_dialog, QKeySequence.Open)
        A("save", "&Save", self.save, QKeySequence.Save)
        A("save_as", "Save &As…", self.save_as, QKeySequence.SaveAs)
        A("print", "&Print…", self.print_doc, QKeySequence.Print)
        A("close_tab", "&Close Tab", lambda: self.tab and self.close_tab(self.tab), QKeySequence.Close)
        A("new_window", "New &Window", lambda: MainWindow().show(), QKeySequence.New)
        A("combine", "Co&mbine Files into PDF…", self.combine)
        A("images", "&Images to PDF…", lambda: self.combine(images_only=True))
        A("quit", "&Quit", QApplication.closeAllWindows, QKeySequence.Quit)
        A("undo", "&Undo", lambda: self.tab and self.tab.pdoc.undo(), QKeySequence.Undo)
        A("redo", "&Redo", lambda: self.tab and self.tab.pdoc.redo(), QKeySequence.Redo)
        A("copy", "&Copy", self.copy, QKeySequence.Copy)
        A("cut", "Cu&t", self.cut, QKeySequence.Cut)
        A("paste", "&Paste Pages", self.on_tab("paste_pages"), QKeySequence.Paste)
        A("select_all", "Select &All", self.select_all, QKeySequence.SelectAll)
        A("find", "&Find…", lambda: self.findbar.open_bar(), QKeySequence.Find, tip="Find in document (Ctrl+F)")
        # The toolbar's Find button: pressed while the find bar is open, and a second click closes it.
        A("find_bar", "Find", lambda on: self.findbar.open_bar() if on else self.findbar.close_bar(),
          tip="Find in document (Ctrl+F)", checkable=True)
        A("find_next", "Find &Next", lambda: self.find_step(1), [QKeySequence(QKeySequence.FindNext), QKeySequence("Ctrl+G")])
        A("find_prev", "Find Pre&vious", lambda: self.find_step(-1),
          [QKeySequence(QKeySequence.FindPrevious), QKeySequence("Ctrl+Shift+G")])
        A("cut_pages", "Cut Pages", self.on_tab("cut_pages"))
        A("copy_pages", "Copy Pages", self.on_tab("copy_pages"))
        A("paste_pages", "Paste Pages", self.on_tab("paste_pages"))
        A("delete_pages", "Delete Pages", self.on_tab("delete_pages"))
        A("rotate_left", "Rotate Left", self.on_tab("rotate", -90), "Ctrl+Shift+L",
          tip="Rotate selected pages left")
        A("rotate_right", "Rotate Right", self.on_tab("rotate", 90), "Ctrl+Shift+R",
          tip="Rotate selected pages right")
        A("rotate_180", "Rotate 180°", self.on_tab("rotate", 180))
        A("extract", "Copy Pages to New PDF", self.on_tab("extract_to_new"), "Ctrl+Shift+E")
        A("insert_blank", "Insert Blank Page", lambda: self.tab and self.tab.pdoc.insert_blank(self.tab.insert_point()))
        A("insert_file", "Insert Pages from File…", self.on_tab("insert_from_file"))
        A("select_all_pages", "Select All Pages", lambda: self.tab and self.tab.thumbs.selectAll())
        A("zoom_in", "Zoom &In", lambda: self.tab and self.tab.view.step_zoom(1), QKeySequence.ZoomIn)
        A("zoom_out", "Zoom &Out", lambda: self.tab and self.tab.view.step_zoom(-1), QKeySequence.ZoomOut)
        A("fit_width", "Fit &Width", lambda: self.tab and self.tab.view.set_zoom(fit="width"), "Ctrl+2")
        A("fit_page", "Fit &Page", lambda: self.tab and self.tab.view.set_zoom(fit="page"), "Ctrl+1")
        A("actual", "&Actual Size", lambda: self.tab and self.tab.view.set_zoom(1.0), "Ctrl+0")
        A("go_top", "&Top of Document", lambda: self.tab and self.tab.view.go_to_end(bottom=False), "Ctrl+Home")
        A("go_bottom", "&Bottom of Document", lambda: self.tab and self.tab.view.go_to_end(), "Ctrl+End")
        A("thumbs", "&Page Panel", lambda on: self.set_thumbs(on), "F4", tip="Show or hide the page panel (F4)",
          checkable=True).setChecked(dialogs.settings().value("view/thumbs", True, type=bool))
        A("clean", "P&resentation View", lambda on: self.set_clean_view(on), "F8", checkable=True,
          tip="Hide the toolbar, page panel and status bar, leaving the document: for sharing your screen (F8)")
        A("bates", "&Bates Numbering…", self.bates)
        A("bates_files", "Bates Number &Files…", self.bates_files,
          tip="Bates number several files in an order you set, into numbered copies")
        A("label_files", "Label E&xhibit Files…", self.label_files,
          tip="Put an exhibit label on each of several files, numbered in an order you set, and name them to match")
        A("ocr", "&OCR (Make Searchable)…", self.ocr).setIconText("OCR")
        A("pdfa", "Convert to &PDF/A…", self.pdfa)
        A("flatten", "&Flatten Annotations and Forms", self.flatten)
        A("redact_search", "Search…", self.redact_search, tip="Mark every place a word or phrase appears for redaction")
        A("apply_redactions", "Save Redacted Copy…", self.apply_redactions,
          tip="Save a copy with everything marked removed for good; the original stays as it is")
        A("redact_done", "Done", lambda: self.set_mode("select"), tip="Finish redacting and go back to selecting text")
        self.redact_by_group = QActionGroup(self)
        for name, text, tip in (("text", "Text", "Select the text to redact, across lines if need be"),
                                ("area", "Area", "Draw a box around anything to redact, such as a picture or signature")):
            a = A(f"redact_{name}", text, lambda checked=False, n=name: self.set_redact_by(n), tip=tip, checkable=True)
            self.redact_by_group.addAction(a)
        self.redact_by = "text"
        self.actions_by_name["redact_text"].setChecked(True)
        A("preferences", "Pre&ferences…", self.preferences, QKeySequence.Preferences)
        A("updates", "Check for &Updates…", self.check_for_updates)
        A("about", "&About Kosmos PDF", self.about)
        A("menu", "Menu", lambda: self.toggle_menu(not self.menu_panel.isVisible()), "F10")

        self.mode_group = QActionGroup(self)
        for name, text, key, tip in (
                ("hand", "Move", None, "Drag the page to move it around in the window. With any tool, hold Space "
                                       "and drag to do the same"),
                ("select", "Select", "V", "Select and copy text; click an annotation to move or delete it"),
                ("highlight", "Highlight", "H", "Drag across text to highlight it, or highlight the selected text"),
                ("typewriter", "Typewriter", "T", "Click to type text onto the page"),
                ("redact", "Redact", "R", "Drag a box around content to mark it for redaction"),
                ("label", "Exhibit Label…", "L", "Put an exhibit label on the page: choose its caption, number "
                                                "and colour, then click where it goes")):
            slot = {"highlight": self.highlight_clicked, "label": self.label_clicked}.get(
                name, lambda checked=False, n=name: self.set_mode(n))
            a = A(f"mode_{name}", text, slot, key, tip=f"{tip} ({key})" if key else tip, checkable=True)
            self.mode_group.addAction(a)
        self.actions_by_name["mode_label"].setIconText("Label")
        for name, text in (("bates", "Bates"), ("bates_files", "Bates Files"), ("label_files", "Label Files")):
            self.actions_by_name[name].setIconText(text)      # on the toolbar, if put there in Preferences
        self.actions_by_name[f"mode_{self.mode}"].setChecked(True)

    def build_menus(self):
        """The menu: a panel laid over the window under the menu button at the left of the
        toolbar (or F10), with a subpanel beside it for each section (menupanel.py), rather
        than a menu bar. What it holds is read each time it is laid out (menu_contents)."""
        a = self.actions_by_name
        self.menu_panel = MenuPanel(self.menu_contents, self)
        self.menu_panel.closed.connect(self._menu_closed)
        self._recent_shown, self._recent_rows = None, []
        self.clear_recent_action = QAction("Clear Recent Documents", self)
        self.clear_recent_action.triggered.connect(self.clear_recent)
        self.no_recent_action = QAction("No recent documents", self)
        self.no_recent_action.setEnabled(False)
        # Qt hears an action's shortcut only while something showing holds it; with no menu
        # bar, the window has to hold every action itself for Ctrl+S, F3 and the rest to work.
        self.addActions(list(a.values()))

    MENU = (("File", ("open", None, "save", "save_as", None, "print", None, "combine", "images", None,
                      "new_window", "close_tab", "quit")),
            ("Open Recent", ()),
            ("Edit", ("undo", "redo", None, "cut", "copy", "paste", "select_all", None, "find", "find_next", "find_prev")),
            ("View", ("zoom_in", "zoom_out", "fit_width", "fit_page", "actual", None, "go_top", "go_bottom", None, "thumbs", "clean")),
            ("Pages", ("rotate_left", "rotate_right", "rotate_180", None, "cut_pages", "copy_pages", "paste_pages",
                       "delete_pages", None, "extract", "insert_blank", "insert_file", "select_all_pages")),
            ("Tools", ("mode_hand", "mode_select", "mode_highlight", "mode_typewriter", "mode_label", "mode_redact", None,
                       "bates", "bates_files", "label_files", "ocr", "pdfa", "flatten")))
    MENU_FOOT = ("preferences", "updates", "about")

    def menu_contents(self):
        """(top, sections, bottom) for the menu panel: nothing loose at the top, the sections
        that open beside it, and Preferences, Check for Updates and About at the foot."""
        a = self.actions_by_name
        acts = lambda names: [None if n is None else a[n] for n in names]
        sections = [(title, self.recent_rows() if title == "Open Recent" else acts(names)) for title, names in self.MENU]
        return [], sections, acts(self.MENU_FOOT)

    def menu_actions(self, title):
        """The commands of one section of the menu, in order (no dividers)."""
        return [item[0] if isinstance(item, tuple) else item for item in dict(self.menu_contents()[1])[title] if item is not None]

    def recent_rows(self):
        """The recent documents as the menu's rows: (command, its folder), then Clear. Made
        again only when the list changes, since the panel's rows hold them."""
        files = recent_files()
        state = [(path, os.path.exists(path)) for path in files]
        if state != self._recent_shown:
            for act, _ in self._recent_rows:
                act.setParent(None)         # (not deleted: a menu that is showing still has its rows on them)
            self._recent_shown, self._recent_rows = state, []
            for path, there in state:
                act = QAction(os.path.basename(path).replace("&", "&&"), self)
                act.setToolTip(path)
                act.setEnabled(there)
                act.triggered.connect(lambda _=False, path=path: self.open_files([path]))
                self._recent_rows.append((act, short_folder(path) if there else "not found"))
        if not self._recent_rows:
            return [self.no_recent_action]
        return list(self._recent_rows) + [None, self.clear_recent_action]

    def show_menu(self):
        """F10 or the button: the menu under its button, with the caret in its search box."""
        button = self.clean_menu_button if self.clean_view else self.menu_button
        self.menu_panel.popup(button.mapTo(self, QPoint(0, button.height() + 2)))
        button.setChecked(True)

    def toggle_menu(self, on):
        self.show_menu() if on else self.menu_panel.close_menu()

    def _menu_closed(self):
        for button in (self.menu_button, self.clean_menu_button):
            button.setChecked(False)
        # Back to the thumbnails if they had the keyboard, so that Copy or Select All from the menu
        # acts on them, else to the pages (not to a toolbar box, which has it when a window opens);
        # and left alone if a click has already put it somewhere else.
        if self.tab and QApplication.activeWindow() is self and not self.menu_panel.left_for_another:
            t = self.tab
            (t.thumbs if self.menu_panel.came_from() is t.thumbs else t.view).setFocus()

    def build_toolbar(self):
        a = self.actions_by_name
        button = self.menu_button = QToolButton()
        button.setObjectName("menuButton")
        button.setToolTip("Menu (F10)")
        button.setCheckable(True)
        button.setFocusPolicy(Qt.NoFocus)
        button.clicked.connect(self.toggle_menu)
        # Presentation View's button for the right end, where the way back from Presentation
        # View is too (on the tab bar): the two are the one button, on and off.
        clean = self.clean_pinned = QToolButton()
        clean.setDefaultAction(a["clean"])
        clean.setAutoRaise(True)
        clean.setFocusPolicy(Qt.NoFocus)
        tb = self.toolbar = MainToolBar("Main", clean)
        clean.setIconSize(QSize(theme.TOOLBAR_ICON, theme.TOOLBAR_ICON))
        tb.setMovable(False)
        tb.setIconSize(QSize(theme.TOOLBAR_ICON, theme.TOOLBAR_ICON))
        self.addToolBar(tb)
        tb.setToolButtonStyle(Qt.ToolButtonIconOnly)
        # Open is a split button: the button opens a file, and its arrow lists the recent ones.
        self.open_recent_menu = QMenu(self)
        self.open_recent_menu.aboutToShow.connect(lambda: self.fill_recent_menu(self.open_recent_menu))
        # Highlight is a split button, as in a word processor: the button highlights, and
        # its arrow chooses the colour, which shows as a stripe under the highlighter.
        colors = QToolButton()
        colors.setDefaultAction(a["mode_highlight"])
        colors.setPopupMode(QToolButton.MenuButtonPopup)
        colors.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        cm = QMenu(colors)
        for name, rgb in HIGHLIGHT_COLORS.items():
            cm.addAction(swatch(rgb), name, lambda rgb=rgb: self.set_hl_color(rgb))
        cm.addSeparator()
        self.clear_action = cm.addAction("Clear (remove highlights)", lambda: self.set_hl_color(None))
        colors.setMenu(cm)
        self.color_button = colors
        # The widgets that go on the toolbar, each in an action of the window's own. (Those
        # the toolbar makes itself, with addWidget, it deletes, widget and all, when they are
        # taken off; these can come off and go back on as the toolbar is rearranged.)
        self._toolbar_widgets = {}
        for name, widget in (("menu", button), ("page_box", self.page_box), ("page_total", self.page_total), ("zoom_box", self.zoom_box),
                             ("highlight_button", colors), ("font_size", self.font_size)):
            wa = self._toolbar_widgets[name] = QWidgetAction(self)
            wa.setDefaultWidget(widget)
        self.apply_toolbar()
        self.build_redact_bar()
        self.set_redact_by("text")
        style = setting("redact/style", "black", REDACT_STYLES)
        self.set_redact_style(style if style in REDACT_STYLES else "black")
        self.findbar = FindBar(self)
        self.findbar.visibilityChanged.connect(a["find_bar"].setChecked)
        # In Presentation View the toolbar is gone, and the tab bar stands in for its two ends. At
        # the right, as on the toolbar: Presentation View's button (the same icon, shown pressed,
        # since it is on), which is the way back that can be seen (F8 is the other). At the
        # left, where the toolbar has them, the menu button and the two things wanted while
        # showing documents: the page panel, to move about in one, and Open, for the next.
        # Their buttons are smaller than the toolbar's, to sit easily in the tab bar's height.
        self.clean_view = False

        def corner(button, action=None):
            if action:
                button.setDefaultAction(action)
            button.setAutoRaise(True)
            button.setFocusPolicy(Qt.NoFocus)
            button.setIconSize(QSize(theme.TOOLBAR_ICON, theme.TOOLBAR_ICON))
            button.setProperty("tabCorner", True)
            return button

        back = self.clean_button = corner(QToolButton())
        back.setObjectName("cleanViewButton")
        back.setCheckable(True)
        back.setToolTip("Leave Presentation View: show the toolbar again (F8)")
        back.clicked.connect(lambda: self.set_clean_view(False))
        menu = self.clean_menu_button = corner(QToolButton())
        menu.setObjectName("menuButton")
        menu.setToolTip("Menu (F10)")
        menu.setCheckable(True)
        menu.clicked.connect(self.toggle_menu)
        self.menu_panel.keep = {self.menu_button, menu}
        panel, opener = corner(QToolButton(), a["thumbs"]), corner(QToolButton(), a["open"])
        opener.setMenu(self.open_recent_menu)                 # Open, with its arrow for the recent files
        opener.setPopupMode(QToolButton.MenuButtonPopup)
        for name, buttons, where in (("clean_right", (back,), Qt.TopRightCorner),
                                     ("clean_left", (menu, panel, opener), Qt.TopLeftCorner)):
            holder = QWidget()
            row = QHBoxLayout(holder)
            row.setContentsMargins(6, 0, 6, 0)        # (and room below: see set_clean_view)
            row.setSpacing(4)
            for b in buttons:
                row.addWidget(b)
            setattr(self, name, holder)
            self.tabs.setCornerWidget(holder, where)
            holder.hide()
        self.addToolBarBreak()
        self.addToolBar(self.findbar)

    def apply_toolbar(self):
        """Lay the toolbar out as arranged in Preferences (dialogs.toolbar_layout): which
        items, in what order, with dividers. What is not on it is still in the menus, with
        its shortcut: an action is left off the toolbar, never hidden."""
        a, tb = self.actions_by_name, self.toolbar
        tb.setUpdatesEnabled(False)
        for act in tb.actions():
            tb.removeAction(act)
            if act.isSeparator():
                act.deleteLater()
        layout = dialogs.tidy_dividers(dialogs.toolbar_layout())
        # The menu button is always first, at the left end, where a narrow window never
        # pushes it out. Presentation View as the last item (as it is to begin with) stands
        # at the right end, where a narrow window can't push it out either; anywhere else,
        # it is a button like the rest.
        at_end = layout[-1:] == ["clean"]
        self.clean_pinned.setVisible(at_end)
        tb.addAction(self._toolbar_widgets["menu"])
        for key in dialogs.tidy_dividers(layout[:-1]) if at_end else layout:
            if key == dialogs.DIVIDER:
                tb.addSeparator()
                continue
            for n in TOOLBAR_MEMBERS[key]:
                tb.addAction(self._toolbar_widgets.get(n) or a[n])
        # Common commands are icons with tooltips; most tools keep a label so they are easy to find (Move, a hand, needs none).
        labelled = {a[n] for n in ("mode_select", "mode_typewriter", "mode_label", "ocr",
                                   "mode_redact", "bates", "bates_files", "label_files")}
        for act in tb.actions():
            if act in labelled:
                tb.widgetForAction(act).setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.open_button = tb.widgetForAction(a["open"])
        self.open_button.setMenu(self.open_recent_menu)
        self.open_button.setPopupMode(QToolButton.MenuButtonPopup)
        self.ocr_button = tb.widgetForAction(a["ocr"])       # None while OCR is left off
        tb.place_pinned()
        tb.setUpdatesEnabled(True)

    def toolbar_icons(self):
        """An icon for each toolbar item, for the lists in Preferences."""
        a = self.actions_by_name
        first = {"page": None, "zoom": "zoom_in", "highlight": "mode_highlight"}
        return {key: a[first.get(key, names[0])].icon() if first.get(key, names[0]) else QIcon()
                for key, names in TOOLBAR_MEMBERS.items()}

    def set_clean_view(self, on):
        """Presentation View: nothing but the tabs and the document, for showing an exhibit on a
        shared screen. The toolbar, page panel and status bar go, and come back as they
        were. Shortcuts go on working, and Ctrl+F still opens the find bar. The tab bar
        gains the page panel's button and Open at its left end, and the way back at its right."""
        if on == self.clean_view:
            return
        if on:
            self._thumbs_before = self.actions_by_name["thumbs"].isChecked()
            self.findbar.close_bar()
        self.clean_view = on
        self.actions_by_name["clean"].setChecked(on)
        self.toolbar.setVisible(not on)
        self.statusBar().setVisible(not on)
        self.clean_button.setChecked(True)        # (a click unchecks it on the way out)
        for holder in (self.clean_right, self.clean_left):
            # Qt sets a corner widget against the tab bar's bottom edge, so the buttons sat
            # too low. Room beneath them lifts them to the middle of the bar.
            spare = self.tabs.tabBar().sizeHint().height() - self.clean_button.sizeHint().height()
            holder.layout().setContentsMargins(6, 0, 6, max(0, spare // 2))
            holder.setVisible(on)
        # The panel starts hidden in Presentation View, and can be shown there for the moment (see
        # set_thumbs); leaving puts it back as it was before.
        self.set_thumbs(self._thumbs_before and not on)

    def build_redact_bar(self):
        """A second row that appears only while redacting (Tools › Redact, or R), with the
        commands that go with it. Redaction is occasional work, so its tools stay off the
        main toolbar the rest of the time."""
        a = self.actions_by_name
        bar = self.redact_bar = QToolBar("Redaction")
        bar.setObjectName("redactBar")
        bar.setMovable(False)
        bar.setIconSize(QSize(theme.TOOLBAR_ICON, theme.TOOLBAR_ICON))
        bar.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        bar.toggleViewAction().setVisible(False)       # not offered in the toolbar menu
        self.addToolBarBreak()
        self.addToolBar(bar)
        self.redact_icon = QLabel()
        bar.addWidget(self.redact_icon)
        bar.addWidget(QLabel("<b>Redacting</b>"))
        bar.addSeparator()
        bar.addAction(a["redact_text"])
        bar.addAction(a["redact_area"])
        bar.addSeparator()
        bar.addAction(a["redact_search"])
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        bar.addWidget(spacer)
        self.redact_count = QLabel()
        bar.addWidget(self.redact_count)
        bar.addAction(a["apply_redactions"])
        # How redacted areas look in the copy: black boxes, or white boxes with a black border.
        style = self.redact_style_button = QToolButton()
        style.setPopupMode(QToolButton.InstantPopup)
        style.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        style.setToolTip("How redacted areas look in the redacted copy")
        sm = QMenu(style)
        for key, text in (("black", "Black Boxes"), ("white", "White Boxes with a Black Border"),
                          ("grey", "Light Grey Boxes")):
            act = sm.addAction(swatch(REDACT_STYLES[key][0]), text, lambda k=key: self.set_redact_style(k))
            act.setData(key)
            act.setCheckable(True)
        style.setMenu(sm)
        bar.addWidget(style)
        bar.addSeparator()
        bar.addAction(a["redact_done"])
        bar.hide()

    def set_redact_by(self, how):
        """Redact by selecting text, or by drawing a box around an area."""
        self.redact_by = how
        self.actions_by_name[f"redact_{how}"].setChecked(True)
        for t in self.doc_tabs():
            t.view.redact_by = how
            t.view.clear_selection()

    def set_redact_style(self, style):
        """How redacted areas look in the redacted copy (see core.REDACT_STYLES); remembered."""
        self.redact_style = style
        dialogs.settings().setValue("redact/style", style)
        b = self.redact_style_button
        b.setText({"black": "Black Boxes", "white": "White Boxes", "grey": "Grey Boxes"}[style])
        b.setIcon(swatch(REDACT_STYLES[style][0]))
        for act in b.menu().actions():
            act.setChecked(act.data() == style)

    def update_redact_bar(self):
        if not self.redact_bar.isVisible():
            return
        n = self.tab.pdoc.redaction_count() if self.tab else 0
        self.redact_count.setText(f"{n} area{'' if n == 1 else 's'} marked  " if n else "Nothing marked yet  ")

    def find_step(self, d):
        """Find Next / Previous: step through the matches, or open the find bar if it's closed."""
        if self.findbar.isVisible() and self.findbar.edit.text().strip():
            self.findbar.step(d)
        else:
            self.findbar.open_bar()

    # --- badges: a red dot on Save and OCR when they have something waiting ------------
    def update_badges(self):
        t = self.tab
        wanted = {"save": bool(t and t.pdoc.modified), "ocr": bool(t and self.ocr_needed)}
        for name, on in wanted.items():
            if self._badges.get(name) != on:
                self._badges[name] = on
                self.actions_by_name[name].setIcon(lucide(LUCIDE[name], self.colors.text, dot=on))
        self.actions_by_name["save"].setToolTip("Save (there are unsaved changes)" if wanted["save"] else "Save")
        self.actions_by_name["ocr"].setToolTip(
            "Some pages are scans without text. OCR them to make the document searchable" if wanted["ocr"]
            else "OCR (Make Searchable)")

    def check_ocr_soon(self):
        """Look, a little at a time, for pages that are scans without text, and put a dot
        on the OCR button if there are any."""
        self._ocr_check.start()

    def _check_ocr(self):
        t = self.tab
        found = t.pdoc.needs_ocr(budget=0.03) if t else False
        if found is None:                  # a long document: carry on after the window has had a turn
            self._ocr_check.start()
            return
        self.ocr_needed = found
        self.update_badges()
        if found and not getattr(t.pdoc, "ocr_hint_shown", False):
            t.pdoc.ocr_hint_shown = True
            self.statusBar().showMessage("This document has scanned pages without text. "
                                         "OCR will make them searchable.", 10000)

    # --- state --------------------------------------------------------------
    def update_window_title(self):
        t = self.tab
        name = QApplication.applicationName()
        self.setWindowTitle(f"{t.pdoc.display_name()} — {name}" if t else name)

    def update_state(self):
        has = self.tab is not None
        if not has and getattr(self, "clean_view", False):
            self.set_clean_view(False)        # the way back is on the tab bar, which goes with the last tab
        self.tabs.setVisible(has)
        self.empty.setVisible(not has)
        for n, a in self.actions_by_name.items():
            if n not in ("open", "new_window", "combine", "images", "bates_files", "label_files", "quit", "about", "updates", "preferences",
                         "thumbs", "redact_done", "menu"):
                a.setEnabled(has)
        if has:
            pdoc = self.tab.pdoc
            self.actions_by_name["undo"].setEnabled(pdoc.can_undo())
            self.actions_by_name["redo"].setEnabled(pdoc.can_redo())
            self.page_box.validator().setTop(max(1, pdoc.page_count))
            if not (self.page_box.hasFocus() and self.page_box.isModified()):     # not while a number is being typed
                self.page_box.setText(str(self.tab.view.current_page + 1))
            self.page_total.setText(f" / {pdoc.page_count} ")
            z = self.tab.view
            self.zoom_box.setEditText(dialogs.zoom_text(z.zoom, z.fit))
        self.update_window_title()
        self.update_badges()

    def update_document_state(self):
        """After the document in view changes, or a different one comes into view."""
        self.update_state()
        self.update_redact_bar()
        self.check_ocr_soon()

    def _tab_changed(self, _):
        t = self.tab
        if t:
            self.apply_settings(t)
        self.findbar.set_tab(t)
        self.update_document_state()

    def apply_theme(self):
        """Recolour icons, pages and panels from the current palette (light or dark)."""
        colors = Colors(self.palette())
        if self.colors and colors.key() == self.colors.key():
            return
        self.colors = colors
        for name, a in self.actions_by_name.items():
            if name in LUCIDE:
                a.setIcon(lucide(LUCIDE[name], colors.text))
        self._badges.clear()
        self.update_badges()
        for t in self.doc_tabs():
            t.view.apply_colors(colors)
            t.thumbs.apply_colors(colors)
        if hasattr(self, "color_button"):
            self.menu_button.setIcon(lucide("menu", colors.text))
            self.clean_menu_button.setIcon(lucide("menu", colors.text))
            self.clean_button.setIcon(lucide(LUCIDE["clean"], colors.text))
            self.actions_by_name["mode_highlight"].setIcon(self.hl_icon())
            self.redact_icon.setPixmap(lucide(LUCIDE["mode_redact"], colors.text).pixmap(theme.TOOLBAR_ICON))
            self.findbar.apply_colors(colors)
            self.clear_action.setIcon(lucide("eraser", colors.text))
        app = QApplication.instance()
        sheet = stylesheet(colors)
        if app.styleSheet() != sheet:      # shared by all windows; only set when the theme changes
            app.setStyleSheet(sheet)

    def changeEvent(self, e):
        if e.type() in (QEvent.PaletteChange, QEvent.ThemeChange):
            self.apply_theme()
        elif e.type() == QEvent.ActivationChange and self.isActiveWindow():
            self.last_used = next(_uses)   # so a file from another launch comes here (see app.window_for_files)
        super().changeEvent(e)

    def apply_settings(self, t):
        t.view.mode = self.mode
        t.view.font_size = self.font_size.value()
        t.view.hl_color = self.hl_color
        t.view.redact_by = self.redact_by
        t.view.set_label_params(self.label_params if self.mode == "label" else None)
        self.show_thumbs(t, self.actions_by_name["thumbs"].isChecked())
        t.view.apply_colors(self.colors)
        t.thumbs.apply_colors(self.colors)

    def set_mode(self, mode):
        if self.mode == "label" and mode != "label":
            self.statusBar().clearMessage()       # "Click where the label should go" no longer applies
        self.mode = mode
        self.actions_by_name[f"mode_{mode}"].setChecked(True)
        for t in self.doc_tabs():
            t.view.mode = mode
            t.view.clear_selection()
            t.view.hover_marks(None)              # a mark's shoulder button shows only while redacting
            t.view.set_label_params(self.label_params if mode == "label" else None)
        self.redact_bar.setVisible(mode == "redact")
        self.update_redact_bar()

    # --- exhibit labels -----------------------------------------------------------------
    def label_clicked(self):
        """The Exhibit Label button (or L): choose the label's caption, number, colour and
        size, then place it with a click. Cancelling leaves the current tool as it was."""
        dlg = labels.LabelDialog(self, labels.remembered(dialogs.settings()))
        if dlg.exec():
            self.start_labelling(dlg.params())
        else:
            self.actions_by_name[f"mode_{self.mode}"].setChecked(True)   # the click checked Label

    def start_labelling(self, params):
        """Switch to placing an exhibit label with these settings: it follows the mouse until clicked down."""
        self.label_params = params
        labels.remember(dialogs.settings(), params, placed=False)
        self.set_mode("label")
        self.statusBar().showMessage("Click where the exhibit label should go. Esc cancels.", 10000)

    def _label_placed(self, params):
        """A label went onto the page: move on to the next number or letter, and back to selecting,
        with the label selected so it can be dragged into place."""
        view = self.sender()
        selected = view.sel_annot if isinstance(view, PageView) else None
        labels.remember(dialogs.settings(), params, placed=True)
        self.label_params = None
        self.set_mode("select")                   # which clears selections: the new label is reselected below
        if selected:
            view.sel_annot = selected
            view.canvas.update()
        self.statusBar().showMessage("Label placed. Drag it to move it; the button on its corner edits or "
                                     "deletes it. Press L for the next label.", 10000)

    def hl_icon(self):
        if self.hl_color is None:
            return lucide("eraser", self.colors.text)
        return lucide(LUCIDE["mode_highlight"], self.colors.text, stripe=self.hl_color)

    def highlight_clicked(self):
        """The Highlight button (or H): highlight the selected text if there is some, and
        stay in the current tool; otherwise switch to the highlighter."""
        if self.tab and self.tab.view.highlighter_on_selection():
            self.actions_by_name[f"mode_{self.mode}"].setChecked(True)   # the click checked Highlight
        else:
            self.set_mode("highlight")

    def set_hl_color(self, rgb):
        """Pick the highlighter colour; None turns the highlighter into an eraser. Text
        already selected gets the new colour (or, for None, loses its highlights)."""
        self.hl_color = rgb
        name = next((n for n, c in HIGHLIGHT_COLORS.items() if c == rgb), None)
        if name:                          # not the eraser: the next window starts with a colour
            dialogs.settings().setValue("tools/highlight", name)
        a = self.actions_by_name["mode_highlight"]
        a.setIcon(self.hl_icon())
        a.setToolTip("Remove highlights: drag across highlighted text, or click a highlight (H)" if rgb is None
                     else "Drag across text to highlight it, or highlight the selected text (H)")
        for t in self.doc_tabs():
            t.view.hl_color = rgb
        if self.tab and self.tab.view.highlighter_on_selection():
            return
        if rgb is None:
            self.statusBar().showMessage("Drag across highlighted text, or click a highlight, to remove it.", 8000)
        self.set_mode("highlight")

    # --- the page panel (thumbnails), shown or hidden for the whole window ----------------
    def set_thumbs(self, on):
        self.actions_by_name["thumbs"].setChecked(on)
        for t in self.doc_tabs():
            self.show_thumbs(t, on)
        if not self.clean_view:           # in Presentation View it is shown or hidden for now, not for good
            dialogs.settings().setValue("view/thumbs", on)

    def show_thumbs(self, t, on):
        t.thumbs.setVisible(on)
        sizes = t.splitter.sizes()
        if on and sizes[0] == 0:          # folded away by dragging: open it at its last width
            width = dialogs.settings().value("view/thumbs_width", THUMBS_WIDTH, type=int)
            t.splitter.setSizes([width, max(1, sum(sizes) - width)])

    def thumbs_dragged(self, width):
        """The divider beside the panel was dragged: to the edge folds the panel away."""
        if width == 0:
            self.set_thumbs(False)
        else:
            dialogs.settings().setValue("view/thumbs_width", width)

    def _zoom_chosen(self, text):
        if not self.tab:
            return
        choice = dialogs.parse_zoom(text)
        if choice:
            self.tab.view.set_zoom(*choice)
        self.tab.view.canvas.setFocus()

    # --- tabs ---------------------------------------------------------------
    def add_doc(self, pdoc, index=-1):
        tab = DocTab(pdoc)
        tab.view.set_zoom(*dialogs.default_zoom())    # as chosen in Preferences; Fit width otherwise
        width = dialogs.settings().value("view/thumbs_width", THUMBS_WIDTH, type=int)
        tab.splitter.setSizes([width, 900])
        return self.add_tab(tab, index)

    def add_tab(self, tab, index=-1):
        i = self.tabs.insertTab(index if index >= 0 else self.tabs.count(), tab, tab_text(tab.pdoc))
        tab.view.current_page_changed.connect(self._page_changed)
        tab.view.zoom_changed.connect(self._view_changed)
        tab.view.status.connect(self._view_status)
        tab.view.label_placed.connect(self._label_placed)
        tab.view.mode_requested.connect(self.set_mode)
        tab.pdoc.structure_changed.connect(self._doc_changed)
        tab.pdoc.pages_changed.connect(self._doc_changed)
        self.tabs.setCurrentIndex(i)
        self.apply_settings(tab)
        tab.update_title()
        self.update_state()
        return tab

    def detach_tab(self, tab):
        """Remove a tab from this window without closing its document."""
        for sig, slot in ((tab.view.current_page_changed, self._page_changed), (tab.view.zoom_changed, self._view_changed),
                          (tab.view.status, self._view_status), (tab.view.label_placed, self._label_placed),
                          (tab.view.mode_requested, self.set_mode), (tab.pdoc.structure_changed, self._doc_changed),
                          (tab.pdoc.pages_changed, self._doc_changed)):
            sig.disconnect(slot)
        self.tabs.removeTab(self.tabs.indexOf(tab))
        self.update_state()
        if not self.tabs.count() and len(WINDOWS) > 1:
            QTimer.singleShot(0, self._close_if_empty)

    def _close_if_empty(self):
        """A window whose last tab has gone closes, unless a tab has come back by now or it
        is in the middle of something that closed the tab itself (see label_files)."""
        if not self.tabs.count() and len(WINDOWS) > 1 and not getattr(self, "_staying", False):
            self.close()

    def _page_changed(self, i):
        if self.sender() is (self.tab.view if self.tab else None):
            self.update_state()

    def _view_changed(self, _):
        if self.tab and self.sender() is self.tab.view:
            self.update_state()

    def _view_status(self, msg):
        self.statusBar().showMessage(msg, 6000)

    def _doc_changed(self, *_):
        self.update_document_state()

    def _tab_menu(self, pos):
        i = self.tabs.tabBar().tabAt(pos)
        if i < 0:
            return
        tab = self.tabs.widget(i)
        m = QMenu(self)
        m.addAction("Move to New Window", lambda: self.move_tab_to_new_window(tab))
        others = [w for w in WINDOWS if w is not self]
        if others:
            sub = m.addMenu("Move to Window")
            for n, w in enumerate(others, 1):
                sub.addAction(f"{n}: {w.windowTitle()}", lambda w=w: self.move_tab_to(tab, w))
        m.addSeparator()
        m.addAction("Close", lambda: self.close_tab(tab))
        m.exec(self.tabs.tabBar().mapToGlobal(pos))

    def move_tab_to(self, tab, win, index=-1):
        if tab.main_window() is win:
            return
        self.detach_tab(tab)
        win.add_tab(tab, index)
        win.raise_()
        win.activateWindow()

    def move_tab_to_new_window(self, tab, pos=None):
        if self.tabs.count() == 1:
            if pos is not None:
                self.move(pos)
            return
        win = MainWindow()
        win.setWindowState(Qt.WindowNoState)      # a tab pulled out makes a window where it is dropped, not a maximized one
        win.resize(self.normalGeometry().size() if self.isMaximized() else self.size())
        self.move_tab_to(tab, win)
        if pos is not None:
            win.move(pos)
        win.show()

    def drag_tab_out(self, tab):
        if tab is None:
            return
        mime = QMimeData()
        mime.setData(MIME_TAB, QByteArray(f"{os.getpid()}:{id(tab)}".encode()))
        drag = QDrag(self.tabs.tabBar())
        drag.setMimeData(mime)
        pm = tab.grab().scaled(360, 260, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        drag.setPixmap(pm)
        drag.setHotSpot(QPoint(30, 10))
        if drag.exec(Qt.MoveAction) == Qt.IgnoreAction and tab.main_window() is self:
            # Dropped outside every Kosmos PDF window: give it a window of its own.
            self.move_tab_to_new_window(tab, QCursor.pos() - QPoint(60, 20))

    def accept_tab_drop(self, mime, index=-1):
        pid, ident = bytes(mime.data(MIME_TAB)).decode().split(":")
        if int(pid) != os.getpid():
            return
        for w in WINDOWS:
            for t in w.doc_tabs():
                if id(t) == int(ident):
                    w.move_tab_to(t, self, index)
                    return

    # window-level drops: tabs from other windows, files from the file manager
    def dragEnterEvent(self, e):
        m = e.mimeData()
        if m.hasFormat(MIME_TAB) or m.hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        m = e.mimeData()
        if m.hasFormat(MIME_TAB):
            self.accept_tab_drop(m)
            e.setDropAction(Qt.MoveAction)
            e.accept()
        elif m.hasUrls():
            self.open_files([u.toLocalFile() for u in m.urls() if u.isLocalFile()])
            e.acceptProposedAction()

    # --- files --------------------------------------------------------------
    def open_dialog(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Open", dialogs.settings().value("last_dir", os.path.expanduser("~")),
                                                "PDF files (*.pdf);;Images (*.png *.jpg *.jpeg *.tif *.tiff *.bmp *.gif *.webp);;All files (*)")
        self.open_files(files)

    def open_when_shown(self, files):
        """Open files once the window is on screen, so a launch shows the window straight
        away, saying what it's opening, instead of nothing until the document is loaded."""
        if not files:
            return
        self._pending_files = files
        names = ", ".join(os.path.basename(f) for f in files[:2]) + (", …" if len(files) > 2 else "")
        self.empty.setText(f"Opening {names}…")
        self.empty.installEventFilter(self)
        QTimer.singleShot(1000, self._open_pending)   # in case the window is never drawn (e.g. starts minimised)

    def eventFilter(self, obj, e):
        if obj is self.empty and e.type() == QEvent.Paint and self._pending_files:
            QTimer.singleShot(0, self._open_pending)   # after this paint reaches the screen
        return super().eventFilter(obj, e)

    def _open_pending(self):
        files, self._pending_files = self._pending_files, None
        if files is None:
            return
        self.empty.removeEventFilter(self)
        try:
            self.open_files(files)
        finally:
            self.empty.setText(EMPTY_TEXT)

    def open_files(self, files):
        """Open each file in a tab (or bring forward the tab it is already in). A file that
        opens puts the window back on the Move tool (or the one chosen in Preferences), ready
        to look through it."""
        opened = False
        for path in files:
            path, pdoc = os.path.abspath(path), None
            dialogs.settings().setValue("last_dir", os.path.dirname(path))
            real = os.path.realpath(path)       # a link to an open file is that file
            existing = next(((w, t) for w in WINDOWS for t in w.doc_tabs()
                             if t.pdoc.path and os.path.realpath(t.pdoc.path) == real), None)
            if existing:
                w, t = existing
                w.tabs.setCurrentWidget(t)
                w.raise_()
                remember_recent(path)
                continue
            try:
                if is_image(path):
                    pdoc = PdfDocument(load_any(path, dialogs.setting("images/page_size", "Letter")),
                                       title=os.path.splitext(os.path.basename(path))[0] + ".pdf")
                    pdoc.set_modified(True)
                else:
                    doc = load_any(path)
                    password = None
                    if doc.needs_pass:
                        password = self.unlock(doc, path)
                        if password is None:
                            continue
                    if not doc.page_count:
                        raise ValueError("it has no pages.")
                    try:                          # before there is a tab: it asks for every page
                        for i in range(doc.page_count):
                            doc.page_xref(i)
                    except Exception as exc:
                        raise ValueError(f"its list of pages is damaged ({exc}).")
                    pdoc = PdfDocument(doc, path=path)
                    if password is not None:      # a save protects the file again with it
                        pdoc.password, pdoc.permissions = password, doc.permissions
                        pdoc.owner = bool(doc.authenticate(password) & 4)
                    elif doc.metadata.get("encryption"):      # restricted only: it opens without a password
                        pdoc.password, pdoc.permissions = "", doc.permissions
                tab = self.add_doc(pdoc)
                if pdoc.path:
                    self.restore_view(tab)
            except Exception as exc:
                for t in self.doc_tabs():
                    if t.pdoc is pdoc:            # a tab that got only part of the way
                        self.tabs.removeTab(self.tabs.indexOf(t))
                        t.thumbs.stop()
                        t.deleteLater()
                QMessageBox.warning(self, "Open", f"Could not open {os.path.basename(path)}:\n{exc}")
                continue
            opened = True
            if pdoc.path:
                remember_recent(pdoc.path)
        if opened:
            self.set_mode(dialogs.opening_tool())

    def restore_view(self, tab):
        """Put a file just opened back at the zoom and page it was left at, if it has been open before."""
        view = dialogs.remembered_view(tab.pdoc.path)
        if not view:
            return
        zoom, fit, page = view
        tab.view.set_zoom(zoom, fit)
        tab.view.go_to_page(page)
        # Again once the tab has its size: until then the pages may not have been laid out
        # at their final zoom (Fit width), and the scroll bar can't reach the page.
        QTimer.singleShot(0, lambda: tab.view.pdoc is tab.pdoc and tab.view.go_to_page(page))

    def clear_recent(self):
        dialogs.settings().remove("recent_files")
        dialogs.forget_views()        # where each was left, too: that is a list of the same files

    def fill_recent_menu(self, m=None):
        """Rebuilt each time it opens, so every window shows the same, current list. It fills
        the Open button's arrow, or another menu when one is given. (The menu panel's Open
        Recent section is recent_rows.)"""
        m = m or self.open_recent_menu
        m.clear()
        files = recent_files()
        if not files:
            m.addAction("No recent documents").setEnabled(False)
            return
        for n, path in enumerate(files):
            name = os.path.basename(path).replace("&", "&&")
            label = f"&{n + 1}  {name}" if n < 9 else f"    {name}"
            act = m.addAction(f"{label}\t{short_folder(path).replace('&', '&&')}",
                              lambda path=path: self.open_files([path]))
            act.setStatusTip(path)
            act.setToolTip(path)
            if not os.path.exists(path):
                act.setEnabled(False)
                act.setText(f"{label}\tnot found")
        m.setToolTipsVisible(True)
        m.addSeparator()
        m.addAction("Clear Recent Documents", self.clear_recent)

    def unlock(self, doc, path):
        """Ask for the file's password until one opens it. Returns that password, or None
        if the user gave up."""
        while True:
            pw, ok = QInputDialog.getText(self, "Password", f"{os.path.basename(path)} is password protected:",
                                          QLineEdit.Password)
            if not ok:
                return None
            if doc.authenticate(pw):
                return pw

    def save(self, tab=None):
        tab = tab or self.tab
        if not tab:
            return False
        if not tab.pdoc.path:
            return self.save_as(tab)
        return self._write(tab, tab.pdoc.path)

    def save_as(self, tab=None):
        tab = tab if isinstance(tab, DocTab) else self.tab
        if not tab:
            return False
        folder = tab.pdoc.folder or dialogs.settings().value("last_dir", os.path.expanduser("~"))
        start = tab.pdoc.path or os.path.join(folder, tab.pdoc.title if tab.pdoc.title.endswith(".pdf")
                                              else tab.pdoc.title + ".pdf")
        path, _ = QFileDialog.getSaveFileName(self, "Save As", start, "PDF files (*.pdf)")
        if not path:
            return False
        if not path.lower().endswith(".pdf") and not in_portal(path):    # (a lent name can't be changed)
            path += ".pdf"
            # The dialog asked about replacing the name as typed, not this one.
            if os.path.exists(path) and QMessageBox.question(
                    self, "Save As", f"{os.path.basename(path)} already exists. Replace it?") != QMessageBox.Yes:
                return False
        # Not over a file open in another tab: two tabs would then each save over the other's
        # work, and a redacted copy saved over its original could have the original saved back.
        real = os.path.realpath(path)
        for w in WINDOWS:
            for other in w.doc_tabs():
                if other is not tab and other.pdoc.path and os.path.realpath(other.pdoc.path) == real:
                    QMessageBox.warning(self, "Save As", f"{os.path.basename(path)} is open in another tab. "
                                        "Choose a different name, or close that tab first.")
                    return False
        return self._write(tab, path)

    def _write(self, tab, path):
        try:
            if not self._write_checked(tab, path):
                return False
        except Exception as exc:        # from the checks too: a damaged page can stop those
            QMessageBox.warning(self, "Save", f"Could not save:\n{exc}")
            return False
        dialogs.settings().setValue("last_dir", os.path.dirname(path))
        remember_recent(path)
        tab.update_title()
        self.statusBar().showMessage(f"Saved {path}", 5000)
        return True

    def _write_checked(self, tab, path):
        """Save, after asking whatever needs asking first. False if the user would rather not."""
        tab.pdoc.settle()               # a note still being typed goes onto its page first
        if tab.pdoc.changed_on_disk(path) and QMessageBox.question(
                self, "Save", f"{os.path.basename(path)} has been changed by another program (or by a sync from "
                "another computer) since it was opened here. Save anyway, replacing that version?") != QMessageBox.Yes:
            return False
        if os.path.exists(path) and not os.access(path, os.W_OK) and QMessageBox.question(
                self, "Save", f"{os.path.basename(path)} is marked read-only. Replace it anyway?") != QMessageBox.Yes:
            return False
        if is_signed(tab.pdoc.doc) and not getattr(tab.pdoc, "signature_noted", False):
            if QMessageBox.question(
                    self, "Save", "This PDF is digitally signed. Saving it from here rewrites the file, so the "
                    "signature will no longer show as valid"
                    + (", and this replaces the signed original." if tab.pdoc.path and os.path.realpath(path) == os.path.realpath(tab.pdoc.path)
                       else "; the signed original stays as it is.")
                    + " Save anyway?") != QMessageBox.Yes:
                return False
            tab.pdoc.signature_noted = True     # asked once for this document
        n = tab.pdoc.redaction_count()
        if n:
            box = QMessageBox(QMessageBox.Warning, "Unapplied redactions",
                              f"{n} area(s) are marked for redaction but not yet applied, so the content "
                              "underneath is still in the file. Redactions are saved as a separate copy, "
                              "so the original stays as it is.", parent=self)
            copy = box.addButton("Save Redacted Copy…", QMessageBox.AcceptRole)
            box.addButton("Save with Marks Only", QMessageBox.DestructiveRole)
            box.addButton(QMessageBox.Cancel)
            box.exec()
            if box.clickedButton() is copy:
                self.save_redacted_copy(tab)
                return False                # this document itself wasn't saved
            if box.clickedButton() is box.button(QMessageBox.Cancel):
                return False
        tab.pdoc.save(path)
        return True

    def print_doc(self):
        t = self.tab
        if not t:
            return
        t.pdoc.settle()
        doc, title = t.pdoc.doc, t.pdoc.title
        n = t.pdoc.redaction_count()
        if n:
            box = QMessageBox(QMessageBox.Question, "Print",
                              f"{n} area(s) are marked for redaction but not yet removed, so what is under "
                              "them would still print. Would you like to print with the marked content "
                              "redacted? The document itself stays as it is.", parent=self)
            redacted = box.addButton("Print Redacted", QMessageBox.AcceptRole)
            box.addButton("Print As Marked", QMessageBox.DestructiveRole)
            box.addButton(QMessageBox.Cancel)
            box.setDefaultButton(redacted)
            box.exec()
            if box.clickedButton() is box.button(QMessageBox.Cancel):
                return
            if box.clickedButton() is redacted:
                doc = t.pdoc.redacted_copy(self.redact_style).doc
                title = os.path.splitext(title)[0] + " - Redacted.pdf"
        done = printing.print_dialog(self, doc, title, t.view.current_page,
                                     [] if t.thumbs.isHidden() else t.thumbs.selected_pages())    # (hidden, it can't be seen)
        if done:
            self.statusBar().showMessage(f"Sent {title} to the printer.", 5000)
        elif done is None:
            QMessageBox.warning(self, "Print", "The printer could not be started. Please check that it is "
                                "connected and turned on, then try again.")

    def maybe_save(self, tab):
        try:
            tab.pdoc.settle()           # a note still being typed counts as a change
        except Exception as exc:
            QMessageBox.warning(self, "Unsaved changes", f"The note being typed in {tab.pdoc.title} could not be added:\n{exc}")
            return False
        if not tab.pdoc.modified:
            return True
        r = QMessageBox.question(self, "Unsaved changes", f"Save changes to {tab.pdoc.title}?",
                                 QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
        if r == QMessageBox.Save:
            return self.save(tab)
        return r == QMessageBox.Discard

    def close_tab(self, tab, asked=False):
        self.tabs.setCurrentWidget(tab)
        if not asked and not self.maybe_save(tab):
            return False
        if tab.pdoc.path:
            dialogs.remember_view(tab.pdoc.path, tab.view.zoom, tab.view.fit, tab.view.current_page)
        self.detach_tab(tab)
        tab.thumbs.stop()
        renderer.service().release(tab.pdoc)
        tab.pdoc.doc.close()
        tab.deleteLater()
        return True

    def closeEvent(self, e):
        e.ignore()          # until everything is dealt with: an error on the way must not close the window
        # Every tab is asked about before any is closed: Cancel at the third then leaves the
        # first two open, and what was to be discarded in them still there.
        asked = self.doc_tabs()
        for t in asked:
            self.tabs.setCurrentWidget(t)
            if not self.maybe_save(t):
                return
        for t in asked:
            self.close_tab(t, asked=True)
        if self.tabs.count():       # a file handed over by another launch meanwhile: the window stays, for that
            return
        if self in WINDOWS:
            WINDOWS.remove(self)
        s = dialogs.settings()
        s.setValue("window/maximized", self.isMaximized())
        if not self.isMaximized() and not self.isFullScreen():
            s.setValue("window/size", self.size())        # maximized, the size to go back to stays as it was
        e.accept()

    # --- edit ---------------------------------------------------------------
    def copy(self):
        t = self.tab
        if not t:
            return
        if t.thumbs.hasFocus():
            t.copy_pages()
        elif not t.view.copy_text():
            self.statusBar().showMessage("Select some text first, or click in the thumbnails to copy pages.", 4000)

    def cut(self):
        if self.tab and self.tab.thumbs.hasFocus():
            self.tab.cut_pages()

    def select_all(self):
        t = self.tab
        if t:
            t.thumbs.selectAll() if t.thumbs.hasFocus() else t.view.select_all_on_page()

    # --- tools --------------------------------------------------------------
    def combine(self, images_only=False):
        dlg = dialogs.CombineDialog(self, images_only=images_only)
        if not dlg.exec() or not dlg.files():
            return
        size = dlg.size_choice()
        out = fitz.open()
        for f in dlg.files():
            try:
                out.insert_pdf(load_any(f, size))
            except Exception as exc:
                QMessageBox.warning(self, "Combine", f"Skipped {os.path.basename(f)}:\n{exc}")
        if out.page_count:
            pdoc = PdfDocument(out, title="Images.pdf" if images_only else "Combined.pdf")
            pdoc.set_modified(True)
            self.add_doc(pdoc)

    def bates(self):
        t = self.tab
        tabs = self.doc_tabs()
        dlg = dialogs.BatesDialog(self, t.pdoc.page_count, len(tabs))
        if not dlg.exec():
            return
        targets = tabs if dlg.all_docs.isChecked() else [t]
        n = dlg.start.value()
        first = n
        begun = []          # (document, its undo and redo steps before this)
        try:
            for tab in targets:
                pdoc = tab.pdoc
                pdoc.settle()
                steps = list(pdoc._undo), list(pdoc._redo)
                pdoc.checkpoint()
                begun.append((pdoc, *steps))
                n = dialogs.stamp_bates(pdoc.doc, n, **dlg.values())
                pdoc.edited(range(pdoc.page_count))
        except Exception as exc:
            # All or none: a set numbered part-way would have to be sorted out by hand.
            for done, undo, redo in begun:
                data, state = done._undo[-1]
                done.replace(data, checkpoint=False, state=state)
                done._undo[:], done._redo[:] = undo, redo
            self.update_state()
            QMessageBox.warning(self, "Bates Number", f"Could not number {pdoc.title}:\n{exc}\n\nNo numbers were added"
                                + (" to any of the open files." if len(targets) > 1 else "."))
            return
        dlg.remember(n)
        self.statusBar().showMessage(f"Bates numbered {dlg.fmt(first)} to {dlg.fmt(n - 1)}.", 8000)

    def bates_files(self):
        dlg = dialogs.BatesFilesDialog(self)
        if not dlg.exec():
            return
        files = dlg.list.files()
        progress = QProgressDialog("Bates numbering…", None, 0, len(files), self)
        progress.setWindowTitle("Bates Number Files")
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(400)
        done, n = [], dlg.fields.start.value()
        try:
            for k, f in enumerate(files):
                progress.setValue(k)
                progress.setLabelText(f"Bates numbering {os.path.basename(f)}…")
                QApplication.processEvents()
                more, n = dialogs.number_files([f], dlg.folder.text(), dlg.naming_key(), n, dlg.fields)
                done += more
        except Exception as exc:
            progress.reset()
            QMessageBox.warning(self, "Bates Number Files",
                                f"Stopped at {os.path.basename(files[len(done)])}:\n{exc}\n\n"
                                f"{len(done)} file(s) were numbered before it.")
            if not done:
                return
        progress.setValue(len(files))
        dlg.fields.remember(n)
        first, last = dlg.fields.fmt(done[0][1]), dlg.fields.fmt(done[-1][2])
        box = QMessageBox(QMessageBox.Information, "Bates Number Files",
                          f"Numbered {len(done)} file(s), {first} to {last}, into {dlg.folder.text()}.\n"
                          "The original files are unchanged.", parent=self)
        open_folder = box.addButton("Open Folder", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Close)
        box.exec()
        if box.clickedButton() is open_folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(dlg.folder.text()))

    def label_files(self):
        """Tools › Label Exhibit Files: label a set of files in order, into copies or in place."""
        dlg = labels.LabelFilesDialog(self)
        if not dlg.exec():
            return
        files, targets = dlg.list.files(), dlg.targets()
        in_place = dlg.in_place.isChecked()
        reopen = []
        if in_place:
            # A file open in a tab is closed first (and opened again afterwards, at its new
            # name), so the tab doesn't go on showing the old file; unsaved changes are its own.
            wanted = {os.path.realpath(f): t for f, t in zip(files, targets)}
            open_tabs = [(w, t) for w in WINDOWS for t in w.doc_tabs() if t.pdoc.path and os.path.realpath(t.pdoc.path) in wanted]
            for _, t in open_tabs:
                t.pdoc.settle()             # a note still being typed is a change too
            unsaved = [os.path.basename(t.pdoc.path) for _, t in open_tabs if t.pdoc.modified]
            if unsaved:
                QMessageBox.information(self, "Label Exhibit Files",
                                        "These files are open with unsaved changes; save or close them first:\n"
                                        + "\n".join(unsaved))
                return
            was_open = []
            for w, t in open_tabs:
                path = t.pdoc.path
                w._staying = True           # a window left with no tab stays, to take its file back
                if not w.close_tab(t):      # kept open after all: its file can't be renamed under it
                    self.open_files(was_open)
                    self._labelling_over()
                    return
                was_open.append(path)
                reopen.append(wanted[os.path.realpath(path)])
        progress = QProgressDialog("Labelling…", None, 0, len(files), self)
        progress.setWindowTitle("Label Exhibit Files")
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(400)

        def report(k, f):
            progress.setValue(k)
            progress.setLabelText(f"Labelling {os.path.basename(f)}…")
            QApplication.processEvents()

        params = dlg.fields.params()
        try:
            done = labels.label_files(files, targets, params, dlg.position.currentText(), dlg.margin.value(),
                                      in_place, report)
        except Exception as exc:
            progress.reset()
            QMessageBox.warning(self, "Label Exhibit Files", f"Stopped:\n{exc}\n\nNo file was changed.")
            if reopen:
                self.open_files(was_open)
            self._labelling_over()
            return
        progress.setValue(len(files))
        labels.remember(dialogs.settings(), dict(params, designation=done[-1][1]), placed=True)
        if reopen:
            self.open_files(reopen)
        self._labelling_over()
        renumbered = sum(1 for _, _, had in done if had)
        where = "where they were" if in_place else f"into {dlg.folder.text()}"
        what = f"Labelled {len(done)} file(s), {done[0][1]} to {done[-1][1]}, {where}."
        if renumbered:
            what += f" {renumbered} already had a label, which was renumbered."
        box = QMessageBox(QMessageBox.Information, "Label Exhibit Files",
                          what + ("" if in_place else "\nThe original files are unchanged."), parent=self)
        open_folder = box.addButton("Open Folder", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Close)
        box.exec()
        if box.clickedButton() is open_folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(done[0][0])))

    def _labelling_over(self):
        for w in list(WINDOWS):
            if getattr(w, "_staying", False):
                w._staying = False
                if w is not self:
                    w._close_if_empty()

    def _need_ocrmypdf(self):
        if dialogs.ocrmypdf_available():
            return True
        if sys.platform == "win32":
            how = ("The Windows installer includes them; if they have gone missing, installing Kosmos PDF again "
                   "from kosmos.law puts them back.")
        else:
            how = "sudo apt install ocrmypdf tesseract-ocr"
        QMessageBox.information(self, "OCRmyPDF needed", f"This needs OCRmyPDF and Tesseract:\n\n{how}")
        return False

    def ocr(self):
        if not self._need_ocrmypdf():
            return
        # OCR redraws each page as a picture, marks and all: the marks would stop being
        # marks, with what is under them still there.
        t = self.tab                    # as it is now: another file may open while a question is up
        if t.pdoc.redaction_count():
            t = self._ask_redacted_copy("OCR")
            if not t:
                return
        dlg = dialogs.OcrDialog(self)
        if dlg.exec():
            self.jobs.add(ExternalJob(self, t, dlg.args(), "OCR"))

    def pdfa(self):
        if not self._need_ocrmypdf():
            return
        t = self.tab                    # as it is now: another file may open while a question is up
        if t.pdoc.redaction_count():
            t = self._ask_redacted_copy("convert")
            if not t:
                return
        dlg = dialogs.PdfaDialog(self)
        if dlg.exec():
            self.jobs.add(ExternalJob(self, t, dlg.args(), "PDF/A conversion"))

    def _ask_redacted_copy(self, doing):
        """Before converting or flattening a document with unapplied marks: offer to do it
        to a redacted copy (which becomes the current tab) instead, leaving the original as
        it is. Returns the copy's tab, or None if the user would rather not go on."""
        t = self.tab                    # another file may open, and be the current one, while the question is up
        r = QMessageBox.question(self, "Unapplied redactions",
                                 f"Some content is marked for redaction but not yet removed. Make a redacted copy, "
                                 f"and {doing} that instead? " + self._carried_note(t)
                                 + "The original stays as it is.",
                                 QMessageBox.Yes | QMessageBox.Cancel)
        return self.redacted_copy(t) if r == QMessageBox.Yes else None

    def flatten(self):
        t = self.tab
        if t.pdoc.redaction_count():
            t = self._ask_redacted_copy("flatten")
            if not t:
                return
        r = QMessageBox.question(self, "Flatten", "Merge all annotations and form fields into the page content? "
                                 "They will no longer be editable (Undo is available until you close the file).")
        if r == QMessageBox.Yes:
            t.pdoc.flatten()
            self.statusBar().showMessage("Flattened.", 5000)

    def redact_search(self):
        t = self.tab
        term, ok = QInputDialog.getText(self, "Search to Redact",
                                        "Mark every occurrence of (not case-sensitive):")
        if not ok or not term.strip():
            return
        claim_store(t.pdoc.doc)
        hits = [(i, r) for i in range(t.pdoc.page_count) for r in t.pdoc.doc[i].search_for(term)]
        if not hits:
            QMessageBox.information(self, "Search to Redact", f"“{term}” was not found.")
            return
        t.pdoc.checkpoint()
        pages = set()
        for i, r in hits:
            mark_redaction(t.pdoc.doc[i], r)
            pages.add(i)
        t.pdoc.edited(sorted(pages))
        self.statusBar().showMessage(f"Marked {len(hits)} occurrence(s) on {len(pages)} page(s). "
                                     "Review them, then Save Redacted Copy.", 10000)

    def apply_redactions(self):
        """Save Redacted Copy: the marked content removed for good, in a copy."""
        t = self.tab
        n = t.pdoc.redaction_count()
        if not n:
            QMessageBox.information(self, "Save Redacted Copy", "Nothing is marked for redaction yet. "
                                    "Select the text to redact, draw a box around an area, or use Search.")
            return
        r = QMessageBox.question(self, "Save Redacted Copy",
                                 f"Save a copy with the content under {n} marked area(s) removed for good? "
                                 "Text, images, drawings, form fields and annotations beneath the marks are "
                                 "deleted, not just covered. " + self._carried_note(t) + "The original stays as it is.")
        if r == QMessageBox.Yes:
            self.save_redacted_copy(t)

    def _carried_note(self, t):
        """A sentence on what else a redacted copy of tab t will leave out, if the document has any of it."""
        props, bookmarks, files = carried(t.pdoc.doc)
        parts = (["its properties (title, author)"] if props else []) \
            + ([f"its {bookmarks} bookmark{'s' if bookmarks != 1 else ''}"] if bookmarks else []) \
            + ([f"its {files} attached file{'s' if files != 1 else ''}"] if files else [])
        if not parts:
            return ""
        listed = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
        return f"The copy also leaves out the document's {listed[4:]}, which could repeat what is redacted. "

    def redacted_copy(self, t):
        """Open a copy of tab t with its marked content removed, in a new tab beside it."""
        tab = self.add_doc(t.pdoc.redacted_copy(self.redact_style), self.tabs.indexOf(t) + 1)
        self.set_mode("select")
        return tab

    def save_redacted_copy(self, t):
        tab = self.redacted_copy(t)
        if self.save_as(tab):
            self.statusBar().showMessage(f"Saved the redacted copy as {tab.pdoc.path}. "
                                         f"{t.pdoc.title} is unchanged.", 10000)
        else:
            self.statusBar().showMessage("The redacted copy is open in its own tab, not yet saved.", 10000)

    def preferences(self):
        dlg = dialogs.PreferencesDialog(self, self.toolbar_icons())
        dlg.toolbar_changed.connect(lambda: [w.apply_toolbar() for w in WINDOWS])     # as it is rearranged
        dlg.exec()

    def check_for_updates(self):
        """Looks for a newer version, and inside the Flatpak installs it (see updates.py)."""
        running = getattr(self, "update_check", None)
        if running is None or running.finished:
            self.update_check = updates.Check(self)

    def about(self):
        QMessageBox.about(self, "Kosmos PDF", f"Kosmos PDF {QApplication.instance().applicationVersion()}\n"
                          "A lightweight PDF viewer and editor.\n\n"
                          f"PyMuPDF {fitz.VersionBind}, Qt {qVersion()}\n"
                          "OCR and PDF/A by OCRmyPDF and Tesseract.")
