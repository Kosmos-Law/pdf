"""Dialogs: Bates numbering (one document, or several files), combine files, OCR, PDF/A, preferences."""
import itertools
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import unicodedata

import pymupdf as fitz
from PySide6.QtCore import QEvent, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QPalette, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
                               QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit,
                               QPushButton, QRadioButton, QSpinBox, QVBoxLayout, QWidget)

from .core import PAGE_SIZES, load_any
from .theme import dialog_icon

POSITIONS = ["Bottom right", "Bottom center", "Bottom left", "Top right", "Top center", "Top left"]


def settings():
    # In the default format, so that a test run that sets that format and its path (to keep
    # its settings out of the user's own) is obeyed: QSettings("org", "app") always uses the
    # native format, whatever the default.
    return QSettings(QSettings.defaultFormat(), QSettings.UserScope, "kosmospdf", "kosmospdf")


def setting(key, default):
    """The saved setting as the kind of value the default is (text or a number), or the
    default if what is saved can't be read as one: a settings file that was damaged, or edited
    by hand, must not keep a dialog from opening. (Qt reads text with a bare comma as a list.)"""
    v = settings().value(key, default)
    if isinstance(default, str):
        return v if isinstance(v, str) else default
    try:
        v = type(default)(v)
    except (TypeError, ValueError, OverflowError):
        return default
    return v if abs(v) < 2 ** 31 else default      # more than Qt's number boxes can take; nor is nan less than it


def carry_over_settings():
    """The app was called Kosmic PDF, and kept its settings (accepted terms, recent files,
    label presets and so on) under "kosmicpdf". The first time it runs under its new name,
    copy them across, so nothing is asked again or lost. Only while the new place is still
    empty; the old settings are left as they were. True if anything was copied."""
    new = settings()
    if new.allKeys():
        return False
    old = QSettings(QSettings.defaultFormat(), QSettings.UserScope, "kosmicpdf", "kosmicpdf")
    keys = old.allKeys()
    for k in keys:
        new.setValue(k, old.value(k))
    new.sync()
    return bool(keys)


# The Bates number is drawn in a base font, which has only the Latin-1 characters. Typographic
# ones, as pasted from a word processor, become the plain ones they stand for.
PLAIN = str.maketrans({**dict.fromkeys("\u2018\u2019\u201a\u201b\u2032", "'"), **dict.fromkeys("\u201c\u201d\u201e\u201f\u2033", '"'),
                       **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212\u00ad", "-"),
                       **dict.fromkeys("\u00a0\u2007\u2009\u202f", " "), "\u2026": "..."})


def plain(text):
    return unicodedata.normalize("NFC", text).translate(PLAIN)     # NFC: an accent typed apart joins its letter


def page_transform(page):
    """MuPDF's transform from the file's own coordinates to the page as displayed: rotation, crop,
    origin and UserUnit together."""
    ctm = fitz.mupdf.FzMatrix()
    fitz.mupdf.pdf_page_transform(page._pdf_page(), fitz.mupdf.FzRect(fitz.mupdf.FzRect.Fixed_UNIT), ctm)
    return fitz.Matrix(ctm.a, ctm.b, ctm.c, ctm.d, ctm.e, ctm.f)


def separate_pages(doc):
    """Make what is stamped on one page show on that page only. A file can list one page object
    twice, or give several pages one shared list of contents: the first gets a page object of
    its own for each time it is listed (the copy keeps everything the page has), the second a
    list for each page."""
    pdf, seen, copied = fitz.mupdf.pdf_document_from_fz_document(doc.this), set(), False
    for pno in range(doc.page_count):
        xref = doc.page_xref(pno)
        if xref in seen:
            # (By hand, as PyMuPDF's delete_page would take the bookmarks and links to the page with it.)
            obj = fitz.mupdf.pdf_lookup_page_obj(pdf, pno)
            fitz.mupdf.pdf_flatten_inheritable_page_items(obj)
            new = doc.get_new_xref()
            doc.update_object(new, doc.xref_object(xref))
            fitz.mupdf.pdf_insert_page(pdf, pno, fitz.mupdf.pdf_new_indirect(pdf, new, 0))
            fitz.mupdf.pdf_delete_page(pdf, pno + 1)
            copied = True
        seen.add(xref)
    if copied:
        doc._reset_page_refs()
    for page in doc:
        doc.xref_set_key(page.xref, "Contents", "[" + " ".join(f"{x} 0 R" for x in page.get_contents()) + "]")


def bates_font(page):
    """The name the Bates number's font (Helvetica) goes by on this page. PyMuPDF reuses a font the
    page already has under the name asked for, and a file can have some other font there (Symbol
    named "helv" would print the number in Greek letters), so a spelling of the name is chosen
    that is free, or is the plain Helvetica PyMuPDF itself adds."""
    taken = {f[4]: f[2:4] + f[5:6] for f in page.get_fonts()}
    names = ["".join(c) for c in itertools.product(*((ch, ch.upper()) for ch in "helv"))]
    return next((n for n in names if taken.get(n, BATES_FONT) == BATES_FONT), names[-1])


BATES_FONT = ("Type1", "Helvetica", "WinAnsiEncoding")


