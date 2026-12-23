"""Continuous-scroll page view with the annotation tools."""
import bisect
import json
import math
import re
import time
from collections import OrderedDict

import pymupdf as fitz
from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QCursor, QFont, QFontMetricsF, QGuiApplication, QImage, QPainter, QPen, QPixmap,
                           QTextBlockFormat, QTextCursor)
from PySide6.QtWidgets import QApplication, QFrame, QMenu, QScrollArea, QTextEdit, QToolButton, QWidget

from . import labels, renderer
from .core import MIME_PAGES, annot_of, claim_store, mark_redaction, mime_pdf_bytes, parse_da_fontsize
from .theme import NOTE_MENU_ICON, Colors, draw_page_shadow, lucide

MARGIN = 12      # space around and between pages, in screen pixels
FIND_OTHER = QColor(255, 222, 0, 95)       # find matches: yellow, stronger than the firm's pale highlight
FIND_CURRENT = QColor(255, 204, 0, 175)
FIND_OUTLINE = QColor(176, 132, 0)
REDACT_WASH = QColor(168, 74, 92, 52)      # over marked areas: mauve, as the redaction bar, and see-through
REDACT_EDGE = QColor(168, 74, 92, 170)     # the box being drawn around an area
CACHE_PAGES = 24
AHEAD = 2             # pages beyond the ones in view that are drawn in readiness
MAX_PIXELS = 64_000_000       # the most a page is drawn at; past that (a plan sheet at 800%) it is drawn at this and stretched
CACHE_PIXELS = 320_000_000    # and the most the cached pages may add up to, as long as those in view are kept
# The zoom steps for the scroll wheel and Zoom In/Out, as in browsers: round numbers, about 10% apart
# near 100% and wider further out. From a zoom between steps (after Fit Width, say) the next one is used.
ZOOM_LEVELS = (0.1, 0.25, 0.33, 0.5, 0.67, 0.75, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0, 5.0,
               6.0, 8.0)
def _hex(h):
    return tuple(int(h[k:k + 2], 16) / 255 for k in (1, 3, 5))


# The firm's highlight colours, from the Highlights macros in the Craig Legal
# Writer Kit (Config Libre); Beige is from the older Macros.bas.
HIGHLIGHT_COLORS = {
    "Yellow": _hex("#ffffa6"),
    "Green": _hex("#dde8cb"),
    "Purple": _hex("#dedce6"),
    "Beige": _hex("#ddd8c3"),
}


def text_markup(annot_type):
    """Highlights and their kin. They belong to the text, so the mouse passes through
    them to the text beneath: select the text to change or clear them."""
    return annot_type in (fitz.PDF_ANNOT_HIGHLIGHT, fitz.PDF_ANNOT_UNDERLINE, fitz.PDF_ANNOT_STRIKE_OUT,
                          fitz.PDF_ANNOT_SQUIGGLY)


def turn_matrix(page):
    """Unrotated page coordinates (as text is found and annotations are added in) -> the page
    as displayed. PyMuPDF's own page.rotation_matrix is the same thing except on a rotated page
    with a UserUnit, which it leaves out."""
    w, h = page.rect.width, page.rect.height
    return {90: fitz.Matrix(0, 1, -1, 0, w, 0), 180: fitz.Matrix(-1, 0, 0, -1, w, h),
            270: fitz.Matrix(0, -1, 1, 0, 0, h)}.get(page.rotation, fitz.Matrix(1, 0, 0, 1, 0, 0))


def file_matrix(page):
    """The file's own coordinates (an annotation's /Rect) -> the page as displayed: rotation,
    crop, origin and UserUnit together (see labels.set_label_rect)."""
    ctm = fitz.mupdf.FzMatrix()
    fitz.mupdf.pdf_page_transform(page._pdf_page(), fitz.mupdf.FzRect(fitz.mupdf.FzRect.Fixed_UNIT), ctm)
    return fitz.Matrix(ctm.a, ctm.b, ctm.c, ctm.d, ctm.e, ctm.f)


def user_unit(page):
    """How many points one unit of the file's own coordinates is: 1, but for a page with a
    /UserUnit. Font sizes in the file are in those units too."""
    m = file_matrix(page)
    return abs(m.a * m.d - m.b * m.c) ** 0.5 or 1.0


def unrotated(page, rect):
    """A rectangle PyMuPDF gives for an annotation (its rect or vertices) in the coordinates
    text has. PyMuPDF takes the page's rotation off those with its own matrix (see turn_matrix)."""
    return fitz.Rect(rect) * page.rotation_matrix * ~turn_matrix(page)


def highlight_rects(page, annot):
    """The marked areas of a highlight, one rectangle per line."""
    v = annot.vertices or []
    return [unrotated(page, r) for r in [fitz.Quad(v[k:k + 4]).rect for k in range(0, len(v) - 3, 4)] or [annot.rect]]


def file_numbers(doc, xref, key):
    """The numbers in an array of a PDF object (/Rect, say), or [] if it has none such."""
    kind, value = doc.xref_get_key(xref, key)
    if kind == "xref":
        value = doc.xref_object(int(value.split()[0]))
    return [float(v) for v in re.findall(r"-?\d*\.?\d+", value)] if value.strip().startswith("[") and " R" not in value else []


def _helv():
    global _HELV
    if _HELV is None:
        _HELV = fitz.Font("helv")
    return _HELV


_HELV = None


def movable(annot_type):
    """Annotations the select tool can drag about. (A function rather than a set, so
    importing this module doesn't load PyMuPDF; see app.defer_import.)"""
    return annot_type in (fitz.PDF_ANNOT_FREE_TEXT, fitz.PDF_ANNOT_REDACT, fitz.PDF_ANNOT_SQUARE,
                          fitz.PDF_ANNOT_TEXT, fitz.PDF_ANNOT_STAMP)


def page_chars(page):
    """Characters in reading order as (rect, char, line_id), unrotated coords."""
    chars, line_id = [], 0
    claim_store(page.parent)
    flags = fitz.TEXT_PRESERVE_WHITESPACE | fitz.TEXT_PRESERVE_LIGATURES | fitz.TEXT_MEDIABOX_CLIP
    for block in page.get_text("rawdict", flags=flags)["blocks"]:
        if block["type"] != 0:
            continue
        for line in block["lines"]:
            line_id += 1
            for span in line["spans"]:
                for ch in span["chars"]:
                    chars.append((fitz.Rect(ch["bbox"]), ch["c"], line_id))
    return chars


def nearest_char(chars, pt, max_dist=None):
    # Level with a line of text (within the middle of its height), the nearest character
    # is one on that line, however far along: past the end of a short line is still that
    # line, not the start of the next, whose taller box reaches up beside it.
    # A line may run up or down the page (a page stored on its side, which reads upright
    # once turned): then "along" and "across" are the other way about.
    boxes = {}
    for r, _, line in chars:
        a = boxes.get(line)
        boxes[line] = [min(a[0], r.x0), min(a[1], r.y0), max(a[2], r.x1), max(a[3], r.y1), a[4] + 1] if a \
            else [r.x0, r.y0, r.x1, r.y1, 1]
    upright = {line for line, (x0, y0, x1, y1, n) in boxes.items() if n > 1 and y1 - y0 > x1 - x0}
    level = set()
    for line, (x0, y0, x1, y1, _) in boxes.items():
        at, lo, hi = (pt.x, x0, x1) if line in upright else (pt.y, y0, y1)
        if abs(at - (lo + hi) / 2) <= 0.3 * (hi - lo):
            level.add(line)
    best, best_d = None, None
    for idx, (r, _, line) in enumerate(chars):
        if level and line not in level:
            continue
        dx = max(r.x0 - pt.x, 0, pt.x - r.x1)
        dy = max(r.y0 - pt.y, 0, pt.y - r.y1)
        d = dx * 4 + dy if line in upright else dy * 4 + dx   # prefer characters on the same line
        if best_d is None or d < best_d:
            best, best_d = idx, d
            if d == 0:
                break
    if max_dist is not None and (best_d is None or best_d > max_dist):
        return None
    return best


def word_bounds(chars, idx):
    """(first, last) character indices of the word containing chars[idx]."""
    line = chars[idx][2]
    lo = hi = idx
    if chars[idx][1].isspace():       # between two words is neither of them
        return lo, hi
    while lo > 0 and chars[lo - 1][2] == line and not chars[lo - 1][1].isspace():
        lo -= 1
    while hi + 1 < len(chars) and chars[hi + 1][2] == line and not chars[hi + 1][1].isspace():
        hi += 1
    return lo, hi


def line_rects(chars, lo, hi):
    """One rectangle per text line covering chars[lo..hi]."""
    rects = {}
    for r, c, line in chars[lo:hi + 1]:
        if r.is_empty:
            continue
        rects[line] = rects[line] | r if line in rects else fitz.Rect(r)
    return list(rects.values())


# Characters searched as if they were the plain ones, so "find" matches the "ﬁ" ligature
# and "Plaintiff's" matches "Plaintiff’s".
SEARCH_AS = {"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st",
             "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u00a0": " "}


def search_pattern(term, match_case=False, whole_words=False):
    """A regular expression for a find term, or None for an empty one. Spaces in the
    term match any run of spaces or a line break, so a phrase wrapped onto the next
    line is still found."""
    words = "".join(SEARCH_AS.get(c, c) for c in term).split()
    if not words:
        return None
    pattern = r"\s+".join(re.escape(w) for w in words)
    if whole_words:
        pattern = rf"(?<!\w){pattern}(?!\w)"
    return re.compile(pattern, 0 if match_case else re.IGNORECASE)


def find_in_chars(chars, pattern):
    """Each match of pattern in a page's characters, as a list of rectangles (one per line)."""
    text, owner = [], []          # the searchable text, and the character each of its letters came from
    last_line = None
    for n, (_, c, line) in enumerate(chars):
        if last_line is not None and line != last_line:
            text.append(" ")              # a line break reads as a space
            owner.append(None)
        last_line = line
        for letter in SEARCH_AS.get(c, c):
            text.append(letter)
            owner.append(n)
    hits = []
    for m in pattern.finditer("".join(text)):
        used = [n for n in owner[m.start():m.end()] if n is not None]
        if used:
            hits.append(line_rects(chars, used[0], used[-1]))
    return hits


