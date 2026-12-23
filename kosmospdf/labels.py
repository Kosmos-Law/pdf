"""Exhibit labels: the coloured sticker a lawyer puts on the first page of an exhibit, with
a caption across the top ("PLAINTIFF'S EXHIBIT") and the exhibit's number or letter large
beneath it.

A label is a Stamp annotation whose appearance Kosmos PDF draws itself, as vector content
(a filled box with rounded corners and a black border, and Helvetica Bold text sized to
fit), so it is crisp at any zoom, prints, flattens, and looks the same in every PDF
viewer. Its caption, number, colour and size are kept in the annotation
(``/KosmicPDFLabel``), so the label can be edited later and redrawn.

Presets (a caption, colour and size under a name) are the user's own, kept in the
settings, so they carry across files.

Label Exhibit Files (LabelFilesDialog, label_files) labels a set of files in order, as
Bates Number Files does: into copies, or the files themselves, renamed "Exhibit 3 -
Contract.pdf". A file that already carries a label on its first page has it renumbered
rather than doubled (labels on later pages are other exhibits', and are left alone), so reordering the list and running it again renumbers the whole set, names
and stickers together.

MuPDF redraws a Stamp annotation in its own style (a red "Approved") whenever one of its
properties is changed through the annotation API, which would throw the label away. So
labels are never passed through ``Annot.update()`` or ``set_rect()``: the appearance is
written straight into the PDF objects, and a move edits the ``/Rect`` entry directly
(see set_label_rect).
"""
import json
import os
import re
import shutil
from collections import OrderedDict

import pymupdf as fitz
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtCore import Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QColorDialog, QDoubleSpinBox, QFileDialog,
                               QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton,
                               QRadioButton, QVBoxLayout, QWidget)

from .core import claim_store, in_portal, is_signed, load_any
from .dialogs import (FileList, PDFS_AND_IMAGES, POSITIONS, folder_path, page_transform, save_copy,
                      settings as app_settings)

# These two keep the app's former name (Kosmic PDF): they are saved inside every labelled
# PDF, so changing them would leave the labels already out there uneditable.
LABEL_NAME = "KosmicPDFExhibitLabel"   # the stamp's /Name, which marks it as one of ours
LABEL_KEY = "KosmicPDFLabel"            # the annotation key holding the label's settings, as JSON

# Label colours: pale, like the firm's highlight colours (pageview.HIGHLIGHT_COLORS), so the
# black text and border stand out and the page beneath isn't shouted down.
COLORS = OrderedDict([
    ("Yellow", "#ffffa6"), ("Orange", "#ffdcaa"), ("Red", "#ffc2bd"), ("Pink", "#ffd3e8"),
    ("Green", "#dde8cb"), ("Blue", "#cfe0ff"), ("Purple", "#dedce6"), ("Beige", "#ddd8c3"),
    ("Grey", "#e2e2e2"), ("White", "#ffffff"),
])
SIZES = OrderedDict([("Small", (1.0, 0.625)), ("Standard", (1.25, 0.75)), ("Wide", (1.75, 0.75)),
                     ("Large", (1.5, 0.875))])   # inches; Wide is Standard's height, for a long caption
CAPTIONS = ["Exhibit", "Plaintiff Exhibit", "Defendant Exhibit", "Deposition Exhibit", "Joint Exhibit",
            "Petitioner Exhibit", "Respondent Exhibit", "State Exhibit", "Trial Exhibit"]
DEFAULTS = {"caption": "Exhibit", "designation": "1", "color": COLORS["Yellow"], "width": 1.25, "height": 0.75}
DESIGNATION_MAX = 24                # characters that can be typed as a number or letter
PRESETS_KEY = "label/presets"      # the user's saved presets, as JSON: [{name, caption, color, width, height}]
BORDER = 2.0                        # pt
CORNER = 0.09                       # corner radius, as a share of the label's height
KAPPA = 0.5523                      # Bézier handle length for a quarter circle, as a share of the radius
GHOST_OPACITY = 0.65     # of the label shown under the cursor while choosing where it goes

FONT = "hebo"            # Helvetica Bold, one of the PDF base fonts: no embedding needed
CAP_HEIGHT = 0.718       # of the font size, for Helvetica
DESCENDER = 0.21
DESCENDING = set("gjpqyQ,;()")


def is_label(annot):
    return annot.type[0] == fitz.PDF_ANNOT_STAMP and annot.info.get("name") == LABEL_NAME


def label_params(doc, xref):
    """The settings stored in a label annotation, or None if it isn't one of ours."""
    kind, value = doc.xref_get_key(xref, LABEL_KEY)
    if kind != "string":
        return None
    try:
        params = dict(DEFAULTS)
        params.update(json.loads(value))
        return params
    except ValueError:
        return None


def label_size(params):
    """Width and height in points."""
    return params["width"] * 72, params["height"] * 72


def text_color(hex_color):
    """Black text on light stickers, white on dark ones."""
    c = QColor(hex_color)
    luminance = 0.299 * c.redF() + 0.587 * c.greenF() + 0.114 * c.blueF()
    return (0, 0, 0) if luminance > 0.5 else (1, 1, 1)


def _rgb(hex_color):
    c = QColor(hex_color)
    return c.redF(), c.greenF(), c.blueF()


