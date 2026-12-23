"""Document model and helpers shared by the rest of the app.

PyMuPDF reports text and annotation coordinates in the page's *unrotated*
space; what the user sees is the rotated page. Convert with
``page.derotation_matrix`` (screen -> PDF) and ``page.rotation_matrix``
(PDF -> screen).
"""
import collections
import contextlib
import itertools
import os
import re
import secrets
import shutil
import struct
import tempfile
import time

import pymupdf as fitz
import shiboken6
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QMimeData, QObject, Signal
from PySide6.QtGui import QImageIOHandler, QImageReader, QTransform

MIME_PAGES = "application/x-kosmospdf-pages"    # PDF bytes of the dragged/copied pages
MIME_SOURCE = "application/x-kosmospdf-source"  # "pid:doc_uid:i,j,k" so a drop knows where pages came from
MIME_TAB = "application/x-kosmospdf-tab"        # "pid:id(DocTab)" for dragging tabs between windows

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp", ".jxr", ".pnm", ".pbm", ".pgm", ".ppm"}
PAGE_SIZES = {
    "Letter": (612, 792),
    "Legal": (612, 1008),
    "A4": (595, 842),
}
UNDO_LIMIT = 20
PASSWORD_LIMIT = 40       # the longest password PyMuPDF will protect a file with
SCAN_IMAGE_SHARE = 0.25   # images covering this much of a page, with no text, look like a scan


REDACT_MARK = (0.66, 0.29, 0.36)   # mauve, as the bar shown while redacting
# How redacted areas look in a redacted copy: black boxes, white boxes with a thin black
# border, or light grey boxes. (name: (fill, border colour or None))
REDACT_STYLES = {"black": ((0, 0, 0), None), "white": ((1, 1, 1), (0, 0, 0)), "grey": ((0.82, 0.82, 0.82), None)}


def mark_redaction(page, rect):
    """Mark rect on page for redaction. Once redactions are applied, the content under
    it is removed and a box left in its place (see PdfDocument.redacted_copy). Until then
    the mark is drawn lightly: a faint mauve outline, without the red box and cross MuPDF draws by default
    (Kosmos PDF lays a see-through wash over it as well; see PageView.paint_overlays)."""
    a = page.add_redact_annot(fitz.Rect(rect), fill=(0, 0, 0))
    a.set_colors(stroke=REDACT_MARK)
    a.set_opacity(0.45)
    a.update(cross_out=False)
    return a


_store_doc = None    # id() of the document whose images and colour spaces MuPDF's store holds


def claim_store(doc):
    """Call before drawing or reading the content of a page of doc (get_pixmap, get_text,
    search_for, get_image_info, apply_redactions, bake). MuPDF keeps decoded images and
    colour spaces in one store for every open document, and looks a colour space up by how
    it is written in the file: [/Indexed /DeviceRGB 255 5 0 R] in one document finds the
    palette another document loaded under the same words, although "5 0 R" is a different
    object there. Scans from one source number their objects alike, so with two of them
    open a page would be drawn in the other file's palette, typically black or dark grey
    with the text barely showing. So the store only ever holds one document's objects: it
    is emptied whenever a different document is about to be read. The cost is decoding a
    page's images again after switching tabs, and only for pages not already rendered."""
    global _store_doc
    if _store_doc != id(doc):
        fitz.TOOLS.store_shrink(100)
        _store_doc = id(doc)


def annot_of(page, xref):
    """The annotation of page with this object number, or None if it has none such now
    (it was deleted, or the document has been replaced since the number was noted)."""
    try:
        return page.load_annot(xref)
    except Exception:
        return None


def in_portal(path):
    """Whether the path is one the desktop's document portal has lent to the sandboxed app
    (the Flatpak, for a file outside the home folder: a USB stick, /mnt). Only that one
    name is real there: another name written beside it, a temporary file or the same
    name with ".pdf" added, is accepted and then quietly thrown away."""
    # (Inside the sandbox /run/user/<uid>/doc is a link to /run/flatpak/doc.)
    lent = re.compile(r"/run/(?:user/\d+|flatpak)/doc/")
    return bool(lent.match(os.path.abspath(path)) or lent.match(os.path.realpath(path)))


def disk_stamp(path):
    """What tells a file from a later version of it: its size and when it was written."""
    try:
        st = os.stat(path)
        return st.st_size, st.st_mtime_ns
    except OSError:
        return None


def _covers(area, rect):
    """Whether a marked area really lies over rect, not merely against its edge. A mark made
    from a line of text is as tall as the font's box, which reaches a little into the lines
    above and below; that much overlap is not the user marking those lines."""
    both = fitz.Rect(area) & fitz.Rect(rect)
    if both.is_empty:
        return False
    return (both.height > 0.25 * min(area.height, rect.height) and both.width > 0.25 * min(area.width, rect.width, 2))


def _chars(page):
    """Every character on the page, in the order of its content: (character, box, the way its line runs)."""
    raw = page.get_text("rawdict", flags=fitz.TEXT_PRESERVE_WHITESPACE | fitz.TEXT_PRESERVE_LIGATURES)
    return [(ch["c"], fitz.Rect(ch["bbox"]), line.get("dir", (1, 0)), n)
            for n, line in enumerate(ln for block in raw.get("blocks", []) for ln in block.get("lines", []))
            for span in line.get("spans", []) for ch in span.get("chars", [])]