def chars_text(chars, lo, hi):
    out, last = [], None
    for _, c, line in chars[lo:hi + 1]:
        if last is not None and line != last:
            out.append("\n")
        out.append(c)
        last = line
    return "".join(out)


class TypewriterEditor(QTextEdit):
    """Inline editor for typewriter text; commits on focus-out, Esc or Ctrl+Enter.

    Focus moving to a widget marked with the "keepsTypewriterOpen" property (the
    font-size box) does not commit, so the size can be changed mid-note.

    Text is laid out the way MuPDF lays out a FreeText annotation (Helvetica
    metrics, first baseline 0.8 em below the top, lines 1.2 em apart), so it
    does not jump when the note is saved.
    """
    BASELINE, LEADING = 0.8, 1.2   # ems; measured from MuPDF's FreeText rendering

    def __init__(self, canvas, page, vis_pt, anchor, font_px, text="", on_commit=None, accent="#3a7bd5"):
        super().__init__(canvas)
        self.page_index, self.vis_pt, self.anchor, self.on_commit = page, vis_pt, anchor, on_commit
        self._done = False
        self._formatting = False
        self.setAcceptRichText(False)
        # Black, as the saved note will be, whatever the theme: in a dark theme (Windows
        # dark mode, say) the text and caret would otherwise be near-white on the pale yellow.
        self.setStyleSheet("QTextEdit{background:rgba(255,255,225,215);border:1px dashed " + accent + ";color:#000000;"
                           "selection-background-color:#3a7bd5;selection-color:#ffffff;}")
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setLineWrapMode(QTextEdit.NoWrap)
        self.document().setDocumentMargin(2)
        self.setPlainText(text)
        self.textChanged.connect(self._text_changed)
        self.set_font_px(font_px)

    def set_font_px(self, font_px):
        self.font_px = font_px
        f = QFont("Helvetica")
        f.setStyleHint(QFont.SansSerif)
        f.setPointSizeF(max(3.0, font_px * 72 / self.logicalDpiY()))   # fractional, unlike pixel sizes
        self.setFont(f)
        self.document().setDefaultFont(f)
        typed = self.document().isUndoAvailable()
        self._apply_leading()
        if not typed:
            self.document().clearUndoRedoStacks()      # nothing typed yet, so nothing to undo
        self._fit()

    def _apply_leading(self):
        """Give each line the note's spacing. Only lines that lack it are touched, as part of
        the edit that brought them: a step of its own would be all that Ctrl+Z undid, and
        would be made again at once; and any change here would end the chance to redo."""
        want, fixed = self.LEADING * self.font_px, QTextBlockFormat.LineHeightTypes.FixedHeight.value
        wrong, block = [], self.document().begin()
        while block.isValid():
            f = block.blockFormat()
            if f.lineHeightType() != fixed or abs(f.lineHeight() - want) > 0.001:
                wrong.append(block.position())
            block = block.next()
        if not wrong:
            return
        self._formatting = True
        fmt = QTextBlockFormat()
        fmt.setLineHeight(want, fixed)
        cur = QTextCursor(self.document())
        cur.joinPreviousEditBlock()
        for at in wrong:
            cur.setPosition(at)
            cur.mergeBlockFormat(fmt)
        cur.endEditBlock()
        self._formatting = False

    def _text_changed(self):
        if not self._formatting:
            self._apply_leading()      # pasted lines get the same spacing
            self._fit()

    def _fit(self):
        fm = QFontMetricsF(self.font())
        lines = self.toPlainText().split("\n") or [""]
        m = self.document().documentMargin()
        frame = self.frameWidth()
        w = max(fm.horizontalAdvance(l) for l in lines) + fm.horizontalAdvance("M") + 2 * (m + frame)
        h = self.LEADING * self.font_px * len(lines) + 2 * (m + frame) + 2
        self.resize(max(round(w), 40), round(h))
        self.place()

    def place(self):
        """Move so the first baseline sits where MuPDF will draw it."""
        self.ensurePolished()
        block = self.document().firstBlock()
        line = block.layout().lineAt(0)
        if not line.isValid():
            return
        top = self.document().documentLayout().blockBoundingRect(block).topLeft()
        vp = self.viewport().geometry().topLeft()
        x = self.anchor.x() - (vp.x() + top.x() + line.x())
        y = self.anchor.y() + self.BASELINE * self.font_px - (vp.y() + top.y() + line.y() + line.ascent())
        self.move(round(x), round(y))
        for w in getattr(self, "attachments", ()):
            w.follow()

    def move_by(self, delta):
        """Shift the note by a screen offset, keeping its top-left corner on the page."""
        r = self.page_rect
        x = min(max(self.anchor.x() + delta.x(), r.left()), r.right() - 8)
        y = min(max(self.anchor.y() + delta.y(), r.top()), r.bottom() - 8)
        self.anchor = QPointF(x, y)
        self.vis_pt = fitz.Point((x - r.left()) / self.zoom, (y - r.top()) / self.zoom)
        self.place()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape or (e.key() in (Qt.Key_Return, Qt.Key_Enter) and e.modifiers() & Qt.ControlModifier):
            self.commit()
            return
        super().keyPressEvent(e)

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        if e.reason() in (Qt.ActiveWindowFocusReason, Qt.PopupFocusReason):
            return   # switched to another window or opened a menu: keep typing later
        QTimer.singleShot(0, self._commit_unless_kept_open)

    def _commit_unless_kept_open(self):
        if self._done:
            return
        w = QApplication.focusWidget()
        while w is not None:
            if w is self or w.property("keepsTypewriterOpen"):
                return
            w = w.parentWidget()
        self.commit()

    def commit(self):
        if self._done:
            return
        self._done = True
        text = self.toPlainText().rstrip("\n")
        if self.on_commit:
            try:
                self.on_commit(self, text)
            except Exception:
                self._done = False        # it couldn't be put on the page: stay open, so nothing typed is lost
                raise
        self.close_controls()

    def close_controls(self):
        """Hide and dispose of the editor and the controls attached to it."""
        self._done = True
        self.hide()
        for w in getattr(self, "attachments", ()):
            w.hide()
            w.deleteLater()
        self.deleteLater()


class DragHandle(QWidget):
    """Grip on the left edge of a typewriter box. Drag it to move the note, or
    click it and nudge with the arrow keys (Shift for bigger steps).

    It takes focus when clicked; otherwise Qt would give focus to the page
    behind it, which closes the note. It carries "keepsTypewriterOpen", so the
    note stays open while the handle has focus.
    """
    WIDTH = 12
    NUDGE, BIG_NUDGE = 1, 10      # screen pixels

    def __init__(self, editor, color):
        super().__init__(editor.parentWidget())
        self.editor, self.color = editor, QColor(color)
        self._last = None
        self.setFocusPolicy(Qt.ClickFocus)
        self.setProperty("keepsTypewriterOpen", True)
        self.setCursor(Qt.OpenHandCursor)
        self.setToolTip("Drag to move, or click and use the arrow keys")

    def follow(self):
        g = self.editor.geometry()
        self.setGeometry(g.left() - self.WIDTH + 1, g.top(), self.WIDTH, g.height())
        self.raise_()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(self.color.darker(135) if self.hasFocus() else self.color)
        p.drawRoundedRect(QRectF(self.rect()), 3, 3)
        p.setBrush(QColor(255, 255, 255, 235))
        cx, cy = self.width() / 2, self.height() / 2
        for dy in (-4.5, 0, 4.5):
            for dx in (-2, 2):
                p.drawEllipse(QPointF(cx + dx, cy + dy), 1.1, 1.1)
        p.end()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._last = e.globalPosition()
            self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, e):
        if self._last is not None:
            self.editor.move_by(e.globalPosition() - self._last)
            self._last = e.globalPosition()

    def mouseReleaseEvent(self, e):
        self._last = None
        self.setCursor(Qt.OpenHandCursor)

    def keyPressEvent(self, e):
        step = self.BIG_NUDGE if e.modifiers() & Qt.ShiftModifier else self.NUDGE
        moves = {Qt.Key_Left: (-step, 0), Qt.Key_Right: (step, 0), Qt.Key_Up: (0, -step), Qt.Key_Down: (0, step)}
        if e.key() in moves:
            self.editor.move_by(QPointF(*moves[e.key()]))
        elif e.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Tab):
            self.editor.setFocus()          # back to typing
        elif e.key() == Qt.Key_Escape:
            self.editor.commit()
        else:
            super().keyPressEvent(e)

    def focusInEvent(self, e):
        self.update()

    def focusOutEvent(self, e):
        self.update()
        if e.reason() not in (Qt.ActiveWindowFocusReason, Qt.PopupFocusReason):
            QTimer.singleShot(0, self.editor._commit_unless_kept_open)


class ShoulderButton(QToolButton):
    """A small trash button on the shoulder (top right corner) of a box: a typewriter
    note, or a redaction mark. It opens a one-item menu rather than acting at once,
    so a stray click can't remove anything."""
    SIZE = 18

    def __init__(self, parent, color, label, tip, on_remove, extra=()):
        """`extra` adds (icon name, text, slot) items above the remove item: an exhibit
        label's button offers "Edit label…" as well."""
        super().__init__(parent)
        self.setCursor(Qt.ArrowCursor)
        self.setToolTip(tip)
        self.setIcon(lucide("trash-2", QColor("white")))
        self.setIconSize(QSize(NOTE_MENU_ICON, NOTE_MENU_ICON))
        self.setPopupMode(QToolButton.InstantPopup)
        self.set_color(color)
        menu = QMenu(self)
        text_color = QColor(self.palette().color(self.foregroundRole()))
        for icon, text, slot in extra:
            menu.addAction(lucide(icon, text_color), text, slot)
        if extra:
            menu.addSeparator()
        menu.addAction(lucide("trash-2", text_color), label, on_remove)
        self.setMenu(menu)

    def set_color(self, color):
        c = QColor(color)
        self.setStyleSheet(f"QToolButton{{background:{c.name()};border:none;border-radius:4px;padding:0;}}"
                           f"QToolButton:hover,QToolButton:pressed,QToolButton:focus{{background:{c.darker(135).name()};}}"
                           "QToolButton::menu-indicator{image:none;width:0;}")

    def place_beside(self, rect):
        """Just outside the top right corner of rect (a box on the canvas)."""
        self.setGeometry(round(rect.right()) + 3, round(rect.top()), self.SIZE, self.SIZE)
        self.raise_()