def _pdf_string(text):
    """A PDF literal string in WinAnsi, which is how the base fonts are encoded here.
    Characters outside it (rare in a caption) become question marks."""
    s = text.encode("cp1252", "replace").decode("latin-1")
    return "(" + s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ")"


def _fit(text, max_width, max_size):
    """The largest font size, up to max_size, at which text fits in max_width points."""
    per_pt = fitz.get_text_length(text, FONT, 1.0)
    return min(max_size, max_width / per_pt) if per_pt > 0 else max_size


def rounded_rect_path(x0, y0, x1, y1, r):
    """PDF path operators for a rectangle with corners rounded to radius r."""
    k = KAPPA * r
    return (f"{x0 + r:.2f} {y0:.2f} m {x1 - r:.2f} {y0:.2f} l "
            f"{x1 - r + k:.2f} {y0:.2f} {x1:.2f} {y0 + r - k:.2f} {x1:.2f} {y0 + r:.2f} c "
            f"{x1:.2f} {y1 - r:.2f} l {x1:.2f} {y1 - r + k:.2f} {x1 - r + k:.2f} {y1:.2f} {x1 - r:.2f} {y1:.2f} c "
            f"{x0 + r:.2f} {y1:.2f} l {x0 + r - k:.2f} {y1:.2f} {x0:.2f} {y1 - r + k:.2f} {x0:.2f} {y1 - r:.2f} c "
            f"{x0:.2f} {y0 + r:.2f} l {x0:.2f} {y0 + r - k:.2f} {x0 + r - k:.2f} {y0:.2f} {x0 + r:.2f} {y0:.2f} c h")


def appearance(params):
    """The label's appearance as a PDF content stream (bytes), drawn in a box of
    label_size(params) with its origin at the bottom left, as PDF content is."""
    w, h = label_size(params)
    fill = _rgb(params["color"])
    tc = text_color(params["color"])
    pad = 0.08 * h                                 # below the number
    caption_pad = 0.12 * h                         # above the caption, and either side of it
    out = [f"{fill[0]:.3f} {fill[1]:.3f} {fill[2]:.3f} rg 0 G {BORDER} w 1 j",
           rounded_rect_path(BORDER / 2, BORDER / 2, w - BORDER / 2, h - BORDER / 2, CORNER * h) + " B",
           f"{tc[0]} {tc[1]} {tc[2]} rg"]
    top = h - caption_pad                          # where the next line of text may start
    caption = params["caption"].strip()
    if caption:
        cs = _fit(caption, w - 2 * caption_pad, 0.2 * h)
        baseline = top - CAP_HEIGHT * cs
        x = (w - fitz.get_text_length(caption, FONT, cs)) / 2
        out.append(f"BT /HeBo {cs:.2f} Tf 1 0 0 1 {x:.2f} {baseline:.2f} Tm {_pdf_string(caption)} Tj ET")
        top = baseline - 0.35 * cs
    designation = params["designation"].strip()
    if designation:
        avail = top - pad
        glyph = CAP_HEIGHT + (DESCENDER if DESCENDING & set(designation) else 0)
        ds = _fit(designation, w - 2 * pad, avail * 0.52 / glyph)      # large, but not filling the box
        baseline = pad + (avail - glyph * ds) / 2 + (DESCENDER * ds if glyph > CAP_HEIGHT else 0)
        x = (w - fitz.get_text_length(designation, FONT, ds)) / 2
        out.append(f"BT /HeBo {ds:.2f} Tf 1 0 0 1 {x:.2f} {baseline:.2f} Tm {_pdf_string(designation)} Tj ET")
    return "\n".join(out).encode("latin-1")


def _write_appearance(doc, page, xref, params):
    """Give the label annotation its appearance stream, replacing any it has. The form's
    Matrix turns it with the page's rotation, so it reads upright however the page is shown.
    The stream is always a new one: another program may have saved two identical labels with
    one stream between them, and rewriting that would change both."""
    w, h = label_size(params)
    kind, value = doc.xref_get_key(xref, "AP/N/Resources/Font/HeBo")
    apx = doc.get_new_xref()
    if kind == "xref":
        fx = int(value.split()[0])          # the font object from an earlier drawing of this label
    else:
        fx = doc.get_new_xref()
        doc.update_object(fx, "<</Type/Font/Subtype/Type1/BaseFont/Helvetica-Bold/Encoding/WinAnsiEncoding>>")
    m = fitz.Matrix(page.rotation)
    doc.update_object(apx, f"<</Type/XObject/Subtype/Form/BBox[0 0 {w:g} {h:g}]"
                           f"/Matrix[{m.a:g} {m.b:g} {m.c:g} {m.d:g} 0 0]/Resources<</Font<</HeBo {fx} 0 R>>>>>>")
    doc.update_stream(apx, appearance(params))
    doc.xref_set_key(xref, "AP", f"<</N {apx} 0 R>>")
    doc.xref_set_key(xref, "Name", "/" + LABEL_NAME)
    # (Contents is text for the reader's program, not for the font, so any character can go in it.)
    doc.xref_set_key(xref, "Contents", fitz.get_pdf_str(" ".join(s for s in (params["caption"].strip(),
                                                                             params["designation"].strip()) if s)))
    doc.xref_set_key(xref, "Subj", "(Exhibit Label)")
    doc.xref_set_key(xref, LABEL_KEY, "<" + json.dumps(params).encode().hex() + ">")