def stamp_bates(doc, start, prefix, digits, suffix, position, font_size, margin, background):
    """Stamp sequential Bates numbers into page content. Returns the next number."""
    separate_pages(doc)
    n = start
    for page in doc:
        # Everything here is worked out on the page as displayed. PyMuPDF draws in coordinates that
        # leave out UserUnit (a page's own scale, for sheets too large to give in points), so that is
        # divided out, of the font size as well: the number is the size asked for on any page.
        t = page_transform(page)
        unit = abs(complex(t.a, t.b)) or 1
        to_page = fitz.Matrix(1 / unit, 1 / unit) * page.derotation_matrix
        text = plain(f"{prefix}{n:0{digits}d}{suffix}")
        width = fitz.get_text_length(text, "helv", font_size)
        W, H = page.rect.width, page.rect.height
        vert, horiz = position.split()
        x = {"left": margin, "center": (W - width) / 2, "right": W - margin - width}[horiz]
        y = H - margin if vert == "Bottom" else margin + font_size * 0.8
        if background:
            box = fitz.Rect(x - 3, y - font_size * 0.85, x + width + 3, y + font_size * 0.3)
            page.draw_rect(box * to_page, color=None, fill=(1, 1, 1), overlay=True)
        page.insert_text(fitz.Point(x, y) * to_page, text, fontsize=font_size / unit,
                         fontname=bates_font(page), color=(0, 0, 0), rotate=page.rotation)
        n += 1
    return n


class BatesFields(QWidget):
    """The Bates settings (prefix, start, digits, …), shared by the two Bates dialogs and
    remembered between uses."""
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.replaceable = set()       # copies already in the folder that the user has agreed to replace (see number_files)
        self.prefix = QLineEdit(setting("bates/prefix", ""))
        self.start = QSpinBox(maximum=999_999_999, value=setting("bates/next", 1))
        self.digits = QSpinBox(minimum=1, maximum=12, value=setting("bates/digits", 6))
        self.suffix = QLineEdit(setting("bates/suffix", ""))
        self.position = QComboBox()
        self.position.addItems(POSITIONS)
        self.position.setCurrentText(setting("bates/position", "Bottom right"))
        self.font_size = QDoubleSpinBox(minimum=4, maximum=48, value=setting("bates/size", 10.0))
        self.margin = QDoubleSpinBox(minimum=0, maximum=144, value=setting("bates/margin", 24.0), suffix=" pt")
        self.background = QCheckBox("White box behind the number")
        self.background.setChecked(setting("bates/background", "false") == "true")
        self.form = QFormLayout(self)
        self.form.setContentsMargins(0, 0, 0, 0)
        for label, w in (("Prefix", self.prefix), ("Start at", self.start), ("Digits", self.digits),
                         ("Suffix", self.suffix), ("Position", self.position), ("Font size", self.font_size),
                         ("Margin", self.margin), ("", self.background)):
            self.form.addRow(label, w)
        for w in (self.prefix, self.suffix):
            w.textChanged.connect(self.changed)
        for w in (self.start, self.digits):
            w.valueChanged.connect(self.changed)

    def fmt(self, n):
        return plain(f"{self.prefix.text()}{n:0{self.digits.value()}d}{self.suffix.text()}")      # as stamp_bates does

    def problem(self):
        """Why the number can't be stamped as typed, or None."""
        for c in self.fmt(0):
            if not (" " <= c <= "~" or "\u00a1" <= c <= "\u00ff"):
                return (f"The character “{c}” ({unicodedata.name(c, f'U+{ord(c):04X}').lower()}) can't be stamped in a "
                        "Bates number. Take it out of the prefix or suffix.")
        return None

    def values(self):
        return dict(prefix=self.prefix.text(), digits=self.digits.value(), suffix=self.suffix.text(),
                    position=self.position.currentText(), font_size=self.font_size.value(),
                    margin=self.margin.value(), background=self.background.isChecked())

    def remember(self, next_number):
        s = settings()
        v = self.values()
        s.setValue("bates/prefix", v["prefix"])
        s.setValue("bates/digits", v["digits"])
        s.setValue("bates/suffix", v["suffix"])
        s.setValue("bates/position", v["position"])
        s.setValue("bates/size", v["font_size"])
        s.setValue("bates/margin", v["margin"])
        s.setValue("bates/background", "true" if v["background"] else "false")
        s.setValue("bates/next", next_number)


class BatesDialog(QDialog):
    """Bates numbers for the open document (or every open document in the window)."""

    def __init__(self, parent, page_count, open_doc_count):
        super().__init__(parent)
        self.setWindowTitle("Bates Numbering")
        self.page_count = page_count
        # With all the files numbered, this one starts after the pages of the tabs before it.
        tabs = parent.doc_tabs() if parent else []
        self.pages_before = sum(t.pdoc.page_count for t in tabs[:tabs.index(parent.tab)]) if tabs else 0
        self.fields = BatesFields()
        self.start, self.fmt, self.values, self.remember = (self.fields.start, self.fields.fmt, self.fields.values,
                                                             self.fields.remember)
        self.all_docs = QCheckBox(f"Number all {open_doc_count} open files in this window, in tab order")
        self.all_docs.setVisible(open_doc_count > 1)
        self.preview = QLabel()
        self.fields.form.addRow("", self.all_docs)
        self.fields.form.addRow("Preview", self.preview)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(self.fields)
        lay.addWidget(QLabel("Numbers are stamped into the page content, so they print and cannot be moved.\n"
                             "Undo is available until you close the file."))
        lay.addWidget(buttons)
        self.fields.changed.connect(self._update)
        self.all_docs.toggled.connect(self._update)
        self._update()

    def _update(self):
        a = self.start.value() + (self.pages_before if self.all_docs.isChecked() else 0)
        self.preview.setText(f"{self.fmt(a)}  …  {self.fmt(a + self.page_count - 1)} (this file)")

    def accept(self):
        problem = self.fields.problem()
        if problem:
            QMessageBox.information(self, "Bates Numbering", problem)
            return
        super().accept()


def natural_key(path):
    """Sorts files by name with the numbers in them as numbers: Exhibit 2 before Exhibit 10."""
    return [int(s) if s.isdecimal() else s for s in re.split(r"(\d+)", os.path.basename(path).lower())]