def _marked_text(page, areas):
    """The text under the marked areas: every character whose middle is inside one. Returns
    small rects through the middles of those characters, one for each run of them along a
    line, and the text that should be left. A redaction with these rects removes those
    characters and no others. MuPDF removes any character whose box a redaction touches at
    all, and the boxes of neighbouring lines overlap, so redacting with the areas
    themselves would take text from the lines above and below."""
    spots, kept = [], []
    run = line = None                   # the run of marked characters being gathered, and its line
    for c, box, (dx, dy), n in _chars(page):
        mid = fitz.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
        half = max(0.3, 0.2 * min(box.width, box.height))
        spot = fitz.Rect(mid.x - half, mid.y - half, mid.x + half, mid.y + half)
        if not any(a.contains(mid) for a in areas):
            run = None
            kept.append((c, box.tl))
        elif run is not None and line == n and (abs(dy) < 0.01 or abs(dx) < 0.01):
            run = spots[-1] = run | spot        # one strip through the middle of the run
        else:
            run, line = spot, n
            spots.append(run)
    return spots, kept


def _text_now(page):
    return "".join(c for c, _, _, _ in _chars(page))


def _tokens(stream):
    """A page's content split into its tokens, as [kind, bytes] pairs that join back into
    the same bytes: "ws" (space and comments), "str", "num", "name", "mark" (brackets), "op"
    and "raw" (the data of an inline image)."""
    out, i, n = [], 0, len(stream)
    edge = b" \t\r\n\f\0()<>[]/%"
    while i < n:
        c = stream[i:i + 1]
        j = i + 1
        if c in b" \t\r\n\f\0%":
            kind = "ws"
            j = i
            while j < n and stream[j:j + 1] in b" \t\r\n\f\0%":
                if stream[j:j + 1] == b"%":
                    while j < n and stream[j:j + 1] not in b"\r\n":
                        j += 1
                else:
                    j += 1
        elif c == b"(":
            kind, depth = "str", 1
            while j < n and depth:
                d = stream[j:j + 1]
                j += 2 if d == b"\\" else 1
                depth += (d == b"(") - (d == b")")
        elif c == b"<" and stream[j:j + 1] != b"<":
            kind = "str"
            j = stream.find(b">", i) + 1 or n
        elif c in b"<>[]":
            kind = "mark"
            j += stream[j:j + 1] == c and c in b"<>"
        else:
            while j < n and stream[j:j + 1] not in edge:
                j += 1
            word = stream[i:j]
            kind = "name" if c == b"/" else "num" if re.fullmatch(rb"[+-]?(\d+\.?\d*|\.\d+)", word) else "op"
            if word == b"ID":             # an inline image: its data runs to the EI that ends it
                out.append([kind, word])
                end = re.compile(rb"\sEI(?=[\s\[\]()<>/%]|$)").search(stream, j)
                i, j, kind = j, end.start() if end else n, "raw"
        out.append([kind, stream[i:j]])
        i = j
    return out


def _without_alternatives(stream):
    """A content stream without the text that stands in for what it shows, written into the
    stream itself: /ActualText, /Alt and /E (what an abbreviation stands for)."""
    if not stream or not re.search(rb"/(?:ActualText|Alt|E)[\s(<]", stream):
        return stream
    out, tokens, at = [], _tokens(stream), 0
    while at < len(tokens):
        if tokens[at][0] == "name" and tokens[at][1] in (b"/ActualText", b"/Alt", b"/E"):
            after = next((n for n in range(at + 1, len(tokens)) if tokens[n][0] != "ws"), at)
            if tokens[after][0] == "str":
                at = after + 1
                continue
        out.append(tokens[at][1])
        at += 1
    return b"".join(out)


def _shows(tokens):
    """The operations in a page's tokens that show text from an array of strings and
    adjustments (TJ): for each, what it says and the positions of its strings and numbers."""
    found, start = [], 0
    for at, (kind, word) in enumerate(tokens):
        if kind == "op":
            if word == b"TJ":
                found.append((b" ".join(w for k, w in tokens[start:at + 1] if k != "ws"),
                              [n for n in range(start, at) if tokens[n][0] in ("str", "num")]))
            start = at + 1
    return found


def _places(page):
    """Where each visible character on the page stands, in the order of its content."""
    return [(c, box.tl) for c, box, _, _ in _chars(page) if not c.isspace()]


def _close_up(page, kept, shown):
    """Put the text after each removed word back where it was. Where MuPDF takes characters
    out of an array of strings it leaves an adjustment for their width, and (MuPDF 1.28)
    that adjustment is short by the width of the first of them: the rest of the line moves
    left by one character, and the next word's first letter can end up under the box.
    `kept` is where every remaining character stood before, `shown` the text-showing
    operations the page had then; an operation that isn't among those is one the redaction
    rewrote. Each adjustment made here is measured, and undone unless it puts the first
    out-of-place character back exactly and moves none before it."""
    doc = page.parent
    kept = [k for k in kept if not k[0].isspace()]

    def wrong():
        """The first character not where it was, and how far off; -1 if all are in place."""
        now = _places(page)
        if [c for c, _ in now] != [c for c, _ in kept]:
            return None, None
        for n, ((_, was), (_, at)) in enumerate(zip(kept, now)):
            if abs(at.x - was.x) > 0.25 or abs(at.y - was.y) > 0.25:
                return n, at
        return -1, None

    def put(xref, tokens):
        doc.update_stream(xref, b"".join(w for _, w in tokens))

    tries = 0
    done = set()                        # the strings an adjustment has been settled before
    while tries < 400:
        n, at = wrong()
        if n is None or n < 0:
            break
        fixed = False
        for xref in page.get_contents():
            original = doc.xref_stream(xref)
            tokens = _tokens(original)
            before = collections.Counter(shown)
            for said, items in _shows(tokens):
                if before[said] > 0:                # untouched by the redaction
                    before[said] -= 1
                    continue
                for a, b in zip([None] + items, items):
                    if tokens[b][0] != "str" or (xref, b) in done or tries >= 400:
                        continue
                    tries += 1
                    number = a is not None and tokens[a][0] == "num"

                    def adjusted(by):
                        new = [list(t) for t in tokens]
                        if number:
                            new[a][1] = b"%.4f" % (float(tokens[a][1]) + by)
                        else:
                            new.insert(b, ["num", b"%.4f" % by])
                        return new
                    put(xref, adjusted(-1000))
                    n2, moved = wrong()
                    step = (moved - at) if n2 == n else None
                    if step is None or abs(step) < 0.5:
                        put(xref, tokens)               # not the adjustment before this character
                        continue
                    need = kept[n][1] - at
                    by = -1000 * (need.x * step.x + need.y * step.y) / (step.x ** 2 + step.y ** 2)
                    put(xref, adjusted(by))
                    n3, _ = wrong()
                    if n3 is not None and (n3 < 0 or n3 > n):
                        done.add((xref, b if number else b + 1))
                        fixed = True
                        break
                    put(xref, tokens)
                if fixed:
                    break
            if fixed:
                break
        if not fixed:
            break