def set_label_rect(page, xref, vis_rect):
    """Put the label at vis_rect (page coordinates as displayed, i.e. after rotation) by
    editing its /Rect directly, which MuPDF doesn't take as a reason to redraw it."""
    doc = page.parent
    # /Rect is in the file's own coordinates, so this undoes MuPDF's transform from those to the page
    # as displayed: rotation, crop, origin and UserUnit together. (PyMuPDF's transformation_matrix is
    # the same thing only on an unrotated page; on a rotated one it leaves out the crop and the origin.)
    r = fitz.Rect(vis_rect) * ~page_transform(page)
    doc.xref_set_key(xref, "Rect", f"[{r.x0:g} {r.y0:g} {r.x1:g} {r.y1:g}]")


def clamp(rect, bounds):
    """rect moved, as little as possible, to lie within bounds (both fitz.Rect)."""
    r = fitz.Rect(rect)
    dx = min(0, bounds.x1 - r.x1) if r.x0 >= bounds.x0 else bounds.x0 - r.x0
    dy = min(0, bounds.y1 - r.y1) if r.y0 >= bounds.y0 else bounds.y0 - r.y0
    return r + (dx, dy, dx, dy)


def label_rect_at(page, vis_center, params):
    """The visible rect of a label of this size centred on vis_center, kept on the page."""
    w, h = label_size(params)
    r = fitz.Rect(vis_center.x - w / 2, vis_center.y - h / 2, vis_center.x + w / 2, vis_center.y + h / 2)
    return clamp(r, fitz.Rect(0, 0, page.rect.width, page.rect.height))


def add_label(page, vis_rect, params):
    """Place a label on the page, its top left at vis_rect's (as displayed). Returns its xref."""
    doc = page.parent
    annot = page.add_stamp_annot(fitz.Rect(vis_rect) * page.derotation_matrix, stamp=0)
    xref = annot.xref
    _write_appearance(doc, page, xref, params)
    set_label_rect(page, xref, vis_rect)
    return xref


def update_label(page, xref, params):
    """Change a label's caption, number, colour or size, keeping its centre where it is."""
    doc = page.parent
    annot = page.load_annot(xref)
    vis = annot.rect * page.rotation_matrix
    _write_appearance(doc, page, xref, params)
    set_label_rect(page, xref, label_rect_at(page, (vis.tl + vis.br) / 2, params))


def fix_rotation(page):
    """After the page's rotation changed: turn its labels so they read upright again, each
    centred where it was. (Their rectangles swap width and height with a quarter turn.)"""
    doc = page.parent
    for annot in page.annots(types=[fitz.PDF_ANNOT_STAMP]):
        params = label_params(doc, annot.xref) if is_label(annot) else None
        if params:
            vis = annot.rect * page.rotation_matrix
            _write_appearance(doc, page, annot.xref, params)
            set_label_rect(page, annot.xref, label_rect_at(page, (vis.tl + vis.br) / 2, params))


def next_designation(s):
    """The designation after this one: 3 -> 4, A -> B, Z -> AA, 12-A -> 12-B; anything
    else stays as it is."""
    s = s.strip()
    if not s:
        return s
    if s[-1].isdigit() and s[-1].isascii():       # (² counts as a digit too, but not as a number)
        head = s.rstrip("0123456789")
        digits = s[len(head):]
        return head + str(int(digits) + 1).zfill(len(digits))
    if s[-1].isalpha() and s[-1].isascii():
        head = s.rstrip("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")
        letters = s[len(head):]
        # Letters count like spreadsheet columns: Z -> AA, AZ -> BA. Each keeps its case
        # (Aa -> Ab), and a letter added at the front takes the first one's.
        cases = [ch.isupper() for ch in letters]
        chars = list(letters.upper())
        i = len(chars) - 1
        while i >= 0:
            if chars[i] != "Z":
                chars[i] = chr(ord(chars[i]) + 1)
                break
            chars[i] = "A"
            i -= 1
        else:
            chars.insert(0, "A")
            cases.insert(0, cases[0])
        return head + "".join(ch if up else ch.lower() for ch, up in zip(chars, cases))
    return s


def designation_problem(s):
    """Why a set of files can't be numbered on from this designation, or None: each file
    needs the next one after it, and it goes into the file's name."""
    s = s.strip()
    if not s:
        return "Give the first file its number or letter (Start at)."
    if re.search(r'[<>:"/\\|?*\x00-\x1f]', s):
        return f'"{s}" can\'t be used to number files: a file name can\'t contain any of < > : " / \\ | ? *'
    if next_designation(s) == s:
        return f'"{s}" can\'t be numbered on from. It has to end in a number or a letter: 1, A, 12-A, P-1.'
    return None


def label_pixmap(params, zoom, dpr=1.0):
    """The label drawn exactly as it will appear on the page, at the view's zoom, as a
    QPixmap with a transparent background: the ghost that follows the cursor, and the
    dialog's preview."""
    w, h = label_size(params)
    doc = fitz.open()
    page = doc.new_page(width=w, height=h)
    add_label(page, fitz.Rect(0, 0, w, h), params)
    page = doc[0]       # reload, so the annotation just written is rendered
    claim_store(doc)
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom * dpr, zoom * dpr), alpha=True)
    img = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_RGBA8888).copy()
    doc.close()
    pm = QPixmap.fromImage(img)
    pm.setDevicePixelRatio(dpr)
    return pm