class FileList(QWidget):
    """Files to put in order: drag them, or Move Up / Move Down; Add Files, Sort by Name,
    and the Delete key to take the selected ones out. Each row shows label(path), the
    file's name unless a dialog says otherwise; or labels(), if given, returns every row's
    text at once, for a dialog where one row's depends on the others."""
    changed = Signal()

    def __init__(self, file_filter, label=os.path.basename, labels=None):
        super().__init__()
        self.file_filter, self.label, self.labels = file_filter, label, labels
        self.list = QListWidget()
        self.list.setDragDropMode(QAbstractItemView.InternalMove)
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.setProperty("field", True)        # drawn like a text box (see theme.stylesheet)
        self.list.installEventFilter(self)
        self.list.model().rowsMoved.connect(self.changed)
        side = QVBoxLayout()
        for text, slot in (("Add Files…", self.add_files),
                           ("Move Up", lambda: self._move(-1)), ("Move Down", lambda: self._move(1)),
                           ("Sort by Name", self._sort)):
            side.addWidget(QPushButton(text, clicked=slot))
        side.addStretch()
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.list, 1)
        row.addLayout(side)
        self.changed.connect(self.relabel)

    def eventFilter(self, obj, e):
        if obj is self.list and e.type() == QEvent.KeyPress and e.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self._remove()
            return True
        return super().eventFilter(obj, e)

    def add(self, paths):
        for f in paths:
            it = QListWidgetItem()
            it.setData(Qt.UserRole, f)
            it.setToolTip(f)
            self.list.addItem(it)
        if paths:
            self.changed.emit()

    def add_files(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Add files", setting("last_dir", os.path.expanduser("~")),
                                                self.file_filter)
        if files:
            settings().setValue("last_dir", os.path.dirname(files[0]))
        self.add(files)

    def files(self):
        return [self.list.item(i).data(Qt.UserRole) for i in range(self.list.count())]

    def relabel(self):
        texts = self.labels() if self.labels else [self.label(f) for f in self.files()]
        for i, text in enumerate(texts):
            self.list.item(i).setText(text)

    def _remove(self):
        for it in self.list.selectedItems():
            self.list.takeItem(self.list.row(it))
        self.changed.emit()

    def _sort(self):
        items = sorted((self.list.takeItem(0) for _ in range(self.list.count())),
                       key=lambda it: natural_key(it.data(Qt.UserRole)))
        for it in items:
            self.list.addItem(it)
        self.changed.emit()

    def _move(self, step):
        rows = sorted((self.list.row(i) for i in self.list.selectedItems()), reverse=step > 0)
        end = self.list.count() - 1 if step > 0 else 0
        for r in rows:
            if r == end:           # nowhere to go, nor for a selected row next to it: a block at the end keeps its order
                end -= step
                continue
            it = self.list.takeItem(r)
            self.list.insertItem(r + step, it)
            it.setSelected(True)
        self.changed.emit()


PDFS_AND_IMAGES = "PDFs and images (*.pdf *.png *.jpg *.jpeg *.tif *.tiff *.bmp *.gif *.webp);;All files (*)"


class CombineDialog(QDialog):
    """Pick and order PDFs and images to combine into one new PDF."""

    def __init__(self, parent, files=(), images_only=False):
        super().__init__(parent)
        self.setWindowTitle("Images to PDF" if images_only else "Combine Files")
        self.images_only = images_only
        self.resize(560, 420)
        self.list = FileList("Images (*.png *.jpg *.jpeg *.tif *.tiff *.bmp *.gif *.webp)" if images_only
                             else PDFS_AND_IMAGES, label=lambda f: f)
        self.list.add(list(files))
        self.page_size = QComboBox()
        self.page_size.addItems(list(PAGE_SIZES) + ["Image"])
        self.page_size.setItemText(len(PAGE_SIZES), "Image's own size")
        self.page_size.setCurrentText(setting("images/page_size", "Letter"))
        size_row = QHBoxLayout()
        size_row.addWidget(QLabel("Page size for images:"))
        size_row.addWidget(self.page_size)
        size_row.addStretch()
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Create PDF")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Drag to reorder; Delete takes the selected files out. The files are combined "
                             "top to bottom into a new, unsaved PDF."))
        lay.addWidget(self.list, 1)
        lay.addLayout(size_row)
        lay.addWidget(buttons)
        if not files:
            self.list.add_files()

    def files(self):
        return self.list.files()

    def size_choice(self):
        settings().setValue("images/page_size", self.page_size.currentText())
        idx = self.page_size.currentIndex()
        return list(PAGE_SIZES)[idx] if idx < len(PAGE_SIZES) else "Image"


# --- Bates numbering several files -------------------------------------------------------------------
NAMINGS = {      # how numbered copies are named: (menu text, name for a file and its first Bates number)
    "keep": ("Keep each file's name", lambda stem, first: stem),
    "number": ("Name each file by its first Bates number", lambda stem, first: first),
    "both": ("First Bates number, then the file's name", lambda stem, first: f"{first} - {stem}"),
}


def page_count(path):
    """Pages in a PDF or an image file (as many as it will make), or None if the file can't be read."""
    try:
        with load_any(path) as doc:       # as number_files will, so that what it can't read is known beforehand
            return None if doc.needs_pass else doc.page_count
    except Exception:
        return None


NOT_IN_NAMES = '\\/:*?"<>|'      # not allowed in a file's name on Windows; / would make it a path anywhere


def bates_name(path, first_label, naming):
    stem = os.path.splitext(os.path.basename(path))[0]
    return NAMINGS[naming][1](stem, first_label) + ".pdf"


def folder_path(text):
    """The folder typed, in full: ~ is the home folder, as it is everywhere else. "" if none was."""
    return os.path.abspath(os.path.expanduser(text)) if text.strip() else ""


def save_copy(doc, dst):
    """Save a PDF that was stamped or labelled to dst. One that opens without a password but
    restricts what may be done with it keeps its restrictions (as PdfDocument.save does, and for
    the same reason gets a new owner's password: the old one isn't known)."""
    if doc.metadata.get("encryption"):
        doc.save(dst, garbage=3, deflate=True, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="",
                 owner_pw=secrets.token_urlsafe(24), permissions=doc.permissions)
    else:
        doc.save(dst, garbage=3, deflate=True)