def _marked_drawings(page, areas):
    """The boxes of the line art that is at least half under the marked areas without being
    wholly under them: a signature whose flourish runs past the box drawn round it. MuPDF
    removes a drawing only when a redaction covers all of it, so these are redacted over
    their whole extent. A rule, table grid or background that an area merely crosses is
    mostly outside it, and is left alone."""
    found = []
    for d in page.get_drawings():
        box = fitz.Rect(d["rect"])
        grow = (d.get("width") or 0) / 2 + 1
        box = fitz.Rect(box.x0 - grow, box.y0 - grow, box.x1 + grow, box.y1 + grow)
        if any(a.contains(box) for a in areas):
            continue
        under = sum(abs(box & a) for a in areas)
        if under >= 0.5 * abs(box):
            found.append(box)
    return found


def _redact(page, rects, fill, **what):
    for r in rects:
        page.add_redact_annot(r, fill=fill, cross_out=False)
    if rects:
        page.apply_redactions(**what)


def redact_page(page, areas, style="black"):
    """Remove for good what lies under the marked areas of a page, and leave a box in the
    given style over each. Text, the pixels of images, and line art go; so do annotations
    and form fields (a filled-in field, a signature drawn in ink, a stamp, a comment),
    which MuPDF's redaction leaves in place and which would show on top of the boxes."""
    NONE = dict(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE, text=fitz.PDF_REDACT_TEXT_NONE)
    doc = page.parent
    rotation = page.rotation
    page.set_rotation(0)        # on a page both turned and cropped, the boxes would be drawn in the wrong place
    try:
        for xref in [a.xref for a in page.annots()]:
            a = annot_of(page, xref)
            if a is not None and (a.type[0] == fitz.PDF_ANNOT_REDACT or any(_covers(r, a.rect) for r in areas)):
                page.delete_annot(a)
        for xref in [w.xref for w in page.widgets()]:
            w = next((w for w in page.widgets() if w.xref == xref), None)
            if w is not None and any(_covers(r, w.rect) for r in areas):
                for key in ("V", "DV", "AP", "RV"):       # the value, wherever else the field is referred to
                    doc.xref_set_key(xref, key, "null")
                page.delete_widget(w)
        # Text: only the characters under the areas.
        page.clean_contents()                 # the content in MuPDF's own form, to tell afterwards what the redaction rewrote
        shown = [said for xref in page.get_contents() for said, _ in _shows(_tokens(doc.xref_stream(xref) or b""))]
        spots, kept = _marked_text(page, areas)
        _redact(page, spots, False, **{**NONE, "text": fitz.PDF_REDACT_TEXT_REMOVE})
        if _text_now(page).split() != "".join(c for c, _ in kept).split():
            # Not exactly the marked characters went (MuPDF and the text as read here
            # disagree about this page): take everything the areas touch, as before.
            _redact(page, areas, False, **{**NONE, "text": fitz.PDF_REDACT_TEXT_REMOVE})
            kept = None
        # Line art mostly under an area goes whole.
        _redact(page, _marked_drawings(page, areas), False,
                **{**NONE, "graphics": fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED})
        if _marked_drawings(page, areas):
            _redact(page, areas, False, **{**NONE, "graphics": fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED})
        # Images (their pixels blanked) and the line art wholly under an area, and the boxes.
        _redact(page, areas, (0, 0, 0), images=fitz.PDF_REDACT_IMAGE_PIXELS,
                graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED, text=fitz.PDF_REDACT_TEXT_NONE)
        fill, border = REDACT_STYLES.get(style, REDACT_STYLES["black"])
        if style != "black":                  # the redaction itself leaves black boxes
            for r in areas:
                page.draw_rect(r, color=border, fill=fill, width=0.75 if border else 0)
        # Text that stands in for the page's content, written into the content itself.
        for xref in page.get_contents():
            stream = doc.xref_stream(xref)
            cleaned = _without_alternatives(stream)
            if cleaned != stream:
                doc.update_stream(xref, cleaned)
        if kept and spots:                    # last, as each pass above writes the page's text out again
            _close_up(page, kept, shown)
    finally:
        page.set_rotation(rotation)


def _pdf(doc):
    """The document as MuPDF's own functions take it, for what PyMuPDF has no call for."""
    return doc.this if isinstance(doc.this, fitz.mupdf.PdfDocument) else fitz.mupdf.PdfDocument(doc.this)