# --- settings ----------------------------------------------------------------------
def remembered(settings):
    """The label settings to offer: what was used last, with the next number or letter."""
    params = dict(DEFAULTS)
    for key in ("caption", "designation", "color"):
        params[key] = settings.value(f"label/{key}", params[key])
    params["width"] = _number(settings, "label/width", params["width"])
    params["height"] = _number(settings, "label/height", params["height"])
    return params


def remember(settings, params, placed=True):
    """Keep the settings for next time; after a label is placed, move on to the next
    number or letter."""
    for key in ("caption", "color", "width", "height"):
        settings.setValue(f"label/{key}", params[key])
    settings.setValue("label/designation", next_designation(params["designation"]) if placed else params["designation"])


def _whole_preset(p):
    """Whether a saved preset has all it should: a damaged one must not keep the dialogs from opening."""
    return (isinstance(p, dict) and all(isinstance(p.get(k), str) for k in ("name", "caption", "color"))
            and bool(re.fullmatch(r"#[0-9a-fA-F]{6}", p["color"]))
            and all(isinstance(p.get(k), (int, float)) and 0.25 <= p[k] <= 8 for k in ("width", "height")))


def presets(settings):
    """The user's saved presets, in the order saved: [{name, caption, color, width, height}]."""
    try:
        saved = json.loads(settings.value(PRESETS_KEY, "[]"))
    except (TypeError, ValueError):
        return []
    return [p for p in saved if _whole_preset(p)] if isinstance(saved, list) else []


def save_presets(settings, items):
    settings.setValue(PRESETS_KEY, json.dumps(items))


def size_text(w, h):
    name = next((n for n, wh in SIZES.items() if wh == (w, h)), "Custom")
    return f'{name}  ({w:g}" × {h:g}")'


class LabelFields(QWidget):
    """The settings of an exhibit label: preset, caption, number or letter, colour and size,
    with a preview. Shared by the label dialog and Label Exhibit Files. A preset (a
    caption, colour and size under a name) fills the fields in one go; the user can save
    the fields as one, or remove one, and they carry across files."""
    changed = Signal()

    def __init__(self, params, settings=None, designation_label="Number or letter"):
        super().__init__()
        self.settings = settings if settings is not None else app_settings()
        self.preset = QComboBox()
        self.preset.setToolTip("A saved caption, colour and size")
        self.save_button = QPushButton("Save…")
        self.save_button.setToolTip("Save the caption, colour and size below as a preset")
        self.remove_button = QPushButton("Remove")
        self.remove_button.setToolTip("Remove the chosen preset")
        preset_row = QHBoxLayout()
        preset_row.addWidget(self.preset, 1)
        preset_row.addWidget(self.save_button)
        preset_row.addWidget(self.remove_button)
        self.caption = QComboBox(editable=True)
        self.caption.addItems(CAPTIONS)
        self.caption.setCurrentText(params["caption"])
        # (The limit is on typing. A number that came with the label, or that the numbering has
        # reached, is never cut short: "Smith Dep 100" would become a second "Smith Dep 10".)
        self.designation = QLineEdit(maxLength=max(DESIGNATION_MAX, len(params["designation"])))
        self.designation.setText(params["designation"])
        self.color = QComboBox()
        for name, hex_color in COLORS.items():
            self.color.addItem(self._swatch(hex_color), name, hex_color)
        self.color.addItem("Other colour…", "other")
        self.size = QComboBox()
        for name, (w, h) in SIZES.items():
            self.size.addItem(size_text(w, h), (w, h))
        self.preview = QLabel()
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setMinimumHeight(int(SIZES["Large"][1] * 72) + 8)
        self.form = QFormLayout(self)
        self.form.setContentsMargins(0, 0, 0, 0)
        self.form.addRow("Preset", preset_row)
        self.form.addRow("Caption", self.caption)
        self.form.addRow(designation_label, self.designation)
        self.form.addRow("Colour", self.color)
        self.form.addRow("Size", self.size)
        self.form.addRow("Preview", self.preview)
        self._set_color(params["color"])
        self._set_size(params["width"], params["height"])
        self._fill_presets()
        self.caption.currentTextChanged.connect(self._update)
        self.designation.textChanged.connect(self._update)
        self.color.activated.connect(self._color_chosen)
        self.size.currentIndexChanged.connect(self._update)
        self.preset.activated.connect(self._preset_chosen)
        self.save_button.clicked.connect(self._save_preset)
        self.remove_button.clicked.connect(self._remove_preset)
        self._update()

    # --- presets ---
    def _fill_presets(self):
        self.preset.clear()
        items = presets(self.settings)
        self.preset.addItem("Choose a preset…" if items else "No presets saved yet", None)
        for item in items:
            self.preset.addItem(self._swatch(item["color"]), item["name"], item)
        self._match_preset()

    def _match_preset(self):
        """Show the preset the fields agree with, if any; otherwise the placeholder."""
        p = self.params()
        for i in range(1, self.preset.count()):
            item = self.preset.itemData(i)
            if (item["caption"], item["color"], item["width"], item["height"]) == (p["caption"], p["color"], p["width"], p["height"]):
                self.preset.setCurrentIndex(i)
                break
        else:
            self.preset.setCurrentIndex(0)
        self.remove_button.setEnabled(self.preset.currentIndex() > 0)

    def _preset_chosen(self, index):
        item = self.preset.itemData(index)
        if not item:
            return
        self.caption.setCurrentText(item["caption"])
        self._set_color(item["color"])
        self._set_size(item["width"], item["height"])
        self._update()

    def _save_preset(self):
        p = self.params()
        current = self.preset.currentData()
        name, ok = QInputDialog.getText(self, "Save Preset", "Name for this caption, colour and size:",
                                        text=current["name"] if current else p["caption"])
        name = name.strip()
        if not ok or not name:
            return
        items = [item for item in presets(self.settings) if item["name"] != name]
        items.append({"name": name, "caption": p["caption"], "color": p["color"], "width": p["width"], "height": p["height"]})
        save_presets(self.settings, items)
        self._fill_presets()

    def _remove_preset(self):
        current = self.preset.currentData()
        if not current:
            return
        if QMessageBox.question(self, "Remove Preset", f'Remove the preset "{current["name"]}"?') != QMessageBox.Yes:
            return
        save_presets(self.settings, [item for item in presets(self.settings) if item["name"] != current["name"]])
        self._fill_presets()

    @staticmethod
    def _swatch(hex_color):
        from .theme import swatch
        return swatch(_rgb(hex_color))

    def _set_color(self, hex_color):
        i = self.color.findData(hex_color)
        if i < 0:        # a colour of the user's own: offered as a swatch above "Other colour…"
            i = self.color.count() - 1
            self.color.insertItem(i, self._swatch(hex_color), "Custom", hex_color)
        self.color.setCurrentIndex(i)

    def _set_size(self, w, h):
        # (findData can't match a tuple, so look by hand.)
        i = next((n for n in range(self.size.count()) if self.size.itemData(n) == (w, h)), -1)
        if i < 0:
            self.size.addItem(size_text(w, h), (w, h))
            i = self.size.count() - 1
        self.size.setCurrentIndex(i)

    def _color_chosen(self, index):
        if self.color.itemData(index) == "other":
            current = QColor(self._last_color)
            chosen = QColorDialog.getColor(current, self, "Label colour")
            self._set_color(chosen.name() if chosen.isValid() else self._last_color)
        self._update()

    def params(self):
        w, h = self.size.currentData()
        return {"caption": self.caption.currentText().strip(), "designation": self.designation.text().strip(),
                "color": self.color.currentData(), "width": w, "height": h}

    def _update(self, *_):
        if self.color.currentData() == "other":
            return
        self._last_color = self.color.currentData()
        p = self.params()
        dpr = self.devicePixelRatioF()
        self.preview.setPixmap(label_pixmap(p, 1.0, dpr))
        self.preview.setMinimumSize(QSize(int(p["width"] * 72) + 8, int(SIZES["Large"][1] * 72) + 8))
        if self.preset.count():
            self._match_preset()
        self.changed.emit()