def number_files(files, folder, naming, start, fields):
    """Bates number copies of files, in order, into folder: each continues the numbering
    from the one before. The originals aren't changed. `fields` gives the Bates
    settings (BatesFields.values() and .fmt), and the existing files that may be replaced
    (.replaceable): any other file in the way stops it with an error. Returns
    [(new path, first, last)] and the next number."""
    folder = folder_path(folder)
    os.makedirs(folder, exist_ok=True)
    done, n = [], start
    for f in files:
        first = n
        dst = os.path.join(folder, bates_name(f, fields.fmt(first), naming))
        tmp = dst + ".kosmospdf-tmp"
        try:
            with load_any(f, "Letter") as doc:
                n = stamp_bates(doc, n, **fields.values())
                save_copy(doc, tmp)
            # Looked at now, not only when the dialog asked: a file may have more pages than it had
            # then, which moves the names of those after it, or another file may have been put there.
            if os.path.exists(dst) and os.path.realpath(dst) not in fields.replaceable:
                raise FileExistsError(f"{os.path.basename(dst)} is already in {folder}, and was not among the files "
                                      "to be replaced. It has been left as it was.")
            os.replace(tmp, dst)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        done.append((dst, first, n - 1))
    return done, n


class BatesFilesDialog(QDialog):
    """Bates number a set of files, in an order the user sets, into numbered copies,
    optionally named by their first Bates number."""

    def __init__(self, parent, files=()):
        super().__init__(parent)
        self.setWindowTitle("Bates Number Files")
        self.resize(760, 640)
        self._pages = {}
        self.list = FileList(PDFS_AND_IMAGES, labels=self._labels)
        self.fields = BatesFields()
        self.naming = QComboBox()
        for key, (text, _) in NAMINGS.items():
            self.naming.addItem(text, key)
        self.naming.setCurrentIndex(max(0, self.naming.findData(setting("bates/naming", "keep"))))
        self.folder = QLineEdit()
        browse = QPushButton("Choose…", clicked=self._choose_folder)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(browse)
        self.example = QLabel()
        self.example.setForegroundRole(QPalette.PlaceholderText)
        self.fields.form.addRow("File names", self.naming)
        self.fields.form.addRow("", self.example)
        self.fields.form.addRow("Save copies in", folder_row)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Number Files")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Drag to set the order: the numbering runs top to bottom, each file carrying on "
                             "from the one before.\nDelete takes the selected files out. Numbered copies are saved "
                             "in the folder below; the original files aren't changed."))
        lay.addWidget(self.list, 1)
        lay.addWidget(self.fields)
        lay.addWidget(buttons)
        self.list.changed.connect(self._update)
        self.fields.changed.connect(self.list.relabel)
        self.fields.changed.connect(self._update)
        self.naming.currentIndexChanged.connect(self._update)
        self.list.add(list(files))
        self._update()

    def _pages_of(self, f):
        if f not in self._pages:
            self._pages[f] = page_count(f)
        return self._pages[f]

    def ranges(self):
        """[(file, first, last)] in the list's order; first/last are None for a file that can't be read."""
        out, n = [], self.fields.start.value()
        for f in self.list.files():
            pages = self._pages_of(f)
            out.append((f, n, n + pages - 1) if pages else (f, None, None))
            n += pages or 0
        return out

    def _labels(self):
        out = []
        for f, a, b in self.ranges():
            if a is None:
                rng = "(can't be read, or needs a password)"
            else:
                rng = self.fields.fmt(a) if a == b else f"{self.fields.fmt(a)} – {self.fields.fmt(b)}"
            out.append(f"{os.path.basename(f)}    {rng}")
        return out

    def _update(self):
        files = self.list.files()
        if files and not self.folder.text():
            self.folder.setText(os.path.join(os.path.dirname(files[0]), "Bates Numbered"))
        example = files[0] if files else "Contract.pdf"
        self.example.setText("e.g. " + bates_name(example, self.fields.fmt(self.fields.start.value()), self.naming_key()))

    def _choose_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Save the numbered copies in", self.folder.text()
                                             or setting("last_dir", os.path.expanduser("~")))
        if d:
            self.folder.setText(d)

    def naming_key(self):
        return self.naming.currentData()

    def targets(self):
        folder = folder_path(self.folder.text())
        return [os.path.join(folder, bates_name(f, self.fields.fmt(a), self.naming_key()))
                for f, a, _ in self.ranges()]

    def problem(self):
        """Why the files can't be numbered as set up, or None."""
        files = self.list.files()
        if not files:
            return "Add the files to number first."
        unreadable = [os.path.basename(f) for f, a, _ in self.ranges() if a is None]
        if unreadable:
            return ("These files can't be read, or need a password; remove them, or open and save them first:\n"
                    + "\n".join(unreadable))
        if not self.folder.text().strip():
            return "Choose a folder for the numbered copies."
        if self.fields.problem():
            return self.fields.problem()
        bad = [c for c in self.fields.fmt(0) if c in NOT_IN_NAMES]
        if bad and self.naming_key() != "keep":
            return (f"A file's name can't have {bad[0]} in it. Take it out of the prefix or suffix, or keep each "
                    "file's name.")
        sources = {os.path.realpath(f) for f in files}
        targets = [os.path.realpath(t) for t in self.targets()]
        if sources & set(targets):
            return ("That would save over an original file. Choose another folder, or name the copies by "
                    "their Bates numbers.")
        if len(set(targets)) < len(targets):
            return "Two files would get the same name. Name the copies by their Bates numbers, or rename one."
        return None

    def accept(self):
        problem = self.problem()
        if problem:
            QMessageBox.information(self, "Bates Number Files", problem)
            return
        existing = [t for t in self.targets() if os.path.exists(t)]
        if existing:
            names = "\n".join(os.path.basename(t) for t in existing[:8]) + ("\n…" if len(existing) > 8 else "")
            r = QMessageBox.question(self, "Bates Number Files",
                                     f"{len(existing)} of the numbered copies are already in that folder:\n\n{names}"
                                     "\n\nReplace them?", QMessageBox.Yes | QMessageBox.Cancel)
            if r != QMessageBox.Yes:
                return
        self.fields.replaceable = {os.path.realpath(t) for t in existing}
        settings().setValue("bates/naming", self.naming_key())
        self.folder.setText(folder_path(self.folder.text()))      # in full, for what is said of it and Open Folder
        super().accept()


