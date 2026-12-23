"""Printing: the system's print dialog, then each page drawn by MuPDF at the printer's
resolution (up to PRINT_DPI), so annotations, highlights, typewriter notes and exhibit
labels print just as they look on screen."""
import os
import re
import stat
import sys
import tempfile

import pymupdf as fitz
from PySide6.QtCore import QMarginsF, QRectF, Qt
from PySide6.QtGui import QImage, QPageLayout, QPageRanges, QPainter
from PySide6.QtPrintSupport import QAbstractPrintDialog, QPrintDialog, QPrintEngine, QPrinter
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QHBoxLayout, QMessageBox, QProgressDialog

from .core import claim_store

PRINT_DPI = 300     # enough for crisp text and scans, without each page taking a great deal of memory

_printer = None     # kept between prints, so the printer and settings chosen last time are offered again


def printer():
    global _printer
    if _printer is None:
        _printer = QPrinter(QPrinter.HighResolution)
    return _printer


def chosen_pages(p, count, current, selected):
    """The page indexes (from 0) that the print dialog's choices on printer p call for."""
    rng = p.printRange()
    if rng == QPrinter.CurrentPage:
        return [current]
    if rng == QPrinter.Selection and selected:
        return list(selected)
    if rng == QPrinter.PageRange:
        ranges = p.pageRanges()
        if not ranges.isEmpty():
            return [i for i in range(count) if ranges.contains(i + 1)]
        lo, hi = max(1, p.fromPage()), min(count, p.toPage() or count)
        return list(range(lo - 1, hi))
    return list(range(count))


# Where Qt keeps the options for CUPS, as [name, value, name, value, …] (its private PPK_CupsOptions).
CUPS_OPTIONS = QPrintEngine.PrintEnginePropertyKey(0xfe00)


def take_cups_pages(engine, count):
    """The page indexes typed in the print dialog's "Pages" box, or None if it wasn't used.
    Qt says "all pages" then, and leaves the pages to CUPS, to pick out of the whole document
    once it has been sent. Here only those pages are drawn and sent, so they are taken out of
    the options, or CUPS would pick again from among them; and the choice of odd or even pages
    with them, which goes by the document's page numbers. None, too, where there is no CUPS."""
    options = engine.property(CUPS_OPTIONS)
    if not isinstance(options, (list, tuple)):
        return None
    pairs = list(zip(options[::2], options[1::2]))
    ranges = QPageRanges.fromString(dict(pairs).get("page-ranges", ""))
    if ranges.isEmpty():
        return None
    parity = {"odd": (1,), "even": (0,)}.get(dict(pairs).get("page-set"), (0, 1))
    engine.setProperty(CUPS_OPTIONS, [s for pair in pairs if pair[0] not in ("page-ranges", "page-set") for s in pair])
    return [i for i in range(count) if ranges.contains(i + 1) and (i + 1) % 2 in parity]


def take_page_set(engine):
    """Which pages the dialog's choice of odd or even pages leaves, as remainders by two, taken
    out of what CUPS is told (as in take_cups_pages). CUPS counts pages as they are sent, which
    comes out wrong when they are sent last page first."""
    options = engine.property(CUPS_OPTIONS)
    if not isinstance(options, (list, tuple)):
        return (0, 1)
    pairs = list(zip(options[::2], options[1::2]))
    parity = {"odd": (1,), "even": (0,)}.get(dict(pairs).get("page-set"))
    if parity is None:
        return (0, 1)
    engine.setProperty(CUPS_OPTIONS, [s for pair in pairs if pair[0] != "page-set" for s in pair])
    return parity


def open_files():
    """The names of the files this process has open (on Linux; elsewhere none)."""
    names = set()
    try:
        for fd in os.listdir("/proc/self/fd"):
            try:
                names.add(os.readlink(f"/proc/self/fd/{fd}"))
            except OSError:
                pass
    except OSError:
        pass
    return names


def job_files(p, before):
    """The file the job on printer p is being written to, in a list: the one the user chose,
    or the temporary one Qt hands to CUPS at the end, named by CUPS in hexadecimal and opened
    since open_files() gave before. Empty where there is no telling."""
    if p.outputFileName():
        found = [os.path.realpath(p.outputFileName())]
    else:
        found = [f for f in open_files() - before if re.fullmatch(r"[0-9a-f]{8,}", os.path.basename(f))
                 and os.path.dirname(f) in {os.path.realpath(d) for d in (tempfile.gettempdir(), "/tmp")}]
    return [f for f in found if os.path.isfile(f)]