class LabelDialog(QDialog):
    """Caption, number or letter, colour and size of one exhibit label (see LabelFields).
    For a new label, OK means "go and place it"; for an existing one, the changes apply."""

    def __init__(self, parent, params, editing=False, settings=None):
        super().__init__(parent)
        self.setWindowTitle("Edit Exhibit Label" if editing else "Exhibit Label")
        self.fields = LabelFields(params, settings)
        for name in ("preset", "save_button", "remove_button", "caption", "designation", "color", "size", "preview",
                     "params", "_update", "_preset_chosen"):
            setattr(self, name, getattr(self.fields, name))
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Apply" if editing else "Place")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(self.fields)
        if not editing:
            lay.addWidget(QLabel("Click where the label should go; it follows the mouse until then.\n"
                                 "Afterwards, drag it to move it, or use the button on its corner to delete it."))
        lay.addWidget(buttons)
        self.designation.setFocus()
        self.designation.selectAll()


# --- Label Exhibit Files: a set of files, labelled and named in order ----------------------
# A file name's existing designation prefix, "Exhibit 3 - ", "Exhibit P-1 - " or "Exhibit 12A - ",
# which is replaced when the file is labelled (so renumbering doesn't pile prefixes up). Without
# the word Exhibit it could be anything ("Doe - ", "2024 - "), so it stays, unless it is the label
# the file carries (see exhibit_name). So do a word ("Exhibit List - ", "Exhibit Map - ") and a date.
# A number may also run straight into the file's own name: "Exhibit 3_Contract", "Exhibit 12-Lease",
# "Exhibit 3.Deed" (but not "Exhibit 3-Day Notice", nor letters alone: "Exhibit X-ray").
# What isn't plainly a designation stays: a name too long is better than one that has lost a part.
_NUMBER = r"\d{1,5}(?:[A-Z]{1,2}|[a-z])?"                   # 3, 12A, 12a
_NUMBERED = (rf"\#?(?:(?:[A-Z]{{1,3}}|[a-z])[-.]?)?{_NUMBER}"  # and P-1, PX12
             rf"(?:[-.](?:{_NUMBER}|[A-Z]{{1,2}}|[a-z]))*(?:\([A-Za-z0-9]{{1,3}}\))*")    # and 1.2, 12-A, 3(b)