# On Windows a console program run from a windowed app opens a console window, unless told not to.
NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def tesseract_languages():
    try:
        out = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=10,
                             creationflags=NO_WINDOW).stdout
        return [l.strip() for l in out.splitlines()[1:] if l.strip() and l.strip() != "osd"]
    except (OSError, subprocess.SubprocessError):
        return []


class OcrDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("OCR (Make Searchable)")
        self.langs = QListWidget()
        self.langs.setProperty("field", True)
        self.langs.setMaximumHeight(110)
        chosen = (setting("ocr/langs", "eng") or "eng").split("+")
        for l in tesseract_languages():
            self.langs.addItem(l)
            it = self.langs.item(self.langs.count() - 1)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if l in chosen else Qt.Unchecked)
        self.skip = QRadioButton("Only pages without text (safe default)")
        self.redo = QRadioButton("Redo OCR on pages that already have an OCR layer")
        self.force = QRadioButton("Force: rasterize and OCR every page (loses vector text)")
        {"redo": self.redo, "force": self.force}.get(setting("ocr/mode", "skip"), self.skip).setChecked(True)
        self.deskew = QCheckBox("Straighten crooked scans (deskew)")
        self.rotate = QCheckBox("Turn pages that were scanned sideways or upside down")
        self.rotate.setChecked(True)
        self.pdfa = QCheckBox("Output as PDF/A-2b")
        self.redo.toggled.connect(lambda on: self.deskew.setEnabled(not on))
        self.deskew.setEnabled(not self.redo.isChecked())      # it may have been the mode used last
        modes = QGroupBox("Pages")
        ml = QVBoxLayout(modes)
        for w in (self.skip, self.redo, self.force):
            ml.addWidget(w)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Run OCR")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Languages"))
        lay.addWidget(self.langs)
        lay.addWidget(modes)
        for w in (self.deskew, self.rotate, self.pdfa):
            lay.addWidget(w)
        lay.addWidget(buttons)

    def args(self):
        langs = [self.langs.item(i).text() for i in range(self.langs.count())
                 if self.langs.item(i).checkState() == Qt.Checked] or ["eng"]
        mode = "redo" if self.redo.isChecked() else "force" if self.force.isChecked() else "skip"
        s = settings()
        s.setValue("ocr/langs", "+".join(langs))
        s.setValue("ocr/mode", mode)
        args = ["-l", "+".join(langs), {"skip": "--skip-text", "redo": "--redo-ocr", "force": "--force-ocr"}[mode]]
        if self.deskew.isChecked() and mode != "redo":
            args.append("--deskew")
        if self.rotate.isChecked():
            args.append("--rotate-pages")
        args += ["--output-type", "pdfa-2" if self.pdfa.isChecked() else "pdf"]
        return args


class PdfaDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Convert to PDF/A")
        self.level = QComboBox()
        self.level.addItem("PDF/A-2b (recommended; accepted by most courts and archives)", "pdfa-2")
        self.level.addItem("PDF/A-1b (oldest, strictest)", "pdfa-1")
        self.level.addItem("PDF/A-3b (allows embedded files)", "pdfa-3")
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Convert")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(self.level)
        lay.addWidget(QLabel("The converted document replaces this tab's contents (Undo restores it).\n"
                             "Save afterwards to keep it. Conversion uses Ghostscript via OCRmyPDF;\n"
                             "no OCR is performed."))
        lay.addWidget(buttons)

    def args(self):
        return ["--skip-text", "--tesseract-timeout", "0", "--output-type", self.level.currentData()]


# --- preferences --------------------------------------------------------------------------------------------------
# The zoom list, as the toolbar's box and the Preferences dialog show it.
ZOOM_CHOICES = ["Fit width", "Fit page", "50%", "75%", "100%", "125%", "150%", "200%", "300%", "400%"]
ZOOM_MIN, ZOOM_MAX = 0.1, 8.0


def parse_zoom(text):
    """What a line of the zoom list, or a typed percentage, asks for: (zoom, fit), where fit
    is "width", "page" or None and zoom is None with a fit. None if it can't be read."""
    text = text.strip().lower()
    if text.startswith("fit w"):
        return None, "width"
    if text.startswith("fit p"):
        return None, "page"
    try:
        zoom = float(text.rstrip("%").strip()) / 100
    except ValueError:
        return None
    if zoom != zoom or zoom <= 0:       # nan, or nothing to show
        return None
    return max(ZOOM_MIN, min(zoom, ZOOM_MAX)), None


def zoom_text(zoom, fit):
    return {"width": "Fit width", "page": "Fit page"}.get(fit) or f"{round(zoom * 100)}%"


def default_zoom(s=None):
    """The zoom a newly opened file starts at, as (zoom, fit): Fit width unless the user
    has chosen otherwise in Preferences."""
    return parse_zoom(str((s or settings()).value("view/default_zoom", "Fit width"))) or (None, "width")


# The tool the window is on when a file opens: Move, to look through it, unless the user
# would rather start by selecting text.
OPENING_TOOLS = {"hand": "Move (drag the page around)", "select": "Select (text and annotations)"}