def call_off(p, before):
    """Stop the job on printer p being printed. abort() does it on Windows, but does nothing
    in Qt's printing on Linux, where ending the painter would send the pages drawn so far. So
    the job's file is removed first: CUPS then finds nothing to print, and drops the job. A
    PDF being printed to a file is not left behind half done either."""
    files = job_files(p, before)
    p.abort()
    for f in files:
        try:
            os.remove(f)
        except OSError:
            pass


def disk_full(files):
    for f in files:
        try:
            s = os.statvfs(f)
            if s.f_blocks and s.f_bavail * s.f_frsize < 1 << 20:
                return True
        except (OSError, AttributeError):       # (no statvfs on Windows)
            pass
    return False


def complete(path):
    """Whether the PDF printed to path was written to its end; Qt doesn't say if it wasn't."""
    try:
        if stat.S_ISFIFO(os.stat(path).st_mode):
            return True                 # a pipe can't be read back
        with open(path, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 1024))
            return b"%%EOF" in f.read(1024)
    except OSError:
        return False


NOT_WRITTEN = "The pages could not be written. The disk may be full."


def print_pages(p, doc, pages, progress=None):
    """Print the given pages of the fitz document doc on printer p. Each page is printed at
    its actual size if it fits within the printable area, and otherwise shrunk to fit,
    centred, and turned a quarter-turn when that suits the paper better (a landscape page
    on portrait paper). progress(n), if given, is called before each page and returns False
    to cancel. True if every page was sent to the printer, False if it was cancelled or the
    printer could not be started. Anything that goes wrong on the way is raised, and then, as
    when it is cancelled, nothing is printed."""
    p.setFullPage(False)
    # As small as the printer allows (Qt keeps them to its minimum), so nothing is shrunk more than it must be.
    p.setPageMargins(QMarginsF(0, 0, 0, 0), QPageLayout.Point)
    before = open_files()
    painter = QPainter()
    if not painter.begin(p):
        return False
    painter.setRenderHint(QPainter.SmoothPixmapTransform)
    gray = p.colorMode() == QPrinter.GrayScale
    res = p.resolution()
    area = QRectF(p.pageRect(QPrinter.DevicePixel))
    area.moveTo(0, 0)                  # the painter's origin is the printable area's corner
    try:
        for n, i in enumerate(pages):
            if progress and not progress(n):
                call_off(p, before)
                return False
            if n and not p.newPage():
                raise OSError(NOT_WRITTEN)
            page = doc[i]
            w_pt, h_pt = page.rect.width, page.rect.height
            turn = (w_pt > h_pt) != (area.width() > area.height()) and abs(w_pt - h_pt) > 1
            if turn:
                w_pt, h_pt = h_pt, w_pt
            # device pixels per point, at actual size, then shrunk if the page doesn't fit
            scale = min(res / 72, area.width() / w_pt, area.height() / h_pt)
            target = QRectF(0, 0, w_pt * scale, h_pt * scale)
            target.moveCenter(area.center())
            zoom = min(scale, PRINT_DPI / 72)
            m = fitz.Matrix(zoom, zoom)
            if turn:
                m.prerotate(-90)        # its top to the left, as printers turn landscape pages
            claim_store(doc)
            pix = page.get_pixmap(matrix=m, alpha=False, colorspace=fitz.csGRAY if gray else fitz.csRGB)
            img = QImage(pix.samples, pix.width, pix.height, pix.stride,
                         QImage.Format_Grayscale8 if gray else QImage.Format_RGB888)
            painter.drawImage(target, img)
            del img, pix
        if not p.outputFileName() and disk_full(job_files(p, before)):
            raise OSError(NOT_WRITTEN)
    except BaseException:
        call_off(p, before)
        raise
    finally:
        ended = painter.end()
    # A file the pages went to is a PDF here whatever format the printer says: with a printer installed,
    # Qt's dialog turns a PDF printer into the system's, which on Linux still writes a PDF to the file named.
    to_file = p.outputFileName() if p.outputFormat() == QPrinter.PdfFormat or sys.platform != "win32" else ""
    if not ended or (to_file and not complete(to_file)):
        call_off(p, before)
        raise OSError(NOT_WRITTEN)
    return True