_LETTERS = r"[A-Z]{1,2}(?:[-.][A-Z]{1,2})*"                 # A, AA, A-B: capitals, and no more than two
_EXHIBIT = r"^(?i:Exhibit)\s+(?!\d+([-._])\d+\1\d)"        # and not a date after it
NAME_PREFIX = re.compile(rf"{_EXHIBIT}(?:(?:{_NUMBERED}|{_LETTERS})(?:\s+-\s+|_(?=[^\W_]))"
                         rf"|{_NUMBERED}[-.](?!(?i:day|week|month|year|hour)s?\b)(?=[^\W\d_]{{2}}))")
# A name that is a designation and nothing more, "Exhibit 3" or "Exhibit A": it has no name
# of its own to keep. (One or two capitals only: "Exhibit Map" is a name.)
NAME_ONLY = re.compile(rf"{_EXHIBIT}(?:{_NUMBERED}|{_LETTERS})$")
NAMINGS = OrderedDict([("exhibit", "Exhibit 3 - name.pdf"), ("keep", "Keep the file names")])
DEFAULT_MARGIN = 18.0    # pt from the page's edge to the label


def exhibit_name(path, designation, naming="exhibit", carried=None):
    """The labelled file's name: 'Exhibit 3 - Contract.pdf', with any designation the
    name already had replaced; or the name kept, as a PDF. carried is the designation of
    the label the file has now, if any: a name that starts with it is known to be numbered."""
    stem = os.path.splitext(os.path.basename(path))[0]
    if naming == "keep":
        return stem + ".pdf"
    if NAME_ONLY.match(stem) or (carried and re.fullmatch(rf"Exhibit\s+{re.escape(carried)}", stem, re.IGNORECASE)):
        return f"Exhibit {designation}.pdf"
    own = re.match(rf"(?:Exhibit\s+)?{re.escape(carried)}\s+-\s+", stem, re.IGNORECASE) if carried else None
    return f"Exhibit {designation} - {stem[own.end():] if own else NAME_PREFIX.sub('', stem, count=1)}.pdf"


def file_labels(path):
    """The designations of the labels on a file's first page (the first of them is the
    file's own, see label_file); [] if none, or if the file can't be read."""
    try:
        with load_any(path) as doc:
            if doc.needs_pass or not doc.page_count:
                return []
            page = doc[0]
            found = [label_params(doc, a.xref) for a in page.annots(types=[fitz.PDF_ANNOT_STAMP]) if is_label(a)]
            return [params["designation"] for params in found if params]
    except Exception:
        return []


def corner_rect(page, params, position, margin):
    """The visible rect of a new label in a corner (one of dialogs.POSITIONS) of the page."""
    w, h = label_size(params)
    W, H = page.rect.width, page.rect.height
    vert, horiz = position.split()
    x = {"left": margin, "center": (W - w) / 2, "right": W - margin - w}[horiz]
    y = margin if vert == "Top" else H - margin - h
    return clamp(fitz.Rect(x, y, x + w, y + h), fitz.Rect(0, 0, W, H))


def _number(settings, key, default):
    """A saved number, or the default if what is saved isn't one (a damaged settings file)."""
    try:
        v = float(settings.value(key, default))
    except (TypeError, ValueError):
        return float(default)
    return v if 0 < v < 1e6 else float(default)


def label_file(src, dst, params, position, margin):
    """Label one file into dst (a path to write): the label its first page already has is
    changed to params in place; otherwise one goes in the given corner of that page. Any
    other label is left as it is: in a combined PDF, each marks an exhibit of its own.
    Returns True if the file was already labelled."""
    doc = load_any(src)
    had = False
    if doc.page_count:
        page = doc[0]
        own = next((a.xref for a in page.annots(types=[fitz.PDF_ANNOT_STAMP]) if is_label(a)), None)
        had = own is not None
        if had:
            update_label(page, own, params)
        else:
            add_label(page, corner_rect(page, params, position, margin), params)
    save_copy(doc, dst)
    doc.close()
    return had


def _ext(path):
    return os.path.splitext(path)[1].lower()


def replaced(files, targets):
    """The files that labelling in place replaces: the PDFs, an image being kept (see label_files)."""
    return [f for f, t in zip(files, targets) if _ext(f) == _ext(t)]


def signed_files(files):
    """Those that are digitally signed: labelling one rewrites it, and its signature is no longer valid."""
    out = []
    for f in files:
        try:
            with load_any(f) as doc:
                if is_signed(doc):
                    out.append(f)
        except Exception:           # it can't be read, which the labelling itself will say
            pass
    return out


def read_only_files(files):
    return [f for f in files if os.path.exists(f) and not os.access(f, os.W_OK)]