def _rename_key(doc, was, to):
    """Give an entry of the document's catalog another name. Returns whether there was one."""
    m = fitz.mupdf
    catalog = m.pdf_load_object(_pdf(doc), doc.pdf_catalog())
    val = m.pdf_dict_gets(catalog, was)
    if not val.m_internal:
        return False
    m.pdf_dict_puts(catalog, to, val)
    m.pdf_dict_dels(catalog, was)
    return True


def _forget_keys(obj):
    """Drop from a PDF object, and from every dictionary written inside it, what could repeat
    the page's content: replacement and alternative text, the metadata and private data other
    programs hang on pages and pictures, and files associated with them."""
    m = fitz.mupdf
    if m.pdf_is_array(obj):
        inside = [m.pdf_array_get(obj, n) for n in range(m.pdf_array_len(obj))]
    elif m.pdf_is_dict(obj):
        for key in ("ActualText", "Alt", "E", "Metadata", "PieceInfo", "AF"):
            val = m.pdf_dict_gets(obj, key)
            # (A font or picture may happen to be named "Alt" or "E" in a page's resources.)
            if val.m_internal and (m.pdf_is_string(val) or key in ("Metadata", "PieceInfo", "AF") or key == "Alt" and m.pdf_is_array(val)):
                m.pdf_dict_dels(obj, key)
        inside = [m.pdf_dict_get_val(obj, n) for n in range(m.pdf_dict_len(obj))]
    else:
        return
    for o in inside:
        if not m.pdf_is_indirect(o):         # (those are objects of their own, and come up by themselves)
            _forget_keys(o)


def forget_alternatives(doc):
    """Drop what a PDF keeps beside the pages that could repeat redacted content: the
    structure tree and the replacement and alternative text hung on it, the second copy of a
    form's values that an XFA form holds, other programs' metadata and private data, and each
    page's stored thumbnail picture."""
    m = fitz.mupdf
    catalog = doc.pdf_catalog()
    for key in ("StructTreeRoot", "MarkInfo", "NeedsRendering"):
        if doc.xref_get_key(catalog, key)[0] != "null":
            doc.xref_set_key(catalog, key, "null")
    pdf = _pdf(doc)
    form = m.pdf_dict_gets(m.pdf_load_object(pdf, catalog), "AcroForm")
    if m.pdf_is_dict(form):
        m.pdf_dict_dels(form, "XFA")         # (xref_set_key can't reach into a form that is an object of its own)
    for page in doc:
        if doc.xref_get_key(page.xref, "Thumb")[0] != "null":
            doc.xref_set_key(page.xref, "Thumb", "null")
    for xref in range(1, doc.xref_length()):
        try:
            text = doc.xref_object(xref, compressed=True)
        except Exception:
            continue
        if re.search(r"/(ActualText|Alt|E|Metadata|PieceInfo|AF)\b", text):
            _forget_keys(m.pdf_load_object(pdf, xref))
        # Content kept outside the pages' own: forms placed on a page, the look of annotations, patterns.
        if doc.xref_is_stream(xref) and re.search(r"/Subtype\s*/Form\b|/PatternType\s+1\b", text):
            stream = doc.xref_stream(xref)
            cleaned = _without_alternatives(stream)
            if cleaned != stream:
                doc.update_stream(xref, cleaned)


def is_signed(doc):
    """Whether the PDF carries a digital signature. Any save here rewrites the whole file,
    so the signature no longer vouches for it."""
    try:
        return doc.get_sigflags() > 0 and bool(doc.get_sigflags() & 1)
    except Exception:
        return False


def carried(doc):
    """What a document holds beside its pages that could repeat their content: whether it
    has properties (a title, an author, keywords), and how many bookmarks and attached files."""
    info = doc.metadata or {}
    props = any(info.get(k) for k in ("title", "author", "subject", "keywords")) or bool(doc.xref_xml_metadata())
    files = doc.embfile_count() + sum(1 for page in doc for _ in page.annots(types=[fitz.PDF_ANNOT_FILE_ATTACHMENT]))
    return props, len(doc.get_toc(simple=True)), files


def forget_carried(doc):
    """Drop those from a redacted copy. A title such as "Doe v. Roe - Complaint.docx", a
    bookmark naming a witness, or the unredacted original attached to the file would each
    give back what the redaction took out, and nothing on the pages shows they are there."""
    doc.set_metadata({})
    doc.del_xml_metadata()
    if doc.get_toc(simple=True):
        doc.set_toc([])
    for name in list(doc.embfile_names()):
        doc.embfile_del(name)
    for page in doc:
        for xref in [a.xref for a in page.annots(types=[fitz.PDF_ANNOT_FILE_ATTACHMENT])]:
            a = annot_of(page, xref)
            if a is not None:
                page.delete_annot(a)


def page_needs_ocr(page):
    """True for a page that looks like a scan with no text layer: no text that can be
    selected or searched, and an image covering a good part of the page. (A blank page,
    or one with only a small logo, doesn't need OCR.)"""
    claim_store(page.parent)
    if not page.get_images() or page.get_text("text").strip():
        return False
    # Added up, since some scanners store a page as several strips.
    covered = sum(abs(fitz.Rect(info["bbox"]) & page.rect) for info in page.get_image_info())
    return covered >= SCAN_IMAGE_SHARE * abs(page.rect)


def is_image(path):
    return os.path.splitext(path)[1].lower() in IMAGE_EXTS


# EXIF orientation -> (quarter turns clockwise, then mirrored left to right)
_TURNS = {2: (0, True), 3: (2, False), 4: (2, True), 5: (1, True), 6: (1, False), 7: (3, True), 8: (3, False)}