def opening_tool(s=None):
    tool = (s or settings()).value("tools/open_with", "hand")
    return tool if tool in OPENING_TOOLS else "hand"


# The toolbar is the user's to arrange, in Preferences: which items are on it, in what
# order, and where the dividers go. An item is a button, or a few that belong together
# (Undo and Redo; the zoom box with its two buttons). One left off is still in the menus,
# with its shortcut. Open cannot be left off, and the menu button, at the right end, is
# not an item at all, so there is always a way to a file and to everything else.
DIVIDER = "|"
TOOLBAR_ITEMS = {"thumbs": "Page panel", "clean": "Presentation View", "open": "Open", "save": "Save", "print": "Print", "ocr": "OCR", "find": "Find",
                 "undo": "Undo and Redo", "page": "Page number", "zoom": "Zoom", "fit": "Fit Width and Fit Page",
                 "rotate": "Rotate", "pages": "Delete, Copy Out, Insert Pages", "hand": "Move", "select": "Select",
                 "highlight": "Highlight", "typewriter": "Typewriter", "label": "Exhibit Label", "redact": "Redact",
                 "bates": "Bates Numbering", "bates_files": "Bates Number Files", "label_files": "Label Exhibit Files",
                 "combine": "Combine Files"}
TOOLBAR_LOCKED = ("open",)
# Everything, in the places the items have by default: the order of the "Available" list.
TOOLBAR_ALL = ("thumbs | open save print ocr find | undo | page zoom fit | rotate pages | "
               "hand select highlight typewriter label redact | bates bates_files label_files combine | clean").split()
# What a toolbar starts with: the rest are there to add, since it is full as it is.
TOOLBAR_EXTRAS = ("fit", "pages", "redact", "bates", "bates_files", "label_files", "combine")


def tidy_dividers(layout):
    """The layout without a divider at either end, or two together."""
    out = []
    for key in layout:
        if key != DIVIDER or (out and out[-1] != DIVIDER):
            out.append(key)
    return out[:-1] if out and out[-1] == DIVIDER else out


TOOLBAR_DEFAULT = tidy_dividers([k for k in TOOLBAR_ALL if k not in TOOLBAR_EXTRAS])


def clean_layout(keys):
    """A list of toolbar items made fit to use: no unknown items, none twice, no two
    dividers together, and Open on it."""
    out = []
    for key in keys:
        if (key != DIVIDER or out[-1:] != [DIVIDER]) if key == DIVIDER else (key in TOOLBAR_ITEMS and key not in out):
            out.append(key)
    return [k for k in TOOLBAR_LOCKED if k not in out] + out


def toolbar_layout(s=None):
    """The toolbar's items in order, with DIVIDER between groups."""
    s = s or settings()
    saved = s.value("toolbar/layout")
    if saved:
        return clean_layout(str(saved).split(","))
    # Before the toolbar could be rearranged, Preferences had a tick box for each item:
    # the usual ones unticked were kept in toolbar/hidden, the extra ones ticked in toolbar/shown.
    hidden = str(s.value("toolbar/hidden", "") or "").split(",")
    shown = str(s.value("toolbar/shown", "") or "").split(",")
    off = {k for k in hidden if k not in TOOLBAR_LOCKED + ("page", "zoom")} | {k for k in TOOLBAR_EXTRAS if k not in shown}
    return tidy_dividers([k for k in TOOLBAR_ALL if k not in off])


class ToolbarList(QListWidget):
    """One of the two lists in Preferences. Items can be dragged within it and to the other."""

    def __init__(self):
        super().__init__()
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setIconSize(QSize(18, 18))
        self.setMinimumHeight(250)
        self.setMinimumWidth(215)

    def keys(self):
        return [self.item(i).data(Qt.UserRole) for i in range(self.count())]


# Where each file was left (its zoom and page), so that it reopens there: a list of
# [path, zoom as the zoom list writes it, page], the latest first, and no longer than VIEWS_MAX.
VIEWS_MAX = 200


def remembers_views(s=None):
    return (s or settings()).value("view/remember", True, type=bool)


def _views(s):
    try:
        views = json.loads(s.value("view/files", "[]"))
        return [v for v in views if isinstance(v, list) and len(v) == 3]
    except (TypeError, ValueError):
        return []


def remember_view(path, zoom, fit, page):
    """Note where this file was left, when it is closed."""
    s = settings()
    if not remembers_views(s):
        return
    views = [[path, zoom_text(zoom, fit), int(page)]] + [v for v in _views(s) if v[0] != path]
    s.setValue("view/files", json.dumps(views[:VIEWS_MAX]))


def remembered_view(path):
    """Where this file was left, as (zoom, fit, page), or None: it hasn't been open before
    (or not lately), or the user would rather files always open the same way."""
    s = settings()
    if not remembers_views(s):
        return None
    for p, text, page in _views(s):
        if p == path:
            choice = parse_zoom(str(text))
            return choice + (page,) if choice and isinstance(page, int) else None
    return None


def forget_views():
    settings().remove("view/files")