def label_files(files, targets, params, position, margin, in_place=False, progress=None):
    """Label files in order into targets (one path per file), each numbered on from the
    one before, starting at params["designation"]. With in_place, the files themselves
    are replaced (and renamed) rather than copied; an image is kept beside the PDF made
    of it, since the PDF is no substitute for the original. Every file is written to a temporary
    name first and nothing is replaced until all have succeeded, so a failure midway
    leaves the files as they were. Returns [(target, designation, was already labelled)]."""
    if in_place and any(in_portal(f) for f in files):
        # (The Flatpak, for files outside the home folder: the new names would be written and then lost.)
        raise ValueError("These files are lent to the app one by one, so it can't rename them where they are. "
                         "Label them into a folder instead.")
    temps, done, designation = [], [], params["designation"]
    try:
        for k, (src, dst) in enumerate(zip(files, targets)):
            if progress:
                progress(k, src)
            os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
            tmp = dst + ".kosmospdf-tmp"
            temps.append(tmp)                 # before it is written, so that a half-written one is cleared away too
            had = label_file(src, tmp, dict(params, designation=designation), position, margin)
            if in_place:
                try:
                    shutil.copymode(src, tmp)     # a file only its owner could read stays so
                except OSError:                   # (a disk that doesn't keep permissions)
                    pass
            done.append((dst, designation, had))
            designation = next_designation(designation)
    except Exception:
        for tmp in temps:
            if os.path.exists(tmp):
                os.remove(tmp)
        raise
    # Now the replacing, which can still fail (a file open in another program, on Windows).
    # Each original (in place), and each earlier copy that is to be replaced, is first moved
    # aside, and deleted only once every labelled file is in its place; if anything fails,
    # what was moved is moved back.
    aside, placed = [], []
    try:
        for old in [os.path.realpath(f) for f in replaced(files, targets) if in_place] + list(targets):
            if os.path.lexists(old) and not os.path.isdir(old):
                os.replace(old, old + ".kosmospdf-old")
                aside.append(old)
        for tmp, dst in zip(temps, targets):
            os.replace(tmp, dst)
            placed.append(dst)
    except Exception:
        for path in placed + [t for t in temps if os.path.exists(t)]:
            try:
                os.remove(path)
            except OSError:
                pass
        for old in aside:
            try:
                os.replace(old + ".kosmospdf-old", old)
            except OSError:
                pass
        raise
    for old in aside:
        try:
            os.remove(old + ".kosmospdf-old")
        except OSError:
            pass
    return done


def designations(files, start):
    """[(file, designation)] for files in order, numbered on from start."""
    out, d = [], start
    for f in files:
        out.append((f, d))
        d = next_designation(d)
    return out


def targets_for(files, start, naming="exhibit", in_place=True, folder="", carried=None):
    """Where each labelled file is written: beside the file itself (in place), or in folder.
    In place, a link is followed: the file it points to is the one labelled, in its own folder
    and under its own name. carried is {file: the designation of the label it has now}, for
    those that have one."""
    carried = carried or {}
    out = []
    for f, d in designations(files, start):
        real = os.path.realpath(f) if in_place else f
        out.append(os.path.join(os.path.dirname(real) if in_place else folder, exhibit_name(real, d, naming, carried.get(f))))
    return out