class NoteMenuButton(ShoulderButton):
    """The shoulder button of a typewriter box: Delete note. Like the handle, it
    takes click focus and keeps the note open."""

    def __init__(self, editor, color, on_remove):
        super().__init__(editor.parentWidget(), color, "Delete note", "Delete this note", lambda: on_remove(editor))
        self.editor = editor
        self.setFocusPolicy(Qt.ClickFocus)
        self.setProperty("keepsTypewriterOpen", True)

    def follow(self):
        g = self.editor.geometry()
        self.setGeometry(g.right() + 3, g.top(), self.SIZE, self.SIZE)
        self.raise_()

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        if e.reason() not in (Qt.ActiveWindowFocusReason, Qt.PopupFocusReason):
            QTimer.singleShot(0, self.editor._commit_unless_kept_open)


class PageCanvas(QWidget):
    def __init__(self, view):
        super().__init__()
        self.view = view
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)

    def paintEvent(self, e):
        self.view.paint(QPainter(self), e.rect())

    def mousePressEvent(self, e):
        self.view.mouse_press(e)

    def mouseMoveEvent(self, e):
        self.view.mouse_move(e)

    def mouseReleaseEvent(self, e):
        self.view.mouse_release(e)

    def mouseDoubleClickEvent(self, e):
        self.view.mouse_double(e)

    def leaveEvent(self, e):
        self.view.hover_marks(None)

    def contextMenuEvent(self, e):
        self.view.context_menu(e)

    def keyPressEvent(self, e):
        if not self.view.key_press(e):
            super().keyPressEvent(e)

    def keyReleaseEvent(self, e):
        if not self.view.key_release(e):
            super().keyReleaseEvent(e)

    def focusOutEvent(self, e):
        # The release of a held Space goes to whatever has the focus by then, so the borrowed
        # hand would stay until Space was pressed again.
        if self.view._space_pan:
            self.view._space_pan = False
            self.view._update_cursor(self.mapFromGlobal(QCursor.pos()))
        super().focusOutEvent(e)