def _png_turn(data):
    """How a PNG says it should be turned to be upright (its eXIf chunk), or None."""
    try:
        at = 8
        while at + 8 <= len(data):
            size, kind = struct.unpack(">I4s", data[at:at + 8])
            if kind == b"IDAT":
                return None
            if kind == b"eXIf":
                exif = data[at + 8:at + 8 + size]
                e = "<" if exif[:2] == b"II" else ">"
                first, = struct.unpack(e + "I", exif[4:8])
                count, = struct.unpack(e + "H", exif[first:first + 2])
                for k in range(count):
                    tag, _, _, value = struct.unpack(e + "HHIH", exif[first + 2 + 12 * k:first + 12 + 12 * k])
                    if tag == 0x0112:
                        return _TURNS.get(value)
                return None
            at += 12 + size
    except (struct.error, IndexError):
        pass
    return None


def image_to_pdf(path, page_size="Letter"):
    """Return a PDF (fitz.Document) holding the image's page(s).

    page_size is a key of PAGE_SIZES (image fitted, orientation chosen to
    match) or "Image" to keep the image's own size at its stated resolution.
    Camera images are turned upright according to their EXIF orientation.
    """
    data = open(path, "rb").read()
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    if reader.imageCount() <= 1:
        img = reader.read()
        turn = _png_turn(data) if ext == "png" else None      # (Qt doesn't read a PNG's orientation)
        if turn and not img.isNull():
            quarter, mirror = turn
            if quarter:
                img = img.transformed(QTransform().rotate(90 * quarter))
            if mirror:
                img = img.mirrored(True, False)
            buf = QBuffer()
            buf.open(QIODevice.WriteOnly)
            img.save(buf, "PNG")
            data = bytes(buf.data())
        elif not img.isNull() and reader.transformation() != QImageIOHandler.TransformationNone:
            buf = QBuffer()
            buf.open(QIODevice.WriteOnly)
            img.save(buf, "JPEG", 92)
            data, ext = bytes(buf.data()), "jpg"
    try:
        with fitz.open(stream=data, filetype=ext) as img_doc:
            src = fitz.open("pdf", img_doc.convert_to_pdf())
    except Exception:
        # A kind of picture MuPDF doesn't read (WebP): Qt may, and hands it on as a PNG.
        img = QImageReader(path).read()
        if img.isNull():
            raise
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        img.save(buf, "PNG")
        with fitz.open(stream=bytes(buf.data()), filetype="png") as img_doc:
            src = fitz.open("pdf", img_doc.convert_to_pdf())
    if page_size not in PAGE_SIZES:
        return src
    out = fitz.open()
    w, h = PAGE_SIZES[page_size]
    for i, page in enumerate(src):
        landscape = page.rect.width > page.rect.height
        new = out.new_page(width=h if landscape else w, height=w if landscape else h)
        new.show_pdf_page(new.rect, src, i)
    return out


def load_any(path, page_size="Letter"):
    """Open a PDF or image file and return a fitz PDF document."""
    if is_image(path):
        return image_to_pdf(path, page_size)
    return open_pdf(open(path, "rb").read())


def open_pdf(data):
    """Open the bytes of a PDF. MuPDF goes by what the bytes are, whatever they are said to be:
    a web page or a picture saved under a .pdf name opens as a document that isn't a PDF, and
    asking that for its objects crashes the program."""
    doc = fitz.open(stream=data, filetype="pdf")
    if not doc.is_pdf:
        doc.close()
        raise ValueError("it is not a PDF.")
    return doc


def own_attributes(doc):
    """Write onto each page the size, crop, rotation and resources it takes from the page tree
    above it, and take them off the tree. A page moved or inserted beside others goes under
    their part of the tree, and would otherwise take on its size and rotation and lose its
    own fonts and pictures."""
    m = fitz.mupdf
    pdf = _pdf(doc)
    names = [m.pdf_new_name(k) for k in ("MediaBox", "CropBox", "Rotate", "Resources")]
    pages = []
    for i in range(doc.page_count):
        with contextlib.suppress(Exception):    # a damaged PDF may list a page that isn't there
            pages.append(m.pdf_load_object(pdf, doc.page_xref(i)))
    above = {}                              # the parts of the tree over the pages
    for page in pages:
        node = m.pdf_dict_gets(page, "Parent")
        while m.pdf_is_indirect(node) and m.pdf_is_dict(node) and m.pdf_to_num(node) not in above:
            above[m.pdf_to_num(node)] = node
            node = m.pdf_dict_gets(node, "Parent")
    if not any(m.pdf_dict_get(node, k).m_internal for node in above.values() for k in names):
        return
    for page in pages:
        for k in names:
            if not m.pdf_dict_get(page, k).m_internal:
                given = m.pdf_dict_get_inheritable(page, k)
                if given.m_internal:
                    m.pdf_dict_put(page, k, m.pdf_deep_copy_obj(given))
    for node in above.values():
        for k in names:
            m.pdf_dict_del(node, k)


def pages_mime(pdoc, pages):
    """Mime data carrying the given pages as a standalone PDF."""
    data = pdoc.extract_bytes(pages)
    mime = QMimeData()
    mime.setData(MIME_PAGES, QByteArray(data))
    mime.setData("application/pdf", QByteArray(data))
    mime.setData(MIME_SOURCE, QByteArray(f"{os.getpid()}:{pdoc.uid}:{','.join(map(str, pages))}".encode()))
    return mime