def folder_problem(folder):
    """Why files can't be written in folder (which is made if need be), or None."""
    path = os.path.abspath(folder)
    while not os.path.lexists(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    if not os.path.isdir(path):
        return f"{path} is not a folder."
    if not os.access(path, os.W_OK | os.X_OK):
        return f"Files can't be saved in {path}: you don't have permission to write there."
    return None


def files_problem(files, targets, start, in_place, folder=""):
    """Why the files can't be labelled as set up, or None."""
    if not files:
        return "Add the files to label first."
    problem = designation_problem(start)
    if problem:
        return problem
    real = [os.path.realpath(f) for f in files]
    sources = set(real)
    twice = [f for k, f in enumerate(files) if real[k] in real[:k]]
    if twice:
        return ("These files are in the list more than once. Take the extra ones out:\n"
                + "\n".join(os.path.basename(f) for f in twice[:8]))
    targets = [os.path.realpath(t) for t in targets]
    if len(set(targets)) < len(targets):
        return "Two files would get the same name. Rename one of them first."
    if in_place:
        clash = [t for t in targets if os.path.exists(t) and t not in sources]
        if clash:
            return ("That would replace a file that isn't in the list:\n" + "\n".join(os.path.basename(t) for t in clash[:8]))
        return next(filter(None, map(folder_problem, dict.fromkeys(os.path.dirname(t) for t in targets))), None)
    if not folder.strip():
        return "Choose a folder for the labelled copies."
    problem = folder_problem(folder)
    if problem:
        return problem
    if any(os.path.isdir(t) for t in targets):
        return "There is a folder in the way, with the name of a labelled copy. Choose another folder."
    if sources & set(targets):
        return "That would save over an original file. Choose another folder, or label the files where they are."
    return None


class LabelFilesDialog(QDialog):
    """Label a set of files, in an order the user sets: the files themselves, labelled and
    renamed "Exhibit 3 - Contract.pdf" where they are (the default), or into copies. Files
    already labelled are renumbered, so the whole set can be reordered and run again."""

    def __init__(self, parent, files=(), settings=None):
        super().__init__(parent)
        self.settings = settings if settings is not None else app_settings()
        self.setWindowTitle("Label Exhibit Files")
        self.resize(760, 720)
        self._existing = {}
        self.list = FileList(PDFS_AND_IMAGES, labels=self._labels)
        self.fields = LabelFields(remembered(self.settings), self.settings, designation_label="Start at")
        self.position = QComboBox()
        self.position.addItems(POSITIONS)
        self.position.setCurrentText(self.settings.value("label_files/position", "Bottom right"))
        self.margin = QDoubleSpinBox(minimum=0, maximum=144, value=_number(self.settings, "label_files/margin", DEFAULT_MARGIN),
                                     suffix=" pt")
        self.margin.setToolTip("From the page's edge, for a label that is being added")
        position_row = QHBoxLayout()
        position_row.addWidget(self.position, 1)
        position_row.addWidget(QLabel("Margin"))
        position_row.addWidget(self.margin)
        self.naming = QComboBox()
        for key, text in NAMINGS.items():
            self.naming.addItem(text, key)
        self.naming.setCurrentIndex(max(0, self.naming.findData(self.settings.value("label_files/naming", "exhibit"))))
        self.copies = QRadioButton("Labelled copies, saved in")
        self.in_place = QRadioButton("The files themselves, labelled and renamed where they are")
        self.in_place.setToolTip("An image is kept, with the labelled PDF made of it beside it")
        (self.copies if self.settings.value("label_files/in_place", "true") == "false" else self.in_place).setChecked(True)
        self.folder = QLineEdit()
        browse = QPushButton("Choose…", clicked=self._choose_folder)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.copies)
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(browse)
        self.example = QLabel()
        self.example.setForegroundRole(QPalette.PlaceholderText)
        form = self.fields.form
        form.addRow("Position", position_row)
        form.addRow("File names", self.naming)
        form.addRow("", self.example)
        form.addRow("Write", self.in_place)
        form.addRow("", folder_row)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Label Files")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Drag to set the order: the numbering runs top to bottom. Delete takes the selected files "
                             "out.\nA file whose first page already has a label is renumbered rather than given a second one, "
                             "so to renumber a set, put the files in their new order and label them again."))
        lay.addWidget(self.list, 1)
        lay.addWidget(self.fields)
        lay.addWidget(buttons)
        self.list.changed.connect(self._update)
        self.fields.changed.connect(self.list.relabel)
        self.fields.changed.connect(self._update)
        self.naming.currentIndexChanged.connect(self._update)
        self.copies.toggled.connect(self._update)
        self.list.add(list(files))
        self._update()

    def _existing_of(self, f):
        if f not in self._existing:
            self._existing[f] = file_labels(f)
        return self._existing[f]

    def designations(self):
        """[(file, designation)] in the list's order."""
        return designations(self.list.files(), self.fields.params()["designation"])

    def targets(self):
        files = self.list.files()
        return targets_for(files, self.fields.params()["designation"], self.naming_key(), self.in_place.isChecked(),
                           folder_path(self.folder.text()), {f: self._existing_of(f)[0] for f in files if self._existing_of(f)})

    def _labels(self):
        out = []
        for (f, d), target in zip(self.designations(), self.targets()):
            name = os.path.basename(target)
            old = self._existing_of(f)
            if old and old[0] != d:
                note = f"    (now labelled {old[0]})"
            elif not old:
                note = "    (no label yet)"
            else:
                note = ""
            out.append(name + ("" if name == os.path.basename(f) else f"    was {os.path.basename(f)}") + note)
        return out

    def _update(self, *_):
        files = self.list.files()
        if files and not self.folder.text():
            self.folder.setText(os.path.join(os.path.dirname(files[0]), "Exhibits"))
        self.folder.setEnabled(self.copies.isChecked())
        d = self.fields.params()["designation"]
        self.example.setText("e.g. " + (os.path.basename(self.targets()[0]) if files
                                        else exhibit_name("Contract.pdf", d, self.naming_key())))
        self.list.relabel()

    def _choose_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Save the labelled copies in", self.folder.text()
                                             or self.settings.value("last_dir", os.path.expanduser("~")))
        if d:
            self.folder.setText(d)

    def naming_key(self):
        return self.naming.currentData()

    def problem(self):
        """Why the files can't be labelled as set up, or None."""
        return files_problem(self.list.files(), self.targets(), self.fields.params()["designation"],
                             self.in_place.isChecked(), folder_path(self.folder.text()))

    def _agreed(self, files, one, several, question):
        """Ask before replacing files that call for it; True if there are none."""
        if not files:
            return True
        names = "\n".join(os.path.basename(f) for f in files[:8]) + ("\n…" if len(files) > 8 else "")
        return QMessageBox.question(self, "Label Exhibit Files", f"{one if len(files) == 1 else several}\n\n{names}\n\n{question}",
                                    QMessageBox.Yes | QMessageBox.Cancel) == QMessageBox.Yes

    def accept(self):
        problem = self.problem()
        if problem:
            QMessageBox.information(self, "Label Exhibit Files", problem)
            return
        if self.copies.isChecked():
            existing = [t for t in self.targets() if os.path.exists(t)]
            some = f"{len(existing)} of the labelled copies are already in that folder:"
            if not self._agreed(existing, some, some, "Replace them?"):
                return
            self.folder.setText(folder_path(self.folder.text()))      # in full, for what is said of it
        else:
            originals = replaced(self.list.files(), self.targets())
            # As when a file is saved (see MainWindow._write).
            if not self._agreed(read_only_files(originals), "This file is marked read-only:", "These files are marked read-only:",
                                "Replace the original anyway?"):
                return
            if not self._agreed(signed_files(originals), "This PDF is digitally signed:", "These PDFs are digitally signed:",
                                "Labelling rewrites the file, so the signature will no longer show as valid, and this replaces "
                                "the signed original. Label anyway? (Labelled copies leave the originals as they are.)"):
                return
        s = self.settings
        s.setValue("label_files/position", self.position.currentText())
        s.setValue("label_files/margin", self.margin.value())
        s.setValue("label_files/naming", self.naming_key())
        s.setValue("label_files/in_place", "true" if self.in_place.isChecked() else "false")
        super().accept()