class PreferencesDialog(QDialog):
    # The toolbar was rearranged, and the setting changed with it: the windows redo their
    # toolbars there and then, so the user sees what each change does. Cancel puts the
    # toolbar back as it was.
    toolbar_changed = Signal()
    TOOLBAR_KEYS = ("toolbar/layout", "toolbar/hidden", "toolbar/shown")

    def __init__(self, parent=None, icons=None):
        super().__init__(parent)
        self.setWindowTitle("Preferences")
        self.icons = icons or {}          # toolbar item -> QIcon, from the window
        self._toolbar_was = {k: settings().value(k) for k in self.TOOLBAR_KEYS}
        self.zoom = QComboBox(editable=True)
        self.zoom.addItems(ZOOM_CHOICES)
        self.zoom.setInsertPolicy(QComboBox.NoInsert)
        self.zoom.setEditText(zoom_text(*default_zoom()))
        self.zoom.setToolTip("The zoom a file opens at. Choose from the list, or type a percentage.")
        self.tool = QComboBox()
        for key, text in OPENING_TOOLS.items():
            self.tool.addItem(text, key)
        self.tool.setCurrentIndex(self.tool.findData(opening_tool()))
        self.tool.setToolTip("The tool that is ready when a file opens.")
        self.remember = QCheckBox("&Reopen files at the page and zoom they were left at")
        self.remember.setChecked(remembers_views())
        self.remember.setToolTip("A file you have had open before comes back as you left it;\n"
                                 "the zoom above is for files opened for the first time.")
        from . import updates
        self.auto_update = QCheckBox("Install &updates automatically")
        self.auto_update.setChecked(updates.automatic())
        self.auto_update.setToolTip("Once a day, Kosmos PDF asks Flatpak for a newer version and installs it in the\n"
                                    "background, then says to close and reopen the app. Nothing else is sent.\n"
                                    "Check for Updates, at the foot of the menu, works either way.")
        self.auto_update.setVisible(bool(updates.FLATPAK_ID))      # only the Flatpak can update itself
        self.zoom.editTextChanged.connect(self._update)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        form = QFormLayout()
        form.addRow("&Zoom when a file opens:", self.zoom)
        form.addRow("&Tool when a file opens:", self.tool)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(self.remember)
        lay.addWidget(QLabel("Files that are already open keep the zoom they have."))
        lay.addWidget(self.auto_update)
        lay.addWidget(self._toolbar_group())
        lay.addWidget(self.buttons)

    # --- the toolbar: what is on it, and in what order ------------------------------------
    def _toolbar_group(self):
        group = self.toolbar_group = QGroupBox("Toolbar")
        self.available, self.chosen = ToolbarList(), ToolbarList()
        self.available.setToolTip("What can be added to the toolbar. Double-click, or drag across.")
        self.chosen.setToolTip("The toolbar, from left to right. Drag to rearrange; double-click to take off.")

        def button(text, tip, slot):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.setAutoDefault(False)           # Enter is OK's, not whichever of these was last pressed
            b.clicked.connect(slot)
            return b

        self.add_button = button("&Add", "Put the selected item on the toolbar", self.add_item)
        self.remove_button = button("Re&move", "Take the selected item off the toolbar", self.remove_item)
        self.up_button = button("Move &Up", "Move the selected item towards the left of the toolbar", lambda: self.move_item(-1))
        self.down_button = button("Move &Down", "Move the selected item towards the right of the toolbar",
                                  lambda: self.move_item(1))
        # Each with a chevron for the way the item goes, drawn as the icons on OK and Cancel
        # are, and set to the left so that the chevrons of a pair stand one above the other.
        # The chevrons keep their colour while a button waits for something to be selected,
        # which is how the dialog opens: faded, all four looked a different, paler set.
        for b, name in ((self.add_button, "chevron-right"), (self.remove_button, "chevron-left"),
                        (self.up_button, "chevron-up"), (self.down_button, "chevron-down")):
            b.setIcon(dialog_icon(name, steady=True))
            b.setStyleSheet("text-align:left;")
        self.reset_button = button("Reset to De&fault", "Put the toolbar back as it first was", self.reset_toolbar)
        columns = QHBoxLayout()
        for title, widget in (("Available", self.available), (None, (self.add_button, self.remove_button)),
                              ("On the toolbar, left to right", self.chosen), (None, (self.up_button, self.down_button))):
            col = QVBoxLayout()
            if title:
                col.addWidget(QLabel(title))
                col.addWidget(widget)
            else:
                col.addStretch()
                for b in widget:
                    col.addWidget(b)
                col.addStretch()
            columns.addLayout(col, 1 if title else 0)
        note = QLabel("The toolbar changes as you go. What is left off is still in the menus, and its\n"
                      "shortcut still works. Open and the menu button always stay.")
        note.setForegroundRole(QPalette.PlaceholderText)
        foot = QHBoxLayout()
        foot.addWidget(note, 1)
        foot.addWidget(self.reset_button, 0, Qt.AlignBottom)
        lay = QVBoxLayout(group)
        lay.addLayout(columns)
        lay.addLayout(foot)
        self._layout = None
        self._fill_lists(toolbar_layout())
        self.available.itemDoubleClicked.connect(lambda _: self.add_item())
        self.chosen.itemDoubleClicked.connect(lambda _: self.remove_item())
        for lst in (self.available, self.chosen):
            lst.itemSelectionChanged.connect(self._toolbar_buttons)
            # A drag between or within the lists changes their rows; once Qt has finished
            # with it, read the result off the right-hand list and put both lists in order.
            for sig in (lst.model().rowsInserted, lst.model().rowsRemoved, lst.model().rowsMoved):
                sig.connect(self._lists_changed)
        self._sync_soon = QTimer(self, singleShot=True, interval=0, timeout=self._lists_dragged)
        return group

    def _list_item(self, key):
        icon = self.icons.get(key)
        if key != DIVIDER and (icon is None or icon.isNull()):
            blank = QPixmap(18, 18)           # no icon of its own (the page number box): keep its name in line
            blank.fill(Qt.transparent)
            icon = QIcon(blank)
        it = QListWidgetItem(icon or QIcon(), "—  Divider  —" if key == DIVIDER else TOOLBAR_ITEMS[key])
        it.setData(Qt.UserRole, key)
        if key == "pages":
            it.setToolTip("Delete Pages, Copy Pages to New PDF and Insert Pages from File")
        elif key in TOOLBAR_LOCKED:
            it.setToolTip("Always on the toolbar; it can be moved")
        return it

    def _fill_lists(self, layout, select=None):
        """Show this layout in the two lists, and (if it is a change) make it the toolbar.
        `select` is the row of the right-hand list to leave selected."""
        layout = clean_layout(layout)
        self._filling = True
        self.chosen.clear()
        for key in layout:
            self.chosen.addItem(self._list_item(key))
        self.available.clear()
        self.available.addItem(self._list_item(DIVIDER))       # always there: as many as are wanted
        for key in TOOLBAR_ALL:
            if key != DIVIDER and key not in layout:
                self.available.addItem(self._list_item(key))
        if select is not None and self.chosen.count():
            self.chosen.setCurrentRow(max(0, min(select, self.chosen.count() - 1)))
        self._filling = False
        self._toolbar_buttons()
        if self._layout is not None and layout != self._layout:
            settings().setValue("toolbar/layout", ",".join(layout))
            self.toolbar_changed.emit()
        self._layout = layout

    def toolbar_keys(self):
        return list(self._layout)

    def _lists_changed(self, *_):
        if not self._filling:
            self._sync_soon.start()

    def _lists_dragged(self):
        keys = self.chosen.keys()
        row = self.chosen.currentRow()
        for key in TOOLBAR_LOCKED:            # dragged off: it goes back where it was
            if key not in keys:
                keys.insert(min(self._layout.index(key), len(keys)), key)
        self._fill_lists(keys, select=row if self.chosen.hasFocus() else None)

    def _toolbar_buttons(self):
        row, n = self.chosen.currentRow(), self.chosen.count()
        on = self.chosen.currentItem() if self.chosen.selectedItems() else None
        self.add_button.setEnabled(bool(self.available.selectedItems()))
        self.remove_button.setEnabled(bool(on) and on.data(Qt.UserRole) not in TOOLBAR_LOCKED)
        self.up_button.setEnabled(bool(on) and row > 0)
        self.down_button.setEnabled(bool(on) and row < n - 1)
        self.reset_button.setEnabled(self.chosen.keys() != TOOLBAR_DEFAULT)

    def add_item(self):
        """Put the item selected on the left onto the toolbar: after the one selected there, or at the end."""
        it = self.available.currentItem() if self.available.selectedItems() else None
        if not it:
            return
        keys = self.chosen.keys()
        at = self.chosen.currentRow() + 1 if self.chosen.selectedItems() else len(keys)
        keys.insert(at, it.data(Qt.UserRole))
        self._fill_lists(keys, select=at)

    def remove_item(self):
        it = self.chosen.currentItem() if self.chosen.selectedItems() else None
        if not it or it.data(Qt.UserRole) in TOOLBAR_LOCKED:
            return
        keys, row = self.chosen.keys(), self.chosen.currentRow()
        del keys[row]
        self._fill_lists(keys, select=row)

    def move_item(self, step):
        keys, row = self.chosen.keys(), self.chosen.currentRow()
        to = row + step
        if not self.chosen.selectedItems() or not 0 <= to < len(keys):
            return
        keys.insert(to, keys.pop(row))
        self._fill_lists(keys, select=to)

    def reset_toolbar(self):
        self._fill_lists(TOOLBAR_DEFAULT)

    def reject(self):
        s = settings()
        for key, was in self._toolbar_was.items():
            s.remove(key) if was is None else s.setValue(key, was)
        self.toolbar_changed.emit()
        super().reject()

    def _update(self):
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(parse_zoom(self.zoom.currentText()) is not None)

    def accept(self):
        choice = parse_zoom(self.zoom.currentText())
        if choice is None:
            return
        settings().setValue("view/default_zoom", zoom_text(*choice))
        settings().setValue("tools/open_with", self.tool.currentData())
        settings().setValue("view/remember", self.remember.isChecked())
        from . import updates
        if updates.FLATPAK_ID:
            settings().setValue(updates.AUTOMATIC, self.auto_update.isChecked())
        if not self.remember.isChecked():
            forget_views()      # nothing kept that the user has said not to keep
        super().accept()