def parse_source(mime):
    """Return (doc_uid, pages) if the mime came from this process, else (None, None)."""
    if not mime.hasFormat(MIME_SOURCE):
        return None, None
    pid, uid, pages = bytes(mime.data(MIME_SOURCE)).decode().split(":")
    if int(pid) != os.getpid():
        return None, None
    return int(uid), [int(p) for p in pages.split(",") if p]


def mime_pdf_bytes(mime):
    for fmt in (MIME_PAGES, "application/pdf"):
        if mime.hasFormat(fmt):
            return bytes(mime.data(fmt))
    return None


def parse_da_fontsize(doc, annot, default=12.0):
    """Font size from a FreeText annotation's /DA string (e.g. '/Helv 12 Tf 0 g')."""
    kind, da = doc.xref_get_key(annot.xref, "DA")
    parts = da.strip("()").split()
    if "Tf" in parts:
        try:
            return float(parts[parts.index("Tf") - 1])
        except (ValueError, IndexError):
            pass
    return default


class NotPutBack(OSError):
    """A save failed part way, and so did putting the file back as it was."""


class PasswordTooLong(ValueError):
    """The password a file was opened with is longer than a save can protect it with. The
    message says what to do; PdfDocument.save(path, unprotected=True) saves it without one."""


class PdfDocument(QObject):
    """A PDF open in a tab, with snapshot-based undo.

    Every mutating operation calls checkpoint() first, which keeps a copy of
    the document bytes. That makes undo exact for every kind of edit at the
    cost of memory, which is fine for the documents a law office handles.
    """
    structure_changed = Signal()      # pages added/removed/reordered, or the whole doc replaced
    pages_changed = Signal(list)      # contents of these page indices changed
    modified_changed = Signal(bool)
    _uids = itertools.count(1)

    def __init__(self, doc=None, path=None, title=None):
        super().__init__()
        self.uid = next(self._uids)
        self.doc = doc if doc is not None else fitz.open()
        self.path = path
        self.title = title or (os.path.basename(path) if path else "Untitled")
        self.folder = os.path.dirname(path) if path else None   # where Save As starts
        # The password typed to open the file, and what it allowed: a save protects the
        # file again with the same (see save). "" for a file that opens without one but
        # restricts what may be done with it; None for a file with no protection.
        self.password = None
        self.permissions = None
        self.owner = False            # whether that password is the owner's (it lifts the file's restrictions)
        self.on_disk = disk_stamp(path) if path else None   # the file as last read or written here
        self._settlers = []           # see settle
        self._settling = False
        self.modified = False
        self.generation = 0           # bumped whenever cached renders may be stale wholesale
        self._versions = {}           # page xref -> edit counter, for render cache keys
        self._needs_ocr = {}          # page key -> page_needs_ocr(), so edits only recheck their pages
        self._undo, self._redo = [], []     # (bytes, state) each
        # Which state of the document this is, and which one is in the file: undoing back
        # to what was saved is not a change to save again.
        self._states = itertools.count(1)
        self._state = self._saved = 0

    # --- identity / caching -------------------------------------------------
    @property
    def page_count(self):
        return self.doc.page_count

    def key(self, i):
        xref = self.doc.page_xref(i)
        return (self.uid, self.generation, xref, self._versions.get(xref, 0))

    def touch(self, pages):
        for i in pages:
            xref = self.doc.page_xref(i)
            self._versions[xref] = self._versions.get(xref, 0) + 1

    def set_modified(self, value=True):
        if not value:
            self._saved = self._state
        elif self._state == self._saved:
            self._state = next(self._states)    # changed with no checkpoint: no longer what was saved
        if value != self.modified:
            self.modified = value
            self.modified_changed.emit(value)

    def display_name(self):
        return self.title + (" *" if self.modified else "")

    def needs_ocr(self, budget=None):
        """Whether any page looks like a scan without text. With a time budget in seconds,
        returns None if there wasn't time to look at every page; the pages already looked
        at are remembered, so the next call carries on from there."""
        start = time.monotonic()
        for i in range(self.page_count):
            k = self.key(i)
            if k not in self._needs_ocr:
                if budget is not None and time.monotonic() - start > budget:
                    return None
                self._needs_ocr[k] = page_needs_ocr(self.doc[i])
            if self._needs_ocr[k]:
                return True
        return False

    def settle(self):
        """Finish anything half done before the document is read or changed as a whole: a
        note still being typed is put on its page (the page view adds itself to _settlers).
        Without this a save would leave the note out, or write it hidden."""
        if self._settling:
            return
        self._settling = True
        try:
            for finish in list(self._settlers):
                try:
                    finish()
                except RuntimeError:
                    if shiboken6.isValid(getattr(finish, "__self__", self)):
                        raise               # the note couldn't be put on its page: not to be passed over
                    self._settlers.remove(finish)       # its view has been deleted
        finally:
            self._settling = False

    # --- undo ---------------------------------------------------------------
    def checkpoint(self):
        self.settle()
        self._undo.append((self.doc.tobytes(), self._state))
        del self._undo[:-UNDO_LIMIT]
        self._redo.clear()
        self._state = next(self._states)

    @contextlib.contextmanager
    def changing(self):
        """A checkpoint, and the change it is for: if that fails part way, the document and
        what can be undone and redone are put back as they were."""
        self.settle()
        before = self._undo[:], self._redo[:], self._state
        self.checkpoint()
        try:
            yield
        except BaseException:
            data = self._undo[-1][0]
            self._undo, self._redo, self._state = before
            self._swap(fitz.open("pdf", data))
            self.structure_changed.emit()
            raise

    def can_undo(self):
        return bool(self._undo)

    def can_redo(self):
        return bool(self._redo)

    def undo(self):
        self.settle()
        if self._undo:
            self._redo.append((self.doc.tobytes(), self._state))
            self._step(self._undo.pop())

    def redo(self):
        self.settle()
        if self._redo:
            self._undo.append((self.doc.tobytes(), self._state))
            self._step(self._redo.pop())

    def _step(self, to):
        data, state = to
        self.replace(data, checkpoint=False, state=state)

    def replace(self, data, checkpoint=True, state=None):
        """Swap in new document bytes (undo, OCR output, PDF/A output). state: the state
        these bytes are, when it is one the document has been in (undo and redo)."""
        new = open_pdf(data)                  # before anything else: bytes that aren't a PDF leave all as it was
        if checkpoint:
            self.checkpoint()
        self._swap(new)
        if state is None:
            self.set_modified(True)
        else:
            self._state = state
            if state == self._saved:
                self.set_modified(False)
            else:
                self.set_modified(True)
        self.structure_changed.emit()

    def _swap(self, new):
        self.doc.close()
        self.doc = new
        self.generation += 1
        self._versions.clear()
        self._needs_ocr.clear()

    # --- page operations ----------------------------------------------------
    def edited(self, pages):
        """Call after changing page contents in place (annotations, stamps)."""
        self.touch(pages)
        self.set_modified(True)
        self.pages_changed.emit(list(pages))

    def rotate(self, pages, delta):
        from .labels import fix_rotation       # (labels imports the dialogs, which import this module)
        with self.changing():
            for i in pages:
                page = self.doc[i]
                page.set_rotation((page.rotation + delta) % 360)
                fix_rotation(page)               # exhibit labels turn with it, so they still read upright
        self.edited(pages)

    def delete_pages(self, pages):
        if not pages:
            return
        with self.changing():
            self.doc.delete_pages(sorted(set(pages)))
        self.set_modified(True)
        self.structure_changed.emit()

    def move_pages(self, pages, dest):
        """Move pages so they sit before original index `dest`. Returns their new indices."""
        own_attributes(self.doc)         # (first, as reading every page corrects a wrong page count)
        pages = sorted(set(pages))
        moving = set(pages)
        before = [i for i in range(dest) if i not in moving]
        after = [i for i in range(dest, self.page_count) if i not in moving]
        order = before + pages + after
        if order == list(range(self.page_count)):
            return pages
        with self.changing():
            # One page at a time (not doc.select, which rebuilds the document's catalog and drops
            # its attachments, form, page labels and metadata).
            now = list(range(self.page_count))
            for at, i in enumerate(order):
                if now[at] != i:
                    was = now.index(i)
                    self.doc.move_page(was, at)
                    now.insert(at, now.pop(was))
        self.set_modified(True)
        self.structure_changed.emit()
        return list(range(len(before), len(before) + len(pages)))

    def extract_bytes(self, pages):
        self.settle()
        out = fitz.open()
        for i in pages:
            out.insert_pdf(self.doc, from_page=i, to_page=i)
        return out.tobytes(garbage=3, deflate=True)

    def insert_doc(self, src, at):
        """Insert all pages of fitz document `src` before index `at`. Returns new indices."""
        if src.is_encrypted:
            raise ValueError("it is protected by a password.")
        at = max(0, min(at, self.page_count))
        n = src.page_count
        if not n:
            return []
        with self.changing():
            own_attributes(self.doc)
            self.doc.insert_pdf(src, start_at=at if at < self.page_count else -1)
        self.set_modified(True)
        self.structure_changed.emit()
        return list(range(at, at + n))

    def insert_bytes(self, data, at):
        with open_pdf(data) as src:
            return self.insert_doc(src, at)

    def insert_blank(self, at):
        ref = self.doc[min(at, self.page_count - 1)].rect if self.page_count else fitz.paper_rect("letter")
        with self.changing():
            own_attributes(self.doc)
            self.doc.new_page(pno=at if at < self.page_count else -1, width=ref.width, height=ref.height)
        self.set_modified(True)
        self.structure_changed.emit()

    # --- redaction / flatten ------------------------------------------------
    def redaction_count(self):
        return sum(1 for page in self.doc for a in page.annots(types=[fitz.PDF_ANNOT_REDACT]))

    def redacted_copy(self, style="black"):
        """A new, unsaved document with everything marked for redaction removed, named
        "<title> - Redacted.pdf" for the same folder. This document is left as it is, so
        redacting never changes the original; and the copy has no undo history, so the
        removed content can't be brought back into it. Each redacted area is left as a box
        in the given style (see REDACT_STYLES). The copy also leaves out the document's
        properties, bookmarks and attached files (see forget_carried).

        Layers are left out while redacting, so that everything counts as showing: text on a
        layer that is turned off isn't found under a mark, and would stay in the file for
        anyone who turns the layer on. The copy then has its layers back, on or off as before."""
        self.settle()
        doc = fitz.open("pdf", self.doc.tobytes())
        layers = _rename_key(doc, "OCProperties", "KosmosLayers")
        if layers:
            doc = fitz.open("pdf", doc.tobytes())       # (which layers there are is read when a file is opened)
        claim_store(doc)
        redacted = False
        for page in doc:
            # The marks are read with the page unturned, as redact_page works on it: turned back by
            # PyMuPDF they come out in the wrong place on a page that has a scale of its own (UserUnit).
            rotation = page.rotation
            page.set_rotation(0)
            areas = [fitz.Rect(a.rect) for a in page.annots(types=[fitz.PDF_ANNOT_REDACT])]
            page.set_rotation(rotation)
            if areas:
                redact_page(page, areas, style)
                redacted = True
        if redacted:
            forget_alternatives(doc)
            forget_carried(doc)
        if layers:
            _rename_key(doc, "KosmosLayers", "OCProperties")
            doc = fitz.open("pdf", doc.tobytes())
        copy = PdfDocument(doc, title=f"{os.path.splitext(self.title)[0]} - Redacted.pdf")
        copy.folder = self.folder
        copy.password, copy.permissions, copy.owner = self.password, self.permissions, self.owner
        copy.set_modified(True)
        return copy

    def flatten(self):
        with self.changing():
            claim_store(self.doc)
            self.doc.bake(annots=True, widgets=True)
        self.generation += 1
        self.set_modified(True)
        self.structure_changed.emit()

    # --- saving -------------------------------------------------------------
    def _written(self):
        """A copy of the document to write out. The copy is what gets rewritten with garbage
        collection, never the open document: that renumbers its objects, and the page view
        and the caches keep those numbers (the selected annotation, each page's picture)."""
        self.settle()
        return fitz.open("pdf", self.doc.tobytes())

    def _check_reads_back(self, data):
        """Refuse to write a file that couldn't be opened again: a damaged PDF whose list of
        pages names one that isn't there can be read as it is, but not once it is rewritten."""
        with fitz.open("pdf", data) as back:
            if back.needs_pass:
                back.authenticate(self.password)
            for i in range(self.page_count):
                try:
                    back.load_page(i)
                except Exception:
                    try:
                        self.doc.load_page(i)
                    except Exception:
                        continue            # no worse than the file as it was opened
                    raise ValueError(f"This PDF is damaged: page {i + 1} is missing from it, and a file saved from it could not "
                                     "be opened again. Nothing was saved. Delete that page, then save.") from None

    @staticmethod
    def _copy_over(tmp, target):
        """Write tmp over a file that can't be replaced in one step. If that fails part way (a
        full disk, a stick pulled out), what was there before is put back."""
        def read():
            with open(target, "rb") as f:
                return f.read()

        def put(data):
            with open(target, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())        # on the disk itself, before the other copy is deleted
        try:
            old = read()
        except FileNotFoundError:
            old = None
        with open(tmp, "rb") as f:
            new = f.read()
        try:
            put(new)
        except BaseException as exc:
            try:
                if old is None:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(target)
                elif read() != old:
                    put(old)
            except OSError:
                raise NotPutBack(f"{exc}\nThe file that was there could not be put back either, and may be incomplete. "
                                 f"The whole document, with your changes, is in {tmp}; copy it from there.") from exc
            raise

    def save(self, path, unprotected=False):
        """Full rewrite with garbage collection, so redacted content does not survive in
        orphaned objects, written atomically next to the target. A file opened with a
        password is protected again with that password (unless unprotected is asked for: then
        the file, and this document from there on, has none). A link is followed, so the file
        it points to is the one replaced, and the file keeps its permissions."""
        target = os.path.realpath(path)
        lent = in_portal(target)
        protection = {}
        if self.password is not None and not unprotected:
            if len(self.password) > PASSWORD_LIMIT:
                raise PasswordTooLong(
                    f"This file's password is longer than {PASSWORD_LIMIT} characters, which is the most Kosmos PDF can protect a file "
                    "with. Nothing was saved. To keep your changes, select all the pages, choose Copy Pages to New PDF, "
                    "and save that copy; it will have no password.")
            # The user's password opens the file as before, with the same restrictions.
            # The owner's password isn't known unless that was the one typed, so the
            # file gets a new, random one: nothing then lifts the restrictions, which
            # is nearer the file as it was than letting the user's password lift them.
            protection = dict(encryption=fitz.PDF_ENCRYPT_AES_256, user_pw=self.password,
                              owner_pw=self.password if self.owner else secrets.token_urlsafe(24),
                              permissions=self.permissions if self.permissions is not None else 4095)
        # Beside the target, so that putting it in place is one step; a file lent by the
        # portal has no "beside", so that one is written elsewhere and copied over it. (The
        # Flatpak's own cache folder can be reached from outside it; its /tmp can't.)
        cache = os.environ.get("XDG_CACHE_HOME", "")
        tmp = os.path.join(cache if os.path.isdir(cache) else tempfile.gettempdir(), f"kosmospdf-{secrets.token_hex(8)}.pdf") if lent \
            else os.path.join(os.path.dirname(target), f".{secrets.token_hex(6)}.kosmospdf-tmp")   # (short: the name it replaces may be near the limit)
        with self._written() as out:
            data = out.tobytes(garbage=3, deflate=True, **protection)
        self._check_reads_back(data)
        try:
            with open(tmp, "wb") as f:        # (not by MuPDF, which can't write to a folder whose name isn't UTF-8)
                f.write(data)
            if lent:
                self._copy_over(tmp, target)
                os.unlink(tmp)
            else:
                try:
                    shutil.copymode(target, tmp)
                except OSError:           # a new file
                    pass
                os.replace(tmp, target)
        except NotPutBack:                # that copy is now the only whole one
            raise
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        if unprotected:
            self.password, self.permissions, self.owner = None, None, False
        self.path = path
        self.title = os.path.basename(path)
        self.folder = os.path.dirname(path)
        self.on_disk = disk_stamp(path)
        self.modified = None          # force the signal so the tab title refreshes
        self.set_modified(False)

    def changed_on_disk(self, path=None):
        """Whether the file has been written by something else since it was read or saved here."""
        path = path or self.path
        return bool(path and self.path and os.path.realpath(path) == os.path.realpath(self.path)
                    and self.on_disk is not None and disk_stamp(path) not in (None, self.on_disk))

    def to_bytes(self):
        with self._written() as out:
            return out.tobytes(garbage=3, deflate=True)