def private_copy(doc):
    """A copy of the document to print from, so that nothing done to it meanwhile (an edit, its
    tab closed) reaches the pages still to be printed. None if it can't be copied."""
    try:
        copy = fitz.open("pdf", doc.tobytes())
        if not copy.needs_pass and copy.page_count == doc.page_count:
            return copy
    except Exception:       # a damaged file that can be shown but not written out, or no memory for it
        pass
    return None


def arrange_dialog(dlg):
    """Qt's own print dialog (Linux), rearranged: its options (copies, page range and so on)
    always shown, without the Options button that hides them, and Cancel at the left, away
    from Print. On Windows the system's own dialog is shown instead, and this changes nothing."""
    box = dlg.findChild(QDialogButtonBox)
    if box is None:
        return
    keep = (box.button(QDialogButtonBox.Ok), box.button(QDialogButtonBox.Cancel))
    for b in box.buttons():
        if b not in keep:              # "Options >>": open the options, then take the button away
            b.click()
            box.removeButton(b)
            b.deleteLater()
    cancel = keep[1]
    layout = dlg.layout()
    if cancel is None or layout is None or layout.indexOf(box) < 0:
        return
    box.removeButton(cancel)
    cancel.clicked.connect(dlg.reject)
    row = QHBoxLayout()
    i = layout.indexOf(box)
    layout.removeWidget(box)
    row.addWidget(cancel)
    row.addStretch()
    row.addWidget(box)
    layout.insertLayout(i, row)


def print_dialog(parent, doc, title, current=0, selected=()):
    """Show the print dialog for the fitz document doc, then print what was chosen, with a
    progress window that can cancel it. selected: the pages chosen in the page panel, offered
    as "Selection" when there are any. True if it printed, False if cancelled or if it failed
    part-way (the user has been told), None if the printer could not be started."""
    global _printer
    p = printer()
    p.setDocName(title)
    count = doc.page_count
    dlg = QPrintDialog(p, parent)
    dlg.setWindowTitle("Print")
    dlg.setOption(QAbstractPrintDialog.PrintPageRange, True)
    dlg.setOption(QAbstractPrintDialog.PrintCurrentPage, True)
    dlg.setOption(QAbstractPrintDialog.PrintSelection, bool(selected))
    dlg.setOption(QAbstractPrintDialog.PrintCollateCopies, True)
    dlg.setMinMax(1, count)
    p.setFromTo(1, count)
    p.setPrintRange(QPrinter.Selection if len(selected) > 1 else QPrinter.AllPages)
    arrange_dialog(dlg)
    if dlg.exec() != QPrintDialog.Accepted:
        return False
    pages = take_cups_pages(p.printEngine(), count)
    if pages is None:
        pages = [i for i in chosen_pages(p, count, current, selected) if 0 <= i < count]
    if p.pageOrder() == QPrinter.LastPageFirst:      # "Reverse": Qt only notes the choice, and CUPS isn't told
        parity = take_page_set(p.printEngine())
        pages = [i for i in reversed(pages) if (i + 1) % 2 in parity]
    if not pages:
        return False
    copy = private_copy(doc)
    bar = QProgressDialog("Sending pages to the printer…", "Cancel", 0, len(pages), parent)
    bar.setWindowTitle("Print")
    bar.setWindowModality(Qt.WindowModal)
    bar.setMinimumDuration(500 if copy else 0)       # without a copy, it keeps the user from the document at once

    def progress(n):
        bar.setValue(n)
        bar.setLabelText(f"Sending page {n + 1} of {len(pages)} to the printer…")
        QApplication.processEvents()
        return not bar.wasCanceled()

    QApplication.setOverrideCursor(Qt.BusyCursor)
    try:
        if not print_pages(p, copy or doc, pages, progress):
            return False if bar.wasCanceled() else None
        return True
    except Exception as exc:
        failed = str(exc)
        if isinstance(exc, OSError):    # Qt's printer goes on failing after one failed write: the next print gets a new one
            _printer = None
    finally:
        QApplication.restoreOverrideCursor()
        bar.close()
        if copy:
            copy.close()
            fitz.TOOLS.store_shrink(100)        # nothing of the copy is left for another document to find (see claim_store)
    QMessageBox.warning(parent, "Print", f"{title} was not printed:\n{failed}")
    return False