# --- terms of use -----------------------------------------------------------------------------------------------
# The user accepts kosmospdf/terms.txt (no warranty, use at your own risk) before the
# program can be used: it shows them at its first start, on every system, and the Windows
# installer shows them too. Change TERMS_VERSION when the text changes materially, and
# everyone is asked again.
TERMS_VERSION = "2026-10-31"
TERMS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "terms.txt")


def terms_text():
    with open(TERMS_PATH, encoding="utf-8") as f:
        return f.read()


def terms_accepted(s=None):
    return (s or settings()).value("terms/accepted") == TERMS_VERSION


def accept_terms(s=None):
    (s or settings()).setValue("terms/accepted", TERMS_VERSION)


class TermsDialog(QDialog):
    """The terms, with a box to tick before "I agree" can be chosen; "Quit" otherwise."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Before you use Kosmos PDF")
        self.setModal(True)
        self.resize(640, 560)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setPlainText(terms_text())
        self.text.setProperty("field", True)
        self.agree = QCheckBox("I have read these terms, and I agree to them")
        self.buttons = QDialogButtonBox()
        self.ok = self.buttons.addButton("I agree", QDialogButtonBox.AcceptRole)
        self.quit = self.buttons.addButton("Quit", QDialogButtonBox.RejectRole)
        self.ok.setEnabled(False)
        self.agree.toggled.connect(self.ok.setEnabled)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        lead = QLabel("Kosmos PDF comes with no warranty, and you use it at your own risk. "
                      "Please read these terms; the program can be used once you agree to them.")
        lead.setWordWrap(True)
        lay = QVBoxLayout(self)
        lay.addWidget(lead)
        lay.addWidget(self.text, 1)
        lay.addWidget(self.agree)
        lay.addWidget(self.buttons)

    def accept(self):
        accept_terms()
        super().accept()


def ocrmypdf_available():
    return shutil.which("ocrmypdf") is not None