class PageView(QScrollArea):
    current_page_changed = Signal(int)
    zoom_changed = Signal(float)
    status = Signal(str)
    pages_dropped = Signal(bytes, int)   # pdf bytes, insert-before index
    files_dropped = Signal(list)
    label_placed = Signal(dict)          # an exhibit label was put on the page, with these settings
    mode_requested = Signal(str)         # the view wants the window to switch tool (Esc while placing a label)

    def __init__(self, pdoc, parent=None):
        super().__init__(parent)
        self._hover_mark = None       # (page, xref, canvas rect) of the redaction mark under the mouse
        self.mark_button = None       # its shoulder button (Remove mark), made when first needed
        self.label_button = None      # the same for an exhibit label (Edit label…, Delete label)
        self.label_params = None      # settings of the exhibit label being placed, while in "label" mode
        self._ghost = None            # (page, QRectF in canvas coords) of the label following the cursor
        self._ghost_pm = None         # (cache key, QPixmap) of the ghost, redrawn when settings or zoom change
        self.pdoc = pdoc
        self.canvas = PageCanvas(self)
        self.setWidget(self.canvas)
        self.setWidgetResizable(False)
        self.setBackgroundRole(self.backgroundRole())
        self.setFrameShape(QFrame.NoFrame)
        self.colors = Colors()
        self.apply_colors(self.colors)
        self.setAcceptDrops(True)

        self.zoom = 1.0
        self._wheel_zoom = 0      # Ctrl+wheel movement not yet amounting to a whole zoom step
        self.fit = "width"            # "width", "page" or None
        self.mode = "select"
        self.font_size = 12.0
        self.hl_color = HIGHLIGHT_COLORS["Yellow"]
        self.redact_by = "text"       # redact mode: "text" (select it) or "area" (draw a box)
        self.page_rects = []          # QRect per page in canvas coords
        self._sizes = []              # (w, h) per page in points, as last laid out
        self._pages_width = 0         # the width the pages need at this zoom, margins included
        self._cache = OrderedDict()   # (key, zoom, dpr) -> QPixmap
        self._newest = {}             # page key -> the key in _cache of that page as last drawn
        self._heading = 1             # the way the document was last scrolled: 1 down, -1 up
        self._scrolled_to = 0
        self._chars = {}              # pdoc.key(i) -> chars
        self._current = 0

        self.sel = None               # (page, lo, hi) text selection
        self.sel_annot = None         # (page, xref) selected annotation
        self.find_hits = []           # [(page, [fitz.Rect, one per line])], in page order
        self.find_index = -1
        self._find_pattern = None     # the search still in progress, if any (see find_more)
        self._find_pages = []         # pages it has yet to look at
        self._press = None            # state for drags
        self._space_pan = False       # Space is held: the mouse drags the page about, whatever the tool
        self._rubber = None           # (page, QRectF in canvas coords)
        self._move_offset = None
        self.editor = None            # open TypewriterEditor, if any

        pdoc.structure_changed.connect(self._structure_changed)
        pdoc.pages_changed.connect(self._pages_changed)
        pdoc._settlers.append(self.finish_editing)
        self.verticalScrollBar().valueChanged.connect(self._scrolled)
        self.relayout()

    def apply_colors(self, colors):
        self.colors = colors
        for b in (self.mark_button, self.label_button):
            if b:
                b.set_color(colors.accent)
        pal = self.viewport().palette()
        pal.setColor(self.viewport().backgroundRole(), colors.pages)
        self.viewport().setPalette(pal)
        self.viewport().setAutoFillBackground(True)
        self.canvas.update()

    def _cancel_drag(self):
        """Forget a drag in progress (but not a pan, which changes nothing): what was being
        dragged, or the page it was on, may be gone before the button is let go."""
        if self._press and self._press[0] != "pan":
            self._press = None
        self._rubber = self._move_offset = None

    # --- layout -------------------------------------------------------------
    def _structure_changed(self):
        self._cancel_drag()
        self.sel = self.sel_annot = None
        self.hover_marks(None)
        self.find_hits = []
        self.find_index = -1
        self._find_pattern = None
        self._find_pages = []
        self._chars.clear()
        self.relayout()
        self.canvas.update()

    def _pages_changed(self, pages):
        if self.sel and self.sel[0] in pages:
            self.sel = None
        # Only a rotation changes page size; skip re-measuring every page otherwise.
        if any(i >= len(self._sizes) or self.page_size(i) != self._sizes[i] for i in pages):
            self.relayout()
        self.canvas.update()

    def page_size(self, i):
        r = self.pdoc.doc[i].rect
        return r.width, r.height

    def compute_fit_zoom(self, sizes=None):
        """The zoom for the fit in use. It is worked out from the room there is without scroll
        bars, less the bars that zoom turns out to need, and not from whether they show now:
        near the height of the window, showing the bar would shrink the page until the bar
        wasn't needed, and hiding it enlarge the page until it was, without end."""
        if not self.pdoc.page_count or not self.fit:
            return self.zoom
        if sizes is None:
            sizes = [self.page_size(i) for i in range(self.pdoc.page_count)]
        room = self.maximumViewportSize()
        w, h = (max(w for w, _ in sizes[:50]), None) if self.fit == "width" else sizes[min(self._current, len(sizes) - 1)]
        widest = max(w for w, _ in sizes)
        down = across = False             # the bars needed; once one is, it stays counted, so this ends
        while True:
            z = (room.width() - down * self.verticalScrollBar().sizeHint().width() - 2 * MARGIN) / w
            if h:
                z = min(z, (room.height() - across * self.horizontalScrollBar().sizeHint().height() - 2 * MARGIN) / h)
            z = max(0.05, z)
            needs = (down or MARGIN + sum(round(ph * z) + MARGIN for _, ph in sizes) > room.height(),
                     across or int(widest * z) + 2 * MARGIN > room.width())
            if needs == (down, across):
                return z
            down, across = needs

    def relayout(self, keep_page=None):
        if self.pdoc.doc.is_closed:       # the tab has been closed and is waiting to be deleted
            return
        self.hover_marks(None)            # its mark moves; it comes back with the mouse
        self._ghost = None                # so does the ghost label, on the next mouse move
        keep = self._current if keep_page is None else keep_page
        frac = self._scroll_fraction()
        sizes = self._sizes = [self.page_size(i) for i in range(self.pdoc.page_count)]
        if self.fit:
            self.zoom = self.compute_fit_zoom(sizes)
        maxw = max((w for w, _ in sizes), default=0) * self.zoom
        self._pages_width = int(maxw) + 2 * MARGIN
        width = max(self.viewport().width(), self._pages_width)
        y, rects = MARGIN, []
        for w, h in sizes:
            pw, ph = round(w * self.zoom), round(h * self.zoom)
            rects.append(QRect((width - pw) // 2, y, pw, ph))
            y += ph + MARGIN
        self.page_rects = rects
        self.canvas.resize(width, max(y, self.viewport().height()))
        if rects:
            keep = min(keep, len(rects) - 1)
            self.verticalScrollBar().setValue(rects[keep].top() - MARGIN + int(frac * rects[keep].height()))
        if self._current > max(0, len(rects) - 1):      # the last page was deleted while it was the current one
            self._current = max(0, len(rects) - 1)
            self.current_page_changed.emit(self._current)
        ed = self.editor
        if ed is not None and ed.page_index < len(rects):
            # A note being typed stays on its spot of the page through a zoom or a new layout.
            r = rects[ed.page_index]
            ed.page_rect, ed.zoom = QRectF(r), self.zoom
            ed.anchor = QPointF(r.left() + ed.vis_pt.x * self.zoom, r.top() + ed.vis_pt.y * self.zoom)
            ed.set_font_px(ed.font_size * self.zoom)
            ed.place()
        self.zoom_changed.emit(self.zoom)

    def _scroll_fraction(self):
        if not self.page_rects or self._current >= len(self.page_rects):
            return 0.0
        r = self.page_rects[self._current]
        return max(0.0, (self.verticalScrollBar().value() + MARGIN - r.top()) / max(1, r.height()))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        # Also when the window has narrowed (the page panel opening, say) and the canvas is
        # left wider than it need be: the pages would sit off-centre above a needless scroll bar.
        if self.fit or self.canvas.width() != max(self.viewport().width(), self._pages_width):
            self.relayout()

    def set_zoom(self, zoom=None, fit=None, anchor=None):
        """Zoom to a factor or a fit. The spot on the page under `anchor` (a position in the
        viewport: the mouse, for the wheel) stays under it; with none given, what is at the
        middle of the viewport stays in the middle, so zooming doesn't drift to a corner."""
        vp = self.viewport()
        anchor = QPointF(anchor) if anchor is not None else QPointF(vp.width() / 2, vp.height() / 2)
        held = self._spot_at(anchor)
        self.fit = fit
        if zoom is not None:
            self.zoom = max(0.1, min(zoom, 8.0))
        self.relayout()
        if held:
            i, fx, fy = held
            r = self.page_rects[i]
            self.horizontalScrollBar().setValue(round(r.left() + fx * r.width() - anchor.x()))
            self.verticalScrollBar().setValue(round(r.top() + fy * r.height() - anchor.y()))
        self.canvas.update()

    def _spot_at(self, pos):
        """The spot under a viewport position, as (page, x, y) with x and y fractions of that
        page's width and height: the same spot whatever the zoom. Between or beside pages,
        it is measured from the nearest page. None when there are no pages."""
        if not self.page_rects:
            return None
        x = pos.x() + self.horizontalScrollBar().value()
        y = pos.y() + self.verticalScrollBar().value()
        i = min(range(len(self.page_rects)),
                key=lambda k: max(self.page_rects[k].top() - y, y - self.page_rects[k].bottom(), 0))
        r = self.page_rects[i]
        return i, (x - r.left()) / max(1, r.width()), (y - r.top()) / max(1, r.height())

    def step_zoom(self, steps, anchor=None):
        """Zoom in (steps > 0) or out by that many of ZOOM_LEVELS, about `anchor` (see set_zoom)."""
        z = self.zoom
        if steps < 0 and z <= ZOOM_LEVELS[0]:      # a fit smaller than the smallest step: out is no further
            return
        for _ in range(abs(steps)):
            if steps > 0:
                z = next((lv for lv in ZOOM_LEVELS if lv > z * 1.01), ZOOM_LEVELS[-1])
            else:
                z = next((lv for lv in reversed(ZOOM_LEVELS) if lv < z * 0.99), ZOOM_LEVELS[0])
        self.set_zoom(z, anchor=anchor)

    def wheelEvent(self, e):
        if e.modifiers() & Qt.ControlModifier:
            # One step per standard notch (120 units). Touchpads and smooth wheels send smaller amounts,
            # which add up until they make a whole notch.
            dy = e.angleDelta().y()
            if (dy > 0) != (self._wheel_zoom > 0):
                self._wheel_zoom = 0      # changing direction starts afresh
            self._wheel_zoom += dy
            steps = int(self._wheel_zoom / 120)
            if steps:
                self._wheel_zoom -= steps * 120
                self.step_zoom(steps, anchor=e.position())     # about the mouse, as in a browser or a map
            e.accept()
            return
        super().wheelEvent(e)

    # --- navigation ---------------------------------------------------------
    def _scrolled(self, value):
        if value != self._scrolled_to:
            self._heading = 1 if value > self._scrolled_to else -1
            self._scrolled_to = value
        mid = value + self.viewport().height() // 3
        for i, r in enumerate(self.page_rects):
            if r.bottom() + MARGIN >= mid:
                if i != self._current:
                    self._current = i
                    self.current_page_changed.emit(i)
                break

    @property
    def current_page(self):
        return self._current

    def go_to_page(self, i, y_pts=None):
        if not self.page_rects:
            return
        i = max(0, min(i, len(self.page_rects) - 1))
        top = self.page_rects[i].top() - MARGIN
        if y_pts is not None:
            top = self.page_rects[i].top() + int(y_pts * self.zoom) - self.viewport().height() // 3
        self.verticalScrollBar().setValue(top)
        self._current = i
        self.current_page_changed.emit(i)

    def go_to_end(self, bottom=True):
        """Scroll to the very bottom of the document (or, with bottom=False, the very top)."""
        if not self.page_rects:
            return
        bar = self.verticalScrollBar()
        bar.setValue(bar.maximum() if bottom else bar.minimum())
        i = len(self.page_rects) - 1 if bottom else 0
        if i != self._current:        # a short last page may not be the one the scroll position alone gives
            self._current = i
            self.current_page_changed.emit(i)

    # --- coordinates --------------------------------------------------------
    def page_at(self, pos, slack=0):
        for i, r in enumerate(self.page_rects):
            if r.adjusted(-slack, -slack, slack, slack).contains(pos):
                return i
        return None

    def to_pdf(self, i, pos):
        """Canvas position -> unrotated PDF point on page i."""
        r = self.page_rects[i]
        vis = fitz.Point((pos.x() - r.left()) / self.zoom, (pos.y() - r.top()) / self.zoom)
        return vis * ~turn_matrix(self.pdoc.doc[i])

    def to_vis(self, i, pos):
        r = self.page_rects[i]
        return fitz.Point((pos.x() - r.left()) / self.zoom, (pos.y() - r.top()) / self.zoom)

    def to_canvas(self, i, rect):
        """Unrotated PDF rect on page i -> QRectF in canvas coords."""
        vr = fitz.Rect(rect) * turn_matrix(self.pdoc.doc[i])
        r = self.page_rects[i]
        return QRectF(r.left() + vr.x0 * self.zoom, r.top() + vr.y0 * self.zoom,
                      vr.width * self.zoom, vr.height * self.zoom)

    def chars(self, i):
        k = self.pdoc.key(i)
        if k not in self._chars:
            if renderer.service().given_up(self.pdoc, k):       # a page MuPDF never finishes: reading its text
                return []                                       # here would hang the window as drawing it would
            self._chars[k] = page_chars(self.pdoc.doc[i])
        return self._chars[k]

    # --- painting -----------------------------------------------------------
    def _render_key(self, i):
        return (self.pdoc.key(i), round(self.zoom, 4), self.devicePixelRatioF())

    def _scale(self, i):
        """The scale page i is drawn at: the zoom, in device pixels, unless that would make
        a picture larger than MAX_PIXELS (MuPDF refuses very large ones, and they take
        memory by the gigabyte)."""
        w, h = self.page_size(i)
        scale = self.zoom * self.devicePixelRatioF()
        area = w * h * scale * scale
        return scale * (MAX_PIXELS / area) ** 0.5 if area > MAX_PIXELS else scale

    def _keep(self, k, pm):
        self._cache[k] = pm
        self._newest[k[0]] = k
        # Room for the pages in view twice over: with many small pages in view, a fixed
        # number would have each page drawn push out another that is still showing.
        seen = len(self._visible_pages())
        room, least = max(CACHE_PAGES, 2 * seen + 2 * AHEAD), seen + AHEAD + 1
        while len(self._cache) > room or (len(self._cache) > least and sum(
                c.width() * c.height() for c in self._cache.values()) > CACHE_PIXELS):
            old, _ = self._cache.popitem(last=False)
            if self._newest.get(old[0]) == old:
                del self._newest[old[0]]

    def render(self, i):
        """Page i as it is now, at this zoom, drawn here and now if it isn't in the cache."""
        k = self._render_key(i)
        pm = self._cache.get(k)
        if pm is None:
            scale = self._scale(i)
            try:
                claim_store(self.pdoc.doc)
                pix = self.pdoc.doc[i].get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                img = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()
                pm = QPixmap.fromImage(img)
                pm.setDevicePixelRatio(scale / self.zoom)
            except Exception:           # a page MuPDF can't draw is shown blank, not left to stop the painting
                pm = QPixmap(8, 8)
                pm.fill(Qt.white)
            self._keep(k, pm)
        else:
            self._cache.move_to_end(k)
        return pm

    def picture(self, i):
        """What to paint for page i without holding up the window: (pixmap, True) when the
        page is in the cache, or has to be drawn here (it was edited, or there are no
        helpers); else (stand-in, False) while a helper draws it (see renderer), the
        stand-in being the page as last drawn at another zoom, or None."""
        k = self._render_key(i)
        pm = self._cache.get(k)
        if pm is not None:
            self._cache.move_to_end(k)
            return pm, True
        if renderer.service().state(self.pdoc, k[0]) != "ready":
            return self.render(i), True
        return self._cache.get(self._newest.get(k[0])), False

    def _visible_pages(self):
        top = self.verticalScrollBar().value()
        bottom = top + self.viewport().height()
        return [i for i, r in enumerate(self.page_rects) if r.bottom() >= top and r.top() <= bottom]

    def _ask_for_pages(self):
        """Have the helpers draw the pages in view that aren't in the cache, then the next
        ones in the direction of scrolling, so those are ready before they are reached."""
        service = renderer.service()
        visible = self._visible_pages()
        requests = []
        if visible:
            after = list(range(visible[-1] + 1, min(visible[-1] + 1 + AHEAD, len(self.page_rects))))
            before = list(range(visible[0] - 1, max(visible[0] - 1 - AHEAD, -1), -1))
            further = after + before[:1] if self._heading >= 0 else before + after[:1]
            for i in visible + further:
                k = self._render_key(i)
                if k not in self._cache and service.state(self.pdoc, k[0]) == "ready":
                    scale = self._scale(i)
                    requests.append((k[0], scale, (k, scale / self.zoom)))
        service.want(self, self.pdoc, requests)

    def render_done(self, token, image):
        """A helper has drawn a page (image is None if it couldn't: paint looks again)."""
        k, ratio = token
        if image is not None:
            pm = QPixmap.fromImage(image)
            pm.setDevicePixelRatio(ratio)
            self._keep(k, pm)
        for i in self._visible_pages():
            if image is None or self.pdoc.key(i) == k[0]:
                self.canvas.update(self.page_rects[i])

    def paint(self, p, clip):
        p.fillRect(clip, self.colors.pages)
        p.setRenderHint(QPainter.Antialiasing)
        for i, r in enumerate(self.page_rects):
            if r.bottom() < clip.top() or r.top() > clip.bottom():
                continue
            draw_page_shadow(p, r, self.colors)
            pm, sharp = self.picture(i)
            if sharp and abs(pm.width() / pm.devicePixelRatio() - r.width()) <= 2:
                p.drawPixmap(r.topLeft(), pm)
            elif pm is not None:
                p.setRenderHint(QPainter.SmoothPixmapTransform)
                p.drawPixmap(r, pm)
            else:
                p.fillRect(r, Qt.white)
            self.paint_overlays(p, i)
        if self._rubber:
            p.setPen(QPen(REDACT_EDGE, 1, Qt.DashLine))
            p.setBrush(REDACT_WASH)
            p.drawRect(self._rubber[1])
        if self._ghost and self.label_params:
            # The exhibit label about to be placed, see-through, exactly as it will look.
            p.setOpacity(labels.GHOST_OPACITY)
            p.drawPixmap(self._ghost[1].topLeft(), self.ghost_pixmap())
            p.setOpacity(1.0)
        p.end()
        self._ask_for_pages()

    def paint_overlays(self, p, i):
        page = self.pdoc.doc[i]
        # Redaction marks: a light wash over MuPDF's faint outline (see core.mark_redaction).
        p.setPen(Qt.NoPen)
        p.setBrush(REDACT_WASH)
        for a in page.annots(types=[fitz.PDF_ANNOT_REDACT]):
            p.drawRect(self.to_canvas(i, unrotated(page, a.rect)))
        if self.sel and self.sel[0] == i:
            p.setPen(Qt.NoPen)
            p.setBrush(self.colors.accent_alpha(80))
            for r in line_rects(self.chars(i), self.sel[1], self.sel[2]):
                p.drawRect(self.to_canvas(i, r))
        for n, (pi, rects) in enumerate(self.find_hits):
            if pi == i:
                current = n == self.find_index        # the match you're on: deeper, with an outline
                p.setPen(QPen(FIND_OUTLINE, 1) if current else Qt.NoPen)
                p.setBrush(FIND_CURRENT if current else FIND_OTHER)
                for r in rects:
                    p.drawRect(self.to_canvas(i, r))
        if self.sel_annot and self.sel_annot[0] == i:
            annot = annot_of(page, self.sel_annot[1])
            if annot:
                rect = self.to_canvas(i, unrotated(page, annot.rect))
                if self._move_offset is not None:
                    rect.translate(self._move_offset)
                p.setPen(QPen(QColor("#3a7bd5"), 1.5, Qt.DashLine))
                p.setBrush(Qt.NoBrush)
                p.drawRect(rect.adjusted(-2, -2, 2, 2))

    # --- removing a redaction mark: a shoulder button, shown on hover --------------------
    def mark_at(self, pos):
        """The redaction mark under pos, or whose shoulder button is: (page, xref, canvas rect)."""
        i = self.page_at(pos, slack=ShoulderButton.SIZE + 3)     # the button stands just off the mark
        if i is None:
            return None
        hit = None
        page = self.pdoc.doc[i]           # its annotations are valid only while it lives
        for a in page.annots(types=[fitz.PDF_ANNOT_REDACT]):
            r = self.to_canvas(i, unrotated(page, a.rect))
            reach = r.united(QRectF(r.right(), r.top(), ShoulderButton.SIZE + 4, ShoulderButton.SIZE))
            if reach.contains(QPointF(pos)):
                hit = (i, a.xref, r)              # last one wins: topmost
        return hit

    def label_at(self, pos):
        """The exhibit label under pos, or whose shoulder button is: (page, xref, canvas rect)."""
        i = self.page_at(pos, slack=ShoulderButton.SIZE + 3)
        if i is None:
            return None
        hit = None
        page = self.pdoc.doc[i]
        for a in page.annots(types=[fitz.PDF_ANNOT_STAMP]):
            if not labels.is_label(a):
                continue
            r = self.to_canvas(i, unrotated(page, a.rect))
            reach = r.united(QRectF(r.right(), r.top(), ShoulderButton.SIZE + 4, ShoulderButton.SIZE))
            if reach.contains(QPointF(pos)):
                hit = (i, a.xref, r)
        return hit

    def hover_marks(self, pos):
        """Show the shoulder button of what is under the mouse: a redaction mark (while
        redacting), or an exhibit label (while selecting or placing labels). Or hide them."""
        for button in (self.mark_button, self.label_button):
            if button and button.menu().isVisible():
                return                            # its menu is open: keep the thing it belongs to
        hit = self.mark_at(pos) if self.mode == "redact" and pos is not None else None
        self._hover_mark = hit
        if hit is None:
            if self.mark_button:
                self.mark_button.hide()
        else:
            if self.mark_button is None:
                self.mark_button = ShoulderButton(self.canvas, self.colors.accent, "Remove mark",
                                                  "Remove this redaction mark", self._remove_hovered_mark)
                self.mark_button.setFocusPolicy(Qt.NoFocus)
            self.mark_button.place_beside(hit[2])
            self.mark_button.mark = hit[:2]       # the button keeps its mark, whatever the mouse does next
            self.mark_button.show()
        hit = self.label_at(pos) if self.mode in ("select", "label") and pos is not None else None
        if hit is None:
            if self.label_button:
                self.label_button.hide()
            return
        if self.label_button is None:
            self.label_button = ShoulderButton(
                self.canvas, self.colors.accent, "Delete label", "Edit or delete this exhibit label",
                lambda: self.delete_label(*self.label_button.label),
                extra=[("stamp", "Edit label…", lambda: self.edit_label(*self.label_button.label))])
            self.label_button.setFocusPolicy(Qt.NoFocus)
        self.label_button.place_beside(hit[2])
        self.label_button.label = hit[:2]
        self.label_button.show()

    def _remove_hovered_mark(self):
        self.remove_mark(*self.mark_button.mark)

    def remove_mark(self, i, xref):
        self.pdoc.checkpoint()
        page = self.pdoc.doc[i]
        a = annot_of(page, xref)
        if a:
            page.delete_annot(a)
        self._hover_mark = None
        if self.mark_button:
            self.mark_button.hide()           # its mark is gone (its menu may still be closing)
        self.pdoc.edited([i])
        self.status.emit("Removed the redaction mark.")

    # --- mouse --------------------------------------------------------------
    def annot_at(self, i, pt):
        # An Annot is only valid while its Page object lives, so hold on to
        # the page until the next hit test.
        page = self._hit_page = self.pdoc.doc[i]
        hit = None
        for a in page.annots():
            if not text_markup(a.type[0]) and (unrotated(page, a.rect) + (-2, -2, 2, 2)).contains(pt):
                hit = a  # last one wins: topmost
        return hit

    def mouse_press(self, e):
        pos = e.position().toPoint()
        if self.editor is not None:
            self.editor.commit()     # clicking the page finishes the note being typed
        self.canvas.setFocus()
        self._rubber = self._move_offset = None      # left by a drag whose release never came (a menu opened, say)
        if e.button() != Qt.LeftButton:
            return
        if self.panning():
            # The hand: the page follows the mouse. Screen coordinates, since the canvas
            # moves under the mouse as it scrolls.
            self._press = ("pan", None, e.globalPosition().toPoint(),
                           self.horizontalScrollBar().value(), self.verticalScrollBar().value())
            self.canvas.setCursor(Qt.ClosedHandCursor)
            return
        i = self.page_at(pos)
        self._press = None
        if i is None:
            self.clear_selection()
            return
        pt = self.to_pdf(i, pos)
        if self.mode == "typewriter":
            a = self.annot_at(i, pt)
            if a and a.type[0] == fitz.PDF_ANNOT_FREE_TEXT:
                self.edit_freetext(i, a)
            else:
                self.start_typewriter(i, self.to_vis(i, pos))
            return
        if self.mode == "redact" and self.redact_by == "area":
            self._press = ("rect", i, pos)
            self._rubber = (i, QRectF(pos, pos))
            return
        self.sel_annot = None
        if self.mode == "label":
            # Clicking a label already on the page picks it up to move it; anywhere else places the new one.
            a = self.annot_at(i, pt)
            if a and labels.is_label(a):
                self.sel_annot = (i, a.xref)
                self._press = ("move", i, pos)
                self.hover_marks(None)
                self.canvas.update()
            elif self.label_params:
                self.place_label(i, pos)
            return
        if self.mode == "select":
            a = self.annot_at(i, pt)
            if a and movable(a.type[0]):
                self.sel = None
                self.sel_annot = (i, a.xref)
                self._press = ("move", i, pos)
                self.hover_marks(None)            # the shoulder button comes back where the label lands
                self.canvas.update()
                return
            if a:
                # A click selects the annotation (so Delete removes it); a drag still selects the text.
                self.sel_annot = (i, a.xref)
        chars = self.chars(i)
        idx = nearest_char(chars, pt, max_dist=None if self.mode == "select" else 30)
        if self.mode in ("highlight", "redact") and idx is None:
            # No text near the click (e.g. a scan): highlight, or redact, a rectangle instead.
            self._press = ("hlrect" if self.mode == "highlight" else "rect", i, pos)
            self._rubber = (i, QRectF(pos, pos))
            return
        self._press = ("text", i, pos, idx)
        self.sel = None
        self.canvas.update()

    def mouse_move(self, e):
        pos = e.position().toPoint()
        if not self._press or not (e.buttons() & Qt.LeftButton):
            if self._press or self._rubber:       # let go where the page didn't see it: the drag is off
                self._press = self._rubber = self._move_offset = None
                self.canvas.update()
            self._update_cursor(pos)
            if self.mode == "label":
                self.move_ghost(pos)
            return
        kind, i = self._press[0], self._press[1]
        start = self._press[2]
        if kind == "pan":
            moved = e.globalPosition().toPoint() - start
            self.horizontalScrollBar().setValue(self._press[3] - moved.x())
            self.verticalScrollBar().setValue(self._press[4] - moved.y())
            return
        if kind in ("rect", "hlrect"):
            self._rubber = (i, QRectF(start, pos).normalized() & QRectF(self.page_rects[i]))
        elif kind == "move":
            self._move_offset = QPointF(pos - start)
        elif kind == "word":
            chars = self.chars(i)
            end = nearest_char(chars, self.to_pdf(i, pos))
            if end is not None:
                lo, hi = self._press[3], self._press[4]     # the double-clicked word stays selected
                self.sel = (i, min(lo, end), max(hi, end))
        elif kind == "text":
            if (pos - start).manhattanLength() < 3 or self._press[3] is None:
                return
            chars = self.chars(i)
            end = nearest_char(chars, self.to_pdf(i, pos))
            if end is not None:
                a = self._press[3]
                self.sel = (i, min(a, end), max(a, end))
                self.sel_annot = None
        self.canvas.update()

    def mouse_release(self, e):
        if e.button() != Qt.LeftButton or not self._press:
            return
        kind, i = self._press[0], self._press[1]
        self._press = None
        if kind == "pan":
            self._update_cursor(e.position().toPoint())
            return
        if kind in ("rect", "hlrect"):
            rect = self._rubber[1] if self._rubber else QRectF()
            self._rubber = None
            if rect.width() > 3 and rect.height() > 3:
                pr = self.page_rects[i]
                vis = fitz.Rect((rect.left() - pr.left()) / self.zoom, (rect.top() - pr.top()) / self.zoom,
                                (rect.right() - pr.left()) / self.zoom, (rect.bottom() - pr.top()) / self.zoom)
                pdf_rect = vis * ~turn_matrix(self.pdoc.doc[i])
                if kind == "rect":
                    self.add_redaction(i, [pdf_rect])
                elif self.hl_color is None:
                    self.erase_highlights(i, [pdf_rect])
                else:
                    self.add_highlight(i, [pdf_rect])
            elif kind == "hlrect" and self.hl_color is None:
                self.erase_highlights(i, [self._point_rect(i, rect.center())])
            self.canvas.update()
        elif kind == "move":
            off = self._move_offset
            self._move_offset = None
            if off is not None and (abs(off.x()) > 1 or abs(off.y()) > 1):
                self.move_annot(i, off)
            self.canvas.update()
            self.hover_marks(e.position().toPoint())
        elif kind == "word":
            if self.mode == "highlight" and self.sel:
                self.highlight_selection()
            elif self.mode == "redact" and self.sel:
                self.redact_selection()
            self.canvas.update()
        elif kind == "text":
            if self.mode == "highlight" and self.hl_color is None:
                # Eraser: remove highlights under the dragged text, or under a click.
                if self.sel:
                    _, lo, hi = self.sel
                    rects = line_rects(self.chars(i), lo, hi)
                else:
                    rects = [self._point_rect(i, e.position())]
                self.sel = None
                self.erase_highlights(i, rects)
            elif self.mode == "highlight" and self.sel:
                self.highlight_selection()
            elif self.mode == "redact" and self.sel:
                self.redact_selection()          # text redaction: just the selected characters, line by line
            elif not self.sel:
                self.canvas.update()

    def mouse_double(self, e):
        if self.editor is not None:
            self.editor.setFocus()                # the first click opened this note: go on typing in it
            return
        pos = e.position().toPoint()
        i = self.page_at(pos)
        if i is None or self.panning():
            return                                # the hand only moves the page, so it opens nothing
        pt = self.to_pdf(i, pos)
        a = self.annot_at(i, pt)
        if a and a.type[0] == fitz.PDF_ANNOT_FREE_TEXT:
            self.edit_freetext(i, a)
            return
        if a and labels.is_label(a) and self.mode in ("select", "label"):
            self._press = None                    # the second click's press began a move; it ends here
            self.edit_label(i, a.xref)
            return
        if (self.mode == "select" or (self.mode == "highlight" and self.hl_color is not None)
                or (self.mode == "redact" and self.redact_by == "text")):
            # Double-click selects a word; dragging on from there extends it a character at a time.
            chars = self.chars(i)
            idx = nearest_char(chars, pt, max_dist=2)
            if idx is None:
                return
            lo, hi = word_bounds(chars, idx)
            self.sel = (i, lo, hi)
            self.sel_annot = None
            self._press = ("word", i, pos, lo, hi)
            self.canvas.update()

    def panning(self):
        """Whether a press drags the page about: the Move tool, or Space held with any tool."""
        return self.mode == "hand" or self._space_pan

    def _update_cursor(self, pos):
        if self.panning():
            self.hover_marks(None)
            self.canvas.setCursor(Qt.ClosedHandCursor if self._press and self._press[0] == "pan"
                                  else Qt.OpenHandCursor)
            return
        cursors = {"select": Qt.IBeamCursor, "highlight": Qt.IBeamCursor,
                   "typewriter": Qt.IBeamCursor, "redact": Qt.CrossCursor, "label": Qt.CrossCursor}
        i = self.page_at(pos)
        cur = cursors[self.mode] if i is not None else Qt.ArrowCursor
        if i is not None and self.mode == "redact" and self.redact_by == "text":
            cur = Qt.IBeamCursor
        self.hover_marks(pos)
        if i is not None and self.mode == "select" and self.annot_at(i, self.to_pdf(i, pos)):
            cur = Qt.SizeAllCursor
        if i is not None and self.mode == "label":
            a = self.annot_at(i, self.to_pdf(i, pos))
            if a and labels.is_label(a):
                cur = Qt.SizeAllCursor
        self.canvas.setCursor(cur)

    def key_press(self, e):
        if e.key() == Qt.Key_Space and not (e.modifiers() & ~Qt.KeypadModifier):
            # Holding Space borrows the hand, as in Acrobat; letting go gives the tool back.
            if not e.isAutoRepeat() and not self._space_pan:
                self._space_pan = True
                self._update_cursor(self.canvas.mapFromGlobal(QCursor.pos()))
            return True
        if e.key() in (Qt.Key_Delete, Qt.Key_Backspace) and self.sel_annot:
            self.delete_selected_annot()
            return True
        if e.key() == Qt.Key_Escape:
            if self.mode == "label":
                self.mode_requested.emit("select")    # stop placing the label
                return True
            self.clear_selection()
            return True
        return False

    def key_release(self, e):
        if e.key() == Qt.Key_Space:
            if not e.isAutoRepeat():
                self._space_pan = False
                if not (self._press and self._press[0] == "pan"):   # a drag in progress finishes as a pan
                    self._update_cursor(self.canvas.mapFromGlobal(QCursor.pos()))
            return True
        return False

    def clear_selection(self):
        self._cancel_drag()
        self.sel = self.sel_annot = None
        self.canvas.update()

    def context_menu(self, e):
        i = self.page_at(e.pos())
        if i is not None and not self.sel:
            a = self.annot_at(i, self.to_pdf(i, e.pos()))
            if a:
                self.sel_annot = (i, a.xref)
                self.canvas.update()
        menu = QMenu(self)
        if self.sel:
            si, lo, hi = self.sel
            menu.addAction("Copy text", self.copy_text)
            menu.addAction("Highlight", self.highlight_selection)
            if self.highlights_touching(si, line_rects(self.chars(si), lo, hi)):
                menu.addAction("Remove highlights", lambda: self.erase_highlights(
                    si, line_rects(self.chars(si), lo, hi)))
            menu.addAction("Mark for redaction", self.redact_selection)
        if self.sel_annot:
            page = self.pdoc.doc[self.sel_annot[0]]      # the annotation lives only as long as the page
            annot = annot_of(page, self.sel_annot[1])
            if annot and labels.is_label(annot):
                si, xref = self.sel_annot
                menu.addAction("Edit label…", lambda: self.edit_label(si, xref))
                menu.addAction("Delete label", lambda: self.delete_label(si, xref))
            elif annot:
                menu.addAction("Delete annotation", self.delete_selected_annot)
        if not menu.isEmpty():
            menu.exec(e.globalPos())

    # --- drops: pages dragged in from a thumbnail pane --------------------------
    def dragEnterEvent(self, e):
        if e.mimeData().hasFormat(MIME_PAGES) or e.mimeData().hasUrls():
            e.setDropAction(Qt.CopyAction)
            e.accept()
        else:
            e.ignore()

    def dragMoveEvent(self, e):
        e.setDropAction(Qt.CopyAction)
        e.accept()

    def dropEvent(self, e):
        mime = e.mimeData()
        if mime.hasFormat(MIME_PAGES):
            pos = self.canvas.mapFrom(self, e.position().toPoint())
            i = self.page_at(pos, slack=MARGIN)
            if i is None and self.page_rects:
                # Beside a page is that page; above the first one is before it.
                i = min(range(len(self.page_rects)),
                        key=lambda k: max(self.page_rects[k].top() - pos.y(), pos.y() - self.page_rects[k].bottom(), 0))
                if pos.y() < self.page_rects[i].top() and i == 0:
                    i = -1
            at = self.pdoc.page_count if i is None else i + 1
            self.pages_dropped.emit(mime_pdf_bytes(mime), at)
        elif mime.hasUrls():
            self.files_dropped.emit([u.toLocalFile() for u in mime.urls() if u.isLocalFile()])
        e.setDropAction(Qt.CopyAction)
        e.accept()

    # --- text ---------------------------------------------------------------
    def selected_text(self):
        if not self.sel:
            return ""
        i, lo, hi = self.sel
        return chars_text(self.chars(i), lo, hi)

    def copy_text(self):
        text = self.selected_text()
        if text:
            QGuiApplication.clipboard().setText(text)
            self.status.emit(f"Copied {len(text)} characters.")
        return bool(text)

    def select_all_on_page(self):
        i = self._current
        if i >= self.pdoc.page_count:
            return
        chars = self.chars(i)
        if chars:
            self.sel = (i, 0, len(chars) - 1)
            self.canvas.update()

    # --- annotations --------------------------------------------------------
    def add_highlight(self, i, rects, replace=()):
        """Highlight rects on page i in the current colour, in place of the highlights
        whose xrefs are in `replace`."""
        self.pdoc.checkpoint()
        page = self.pdoc.doc[i]
        for x in replace:
            old = annot_of(page, x)
            if old:
                page.delete_annot(old)
        a = page.add_highlight_annot(quads=[fitz.Rect(r).quad for r in rects])
        a.set_colors(stroke=self.hl_color or HIGHLIGHT_COLORS["Yellow"])
        a.update()
        self.pdoc.edited([i])

    def _point_rect(self, i, canvas_pos):
        """A tiny PDF rect around a clicked point, for hit-testing highlights."""
        pt = self.to_pdf(i, QPointF(canvas_pos).toPoint())
        return fitz.Rect(pt.x - 1, pt.y - 1, pt.x + 1, pt.y + 1)

    def highlights_touching(self, i, rects):
        """xrefs of highlight annotations on page i whose marked areas touch any of rects."""
        page = self._hit_page = self.pdoc.doc[i]
        hits = []
        def touches(q, r, sideways):
            # A line's rect is as tall as the font's box, which reaches into the lines above
            # and below: sharing that sliver is not touching. (A click is a point: inside or not.)
            # On text running up or down the page, the lines are side by side instead.
            if r.width < 1 and r.height < 1:
                return q.contains(r.tl)
            both = fitz.Rect(q) & fitz.Rect(r)
            return not both.is_empty and (both.width > 0.5 * min(q.width, r.width) if sideways
                                          else both.height > 0.5 * min(q.height, r.height))
        rects = [(r, self._sideways(i, r)) for r in rects]
        for a in page.annots(types=[fitz.PDF_ANNOT_HIGHLIGHT]):
            if any(touches(q, r, side) for q in highlight_rects(page, a) for r, side in rects):
                hits.append(a.xref)
        return hits

    def _sideways(self, i, rect):
        """Whether the text at the middle of rect on page i runs up or down the page."""
        chars, mid = self.chars(i), (fitz.Rect(rect).tl + fitz.Rect(rect).br) / 2
        line = next((line for r, _, line in chars if r.contains(mid)), None)
        boxes = [r for r, _, n in chars if n == line and not r.is_empty] if line is not None else []
        return len(boxes) > 1 and (max(r.y1 for r in boxes) - min(r.y0 for r in boxes)
                                   > max(r.x1 for r in boxes) - min(r.x0 for r in boxes))

    def highlights_within(self, i, rects):
        """xrefs of highlights on page i lying wholly inside rects. Highlighting the same
        text again replaces them, so choosing a new colour recolours rather than stacks."""
        page = self._hit_page = self.pdoc.doc[i]
        grown = [fitz.Rect(r) + (-2, -2, 2, 2) for r in rects]
        return [a.xref for a in page.annots(types=[fitz.PDF_ANNOT_HIGHLIGHT])
                if all(any(g.contains(q) for g in grown) for q in highlight_rects(page, a))]

    def erase_highlights(self, i, rects):
        xrefs = self.highlights_touching(i, rects)
        if not xrefs:
            self.canvas.update()
            return
        self.pdoc.checkpoint()
        page = self.pdoc.doc[i]
        for x in xrefs:
            a = annot_of(page, x)
            if a:
                page.delete_annot(a)
        self.pdoc.edited([i])
        self.status.emit(f"Removed {len(xrefs)} highlight(s).")

    def highlight_selection(self):
        if not self.sel:
            return
        i, lo, hi = self.sel
        rects = line_rects(self.chars(i), lo, hi)
        self.sel = None
        if rects:
            self.add_highlight(i, rects, replace=self.highlights_within(i, rects))

    def highlighter_on_selection(self):
        """What the Highlight button does to text that is already selected: highlight it in
        the current colour, or, with Clear chosen, remove the highlights under it. False if
        nothing is selected."""
        if not self.sel:
            return False
        if self.hl_color is None:
            i, lo, hi = self.sel
            self.sel = None
            self.erase_highlights(i, line_rects(self.chars(i), lo, hi))
        else:
            self.highlight_selection()
        self.canvas.update()
        return True

    def add_redaction(self, i, rects):
        self.pdoc.checkpoint()
        page = self.pdoc.doc[i]
        for r in rects:
            mark_redaction(page, r)
        self.pdoc.edited([i])
        self.status.emit("Marked for redaction. Save Redacted Copy removes it, in a copy; the original stays as it is.")

    def redact_selection(self):
        if not self.sel:
            return
        i, lo, hi = self.sel
        rects = line_rects(self.chars(i), lo, hi)
        self.sel = None
        if rects:
            self.add_redaction(i, rects)

    def delete_selected_annot(self):
        if not self.sel_annot:
            return
        i, xref = self.sel_annot
        self._cancel_drag()
        self.sel_annot = None
        self.pdoc.checkpoint()
        page = self.pdoc.doc[i]
        annot = annot_of(page, xref)
        if annot:
            page.delete_annot(annot)
        self.pdoc.edited([i])

    def move_annot(self, i, offset):
        if self.sel_annot is None:
            return
        _, xref = self.sel_annot
        self.pdoc.checkpoint()
        page = self.pdoc.doc[i]
        annot = annot_of(page, xref)
        if not annot:
            return
        vis = annot.rect * page.rotation_matrix
        vis = vis + (offset.x() / self.zoom, offset.y() / self.zoom, offset.x() / self.zoom, offset.y() / self.zoom)
        # Kept on the page: dropped past its edge (or on another page) it would be out of sight for good.
        kept = labels.clamp(vis, fitz.Rect(0, 0, page.rect.width, page.rect.height))
        if labels.is_label(annot):
            # Moved without the annotation API, which would redraw it (see labels).
            labels.set_label_rect(page, xref, kept)
        elif annot.type[0] in (fitz.PDF_ANNOT_SQUARE, fitz.PDF_ANNOT_FREE_TEXT) and len(file_numbers(self.pdoc.doc, xref, "Rect")) == 4:
            # Its /Rect alone is shifted, and its drawing goes with it. The annotation API
            # would draw it afresh: a bordered box from another program then grows by the
            # width of its border at every move, and another program's note loses its look.
            shift = fitz.Point(kept.x0 - (vis.x0 - offset.x() / self.zoom), kept.y0 - (vis.y0 - offset.y() / self.zoom))
            back = ~file_matrix(page)
            by = shift * fitz.Matrix(back.a, back.b, back.c, back.d, 0, 0)
            for key in ("Rect", "CL"):            # /CL: the line from a callout to what it points at (/RD is relative)
                v = file_numbers(self.pdoc.doc, xref, key)
                if v:
                    self.pdoc.doc.xref_set_key(xref, key, "[" + " ".join(
                        f"{n + (by.y if k % 2 else by.x):g}" for k, n in enumerate(v)) + "]")
        else:
            annot.set_rect(kept * page.derotation_matrix)
            if annot.type[0] == fitz.PDF_ANNOT_REDACT:
                annot.update(cross_out=False)       # as it was made (see mark_redaction)
            else:
                annot.update()
        self.sel_annot = (i, xref)
        self.pdoc.edited([i])

    # --- exhibit labels -------------------------------------------------------------
    def set_label_params(self, params):
        """Settings of the label to place (while in "label" mode), or None when not placing."""
        self.label_params = params
        if params is None and self._ghost:
            self.canvas.update(self._ghost[1].toAlignedRect())
            self._ghost = None
        self.canvas.update()

    def ghost_pixmap(self):
        dpr = self.devicePixelRatioF()
        key = (json.dumps(self.label_params, sort_keys=True), round(self.zoom, 4), dpr)
        if not self._ghost_pm or self._ghost_pm[0] != key:
            self._ghost_pm = (key, labels.label_pixmap(self.label_params, self.zoom, dpr))
        return self._ghost_pm[1]

    def move_ghost(self, pos):
        """Keep the ghost label centred under the mouse, wholly on the page it is over."""
        old = self._ghost
        i = self.page_at(pos)
        if i is None or not self.label_params:
            self._ghost = None
        else:
            page = self.pdoc.doc[i]
            vis = labels.label_rect_at(page, self.to_vis(i, pos), self.label_params)
            pr = self.page_rects[i]
            self._ghost = (i, QRectF(pr.left() + vis.x0 * self.zoom, pr.top() + vis.y0 * self.zoom,
                                     vis.width * self.zoom, vis.height * self.zoom))
        for g in (old, self._ghost):
            if g:
                self.canvas.update(g[1].toAlignedRect().adjusted(-1, -1, 1, 1))

    def place_label(self, i, pos):
        """Put the label being placed on page i, centred on the click (kept on the page)."""
        params = self.label_params
        self.pdoc.checkpoint()
        page = self.pdoc.doc[i]
        vis = labels.label_rect_at(page, self.to_vis(i, pos), params)
        xref = labels.add_label(page, vis, params)
        self.sel_annot = (i, xref)
        self.pdoc.edited([i])
        self.label_placed.emit(params)

    def edit_label(self, i, xref):
        """Change a label's caption, number, colour or size through the dialog."""
        if i >= self.pdoc.page_count:
            return
        params = labels.label_params(self.pdoc.doc, xref)
        if params is None:
            return
        self.hover_marks(None)
        dlg = labels.LabelDialog(self.window(), params, editing=True)
        if not dlg.exec() or dlg.params() == params:
            return
        self.pdoc.checkpoint()
        page = self.pdoc.doc[i]
        labels.update_label(page, xref, dlg.params())
        self.sel_annot = (i, xref)
        self.pdoc.edited([i])
        self.status.emit("Label changed.")

    def delete_label(self, i, xref):
        if self.label_button:
            self.label_button.hide()
        self.sel_annot = (i, xref)
        self.delete_selected_annot()
        self.status.emit("Label deleted. Undo (Ctrl+Z) brings it back.")

    # --- typewriter ---------------------------------------------------------
    def start_typewriter(self, i, vis_pt, text="", font_size=None, replace_xref=None, restore_flags=None):
        fs = font_size or self.font_size
        r = self.page_rects[i]
        anchor = QPointF(r.left() + vis_pt.x * self.zoom, r.top() + vis_pt.y * self.zoom)
        ed = self.editor = TypewriterEditor(self.canvas, i, vis_pt, anchor, fs * self.zoom, text,
                                            self._commit_typewriter, self.colors.accent.name())
        ed.font_size = fs
        ed.replace_xref, ed.restore_flags = replace_xref, restore_flags
        ed.original = (text, fs, (vis_pt.x, vis_pt.y))
        ed.page_rect, ed.zoom = QRectF(r), self.zoom
        ed.handle = DragHandle(ed, self.colors.accent)
        ed.remove_button = NoteMenuButton(ed, self.colors.accent, self.remove_note)
        ed.attachments = [ed.handle, ed.remove_button]
        for w in ed.attachments:
            w.show()
        ed.place()
        ed.show()
        ed.setFocus()
        cur = ed.textCursor()
        cur.movePosition(cur.MoveOperation.End)
        ed.setTextCursor(cur)

    def edit_freetext(self, i, annot):
        page = self.pdoc.doc[i]
        if self.editor is not None:       # finished first: it may be this very note, hidden while it is typed in
            xref = annot.xref
            self.editor.commit()
            page = self.pdoc.doc[i]
            annot = annot_of(page, xref)
            if annot is None:
                return
        vis = annot.rect * page.rotation_matrix
        unit = user_unit(page)
        fs = parse_da_fontsize(self.pdoc.doc, annot, self.font_size / unit) * unit
        # Hide the note while it is being edited, so it doesn't show through the editor.
        flags = annot.flags
        annot.set_flags(flags | fitz.PDF_ANNOT_IS_HIDDEN)
        self.pdoc.touch([i])
        self.canvas.update()
        text = annot.info.get("content", "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
        self.start_typewriter(i, vis.tl, text, fs, annot.xref, flags)

    def set_font_size(self, fs):
        """Typewriter font size changed in the toolbar; apply it to an open note too."""
        self.font_size = fs
        ed = self.editor
        if ed is not None:
            ed.font_size = fs
            ed.set_font_px(fs * self.zoom)
            ed.setFocus()

    def finish_editing(self):
        """Put a note that is still being typed onto its page (see PdfDocument.settle)."""
        if self.editor is not None:
            self.editor.commit()

    def _forget_annot(self, i, xref):
        """The annotation is about to go: it is no longer the selected one."""
        if self.sel_annot == (i, xref):
            self.sel_annot = None

    def remove_note(self, ed):
        """Delete the note being edited."""
        if self.editor is ed:
            self.editor = None
        self._forget_annot(ed.page_index, ed.replace_xref)
        ed.close_controls()
        i = ed.page_index
        if ed.replace_xref is not None and i < self.pdoc.page_count:
            page = self.pdoc.doc[i]
            old = annot_of(page, ed.replace_xref)
            if old:
                old.set_flags(ed.restore_flags)      # visible again in the undo snapshot
                self.pdoc.checkpoint()
                page = self.pdoc.doc[i]
                old = annot_of(page, ed.replace_xref)
                if old:
                    page.delete_annot(old)
                self.pdoc.edited([i])
        self.canvas.setFocus()
        self.status.emit("Note deleted." + (" Undo (Ctrl+Z) brings it back." if ed.replace_xref is not None else ""))

    def _commit_typewriter(self, ed, text):
        if self.editor is ed:
            self.editor = None
        try:
            self._put_note(ed, text)
        except Exception:                 # the note stays open (see TypewriterEditor.commit), over the one it replaces
            if self.editor is None:
                self.editor = ed
            page = self.pdoc.doc[ed.page_index]
            old = annot_of(page, ed.replace_xref) if ed.replace_xref is not None else None
            if old:
                old.set_flags(ed.restore_flags | fitz.PDF_ANNOT_IS_HIDDEN)
            raise

    def _put_note(self, ed, text):
        i, fs = ed.page_index, ed.font_size
        if i >= self.pdoc.page_count:
            return
        page = self.pdoc.doc[i]
        if ed.replace_xref is not None:
            old = annot_of(page, ed.replace_xref)
            if old:
                old.set_flags(ed.restore_flags)    # unhide before the undo snapshot
            if (text, fs, (ed.vis_pt.x, ed.vis_pt.y)) == ed.original:   # opened but not changed: nothing to record
                self.pdoc.touch([i])
                self.canvas.update()
                if self.editor is None:
                    self.canvas.setFocus()
                return
        elif not text.strip():
            return
        self.pdoc.checkpoint()
        page = self.pdoc.doc[i]
        if ed.replace_xref is not None:
            old = annot_of(page, ed.replace_xref)
            if old and text.strip() and self._reword(page, old, ed, text):
                self.pdoc.edited([i])
                if self.editor is None:
                    self.canvas.setFocus()
                return
            self._forget_annot(i, ed.replace_xref)
            old = annot_of(page, ed.replace_xref)
            if old:
                page.delete_annot(old)
        if text.strip():
            lines = text.split("\n")
            # (Measured with the font itself: get_text_length gets curly quotes, dashes and
            # bullets wrong, the box came out too narrow, and the end of the note was cut off.)
            w = max(_helv().text_length(l, fs) for l in lines) + fs
            h = len(lines) * fs * 1.25 + fs * 0.5
            vis = fitz.Rect(ed.vis_pt.x, ed.vis_pt.y, ed.vis_pt.x + w, ed.vis_pt.y + h)
            page.add_freetext_annot(vis * ~turn_matrix(page), text, fontsize=fs / user_unit(page), fontname="helv",
                                    text_color=(0, 0, 0), rotate=page.rotation)
        self.pdoc.edited([i])
        if self.editor is None:
            self.canvas.setFocus()

    def _reword(self, page, annot, ed, text):
        """Change the words of a note that isn't one of this app's plain ones (another
        program's: its own font, colour, fill, or a box its text wraps in), keeping its look.
        The box moves if the note was moved and grows downwards if the text needs the room.
        False if it is a plain note, or can't be changed in place: it is then made afresh."""
        doc = self.pdoc.doc
        was, was_fs, was_at = ed.original
        da = doc.xref_get_key(annot.xref, "DA")[1].strip("()").split()
        vis = annot.rect * page.rotation_matrix
        # A page turned since the note was made has turned the note with it: its lines then run
        # down, up or backwards on the page as displayed, and the next line is not below but beside.
        kind, value = doc.xref_get_key(annot.xref, "Rotate")
        turned = (page.rotation - (int(float(value)) if kind in ("int", "float") else 0)) % 360
        along, deep = (vis.height, vis.width) if turned in (90, 270) else (vis.width, vis.height)
        plain = ("/Helv" in da and da[:4] == ["0", "0", "0", "rg"] and doc.xref_get_key(annot.xref, "C")[0] == "null"
                 and along >= max(_helv().text_length(l, was_fs) for l in was.split("\n")) - 1)
        if plain and not turned:
            return False
        fs = ed.font_size
        if plain:                         # its text doesn't wrap: the box is as long as the longest line, as when made
            along = max(along, max(_helv().text_length(l, fs) for l in text.split("\n")) + fs)
            rows = text.count("\n") + 1
        else:
            # (Measured in Helvetica, with a little over: its own font may run wider.)
            room = max(along - 4, fs)
            rows = sum(max(1, math.ceil(_helv().text_length(l, fs) * 1.1 / room)) for l in text.split("\n"))
        deep = max(deep, rows * fs * 1.25 + fs * 0.5)
        dx, dy = ed.vis_pt.x - was_at[0], ed.vis_pt.y - was_at[1]
        w, h = (deep, along) if turned in (90, 270) else (along, deep)
        # The corner the text starts from stays where it is.
        x0 = vis.x1 - w if turned in (90, 180) else vis.x0
        y0 = vis.y1 - h if turned in (180, 270) else vis.y0
        vis = fitz.Rect(x0 + dx, y0 + dy, x0 + w + dx, y0 + h + dy)
        try:
            annot.set_rect(vis * page.derotation_matrix)
            annot.set_info(content=text)
            doc.xref_set_key(annot.xref, "RC", "null")     # styled text from before would no longer match
            if fs != was_fs:
                annot.update(fontsize=fs / user_unit(page))
            else:
                annot.update()
        except Exception:
            return False
        return True

    # --- find ---------------------------------------------------------------
    def find(self, term, match_case=False, whole_words=False):
        """Start a search; find_more() does the work, a few pages at a time, beginning at
        the page in view so its matches turn up first. An empty term clears the search."""
        self.find_hits = []
        self.find_index = -1
        self._find_pattern = search_pattern(term, match_case, whole_words)
        n = self.pdoc.page_count
        self._find_pages = [(self._current + k) % n for k in range(n)] if self._find_pattern else []
        self.canvas.update()

    def find_more(self, budget=0.03):
        """Search on for up to `budget` seconds. True once every page has been searched."""
        start = time.monotonic()
        found = False
        while self._find_pages and time.monotonic() - start < budget:
            i = self._find_pages.pop(0)
            hits = find_in_chars(page_chars(self.pdoc.doc[i]), self._find_pattern)
            if hits:
                at = bisect.bisect_left([pi for pi, _ in self.find_hits], i)
                self.find_hits[at:at] = [(i, rects) for rects in hits]
                if 0 <= at <= self.find_index:
                    self.find_index += len(hits)      # keep pointing at the same match
                found = True
        if found:
            self.canvas.update()
        return not self._find_pages

    def find_step(self, step):
        if not self.find_hits:
            return
        if self.find_index < 0:
            # the first match from the page in view onwards (or, going back, the last one up to it)
            if step > 0:
                after = [n for n, (pi, _) in enumerate(self.find_hits) if pi >= self._current]
                self.find_index = after[0] if after else 0
            else:
                before = [n for n, (pi, _) in enumerate(self.find_hits) if pi <= self._current]
                self.find_index = before[-1] if before else len(self.find_hits) - 1
        else:
            self.find_index = (self.find_index + step) % len(self.find_hits)
        i, rects = self.find_hits[self.find_index]
        vr = rects[0] * turn_matrix(self.pdoc.doc[i])
        self.go_to_page(i, vr.y0)
        # Sideways as well, when the page is wider than the window and the match is out of view.
        at, bar, room = self.to_canvas(i, rects[0]), self.horizontalScrollBar(), self.viewport().width()
        if at.left() < bar.value() + 20 or at.right() > bar.value() + room - 20:
            bar.setValue(int(at.center().x() - room / 2))
        self.canvas.update()
