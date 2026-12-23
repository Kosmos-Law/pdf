"""Headless end-to-end check of Kosmos PDF. Run:
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/smoke.py OUTDIR
"""
import os
import shutil
import sys
import time

import pymupdf as fitz
from PySide6.QtCore import QEvent, QPoint, QPointF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QMouseEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMenu, QMessageBox, QPushButton, QToolButton

if not os.environ.get("KOSMOSPDF_TEST_INSTALLED"):   # set when testing an installed build (e.g. the Flatpak)
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from kosmospdf import dialogs, pageview, renderer, window  # noqa: E402
from kosmospdf.core import PdfDocument, annot_of, pages_mime  # noqa: E402

OUT = sys.argv[1]
SAMPLES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "samples")
os.makedirs(OUT, exist_ok=True)
app = QApplication(sys.argv)
# Keep test runs out of the real settings (recent files, last folder, Bates numbers).
from PySide6.QtCore import QSettings  # noqa: E402
import tempfile  # noqa: E402
QSettings.setDefaultFormat(QSettings.IniFormat)      # files in a folder, on Windows too (not the registry)
_test_settings = tempfile.mkdtemp(prefix="kosmospdf-test-settings-")
for _fmt in (QSettings.IniFormat, QSettings.NativeFormat):
    QSettings.setPath(_fmt, QSettings.UserScope, _test_settings)
from kosmospdf.dialogs import settings as _settings  # noqa: E402
# By the folder's own (unique) name: Windows spells the rest of the path differently in Qt
# (forward slashes, long names) and in Python (backslashes, short names like RUNNER~1).
assert os.path.basename(_test_settings) in _settings().fileName(), \
    f"test settings would reach the user's own: {_settings().fileName()}"
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)   # auto-confirm
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


# Settings saved under the app's former name (Kosmic PDF) are carried across, once, in a
# folder of their own so the rest of the run starts as before.
from kosmospdf.dialogs import carry_over_settings  # noqa: E402
_rename_dir = tempfile.mkdtemp(prefix="kosmospdf-test-rename-")
QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, _rename_dir)
_old = QSettings(QSettings.IniFormat, QSettings.UserScope, "kosmicpdf", "kosmicpdf")
_old.setValue("terms/accepted", "0.3.7"); _old.setValue("recent_files", ["/a.pdf", "/b.pdf"])
_old.setValue("view/thumbs", False); _old.sync()
_copied = carry_over_settings()
_new = _settings()
_carried = (_copied and _new.value("terms/accepted") == "0.3.7" and _new.value("recent_files") == ["/a.pdf", "/b.pdf"]
            and _new.value("view/thumbs", True, type=bool) is False
            and os.path.basename(_rename_dir) in _new.fileName() and "kosmospdf" in _new.fileName())
_new.setValue("view/thumbs", True); _new.sync()
_again = carry_over_settings()
_kept = _settings().value("view/thumbs", False, type=bool) is True and _old.value("terms/accepted") == "0.3.7"
for _fmt in (QSettings.IniFormat, QSettings.NativeFormat):
    QSettings.setPath(_fmt, QSettings.UserScope, _test_settings)
check("settings from Kosmic PDF are carried across to the new name", bool(_carried), _new.fileName())
check("only once: later changes stay, and the old settings are left as they were", _kept and not _again)


def mouse(w, kind, pos, buttons=Qt.LeftButton):
    t = {"press": QEvent.MouseButtonPress, "move": QEvent.MouseMove, "release": QEvent.MouseButtonRelease,
         "double": QEvent.MouseButtonDblClick}[kind]
    btn = Qt.NoButton if kind == "move" else Qt.LeftButton
    held = Qt.NoButton if kind == "release" else buttons
    ev = QMouseEvent(t, QPointF(pos), QPointF(w.mapToGlobal(pos)), btn, held, Qt.NoModifier)
    QApplication.sendEvent(w, ev)


def pump(n=20):
    for _ in range(n):
        app.processEvents()
    renderer.service().wait_idle()      # pages and thumbnails are drawn by helper processes: wait for those too


def settle(ms=400):
    end = time.monotonic() + ms / 1000
    while time.monotonic() < end:
        pump(5); time.sleep(0.01)


def click_menu_item(button, label):
    """Click the button for real, wait for its menu, then choose `label` (None = dismiss)."""
    QTest.mouseClick(button, Qt.LeftButton, Qt.NoModifier, button.rect().center())
    QTest.qWait(60)
    popup = QApplication.activePopupWidget()
    assert popup is not None and popup is button.menu(), "menu did not open"
    if label is not None:
        [a for a in popup.actions() if a.text() == label][0].trigger()
    popup.close()
    pump()


def text_pos(view, i, word):
    """Canvas position of the first occurrence of `word` on page i."""
    r = view.pdoc.doc[i].search_for(word)[0]
    return view.to_canvas(i, r)


work = os.path.join(OUT, "work")
shutil.rmtree(work, ignore_errors=True)
shutil.copytree(SAMPLES, work)
w = window.MainWindow()
w.resize(1200, 900)
w.show()
w.open_files([os.path.join(work, "sample.pdf"), os.path.join(work, "second.pdf")])
pump()
check("two tabs open", w.tabs.count() == 2)
w.tabs.setCurrentIndex(0)
t = w.tab
pump(200)
w.grab().save(os.path.join(OUT, "01-open.png"))

# --- rotation of multiple pages ---------------------------------------------------
t.thumbs.select_pages([0, 1])
w.actions_by_name["rotate_right"].trigger()
check("rotate two pages", [t.pdoc.doc[i].rotation for i in (0, 1)] == [90, 90])
w.actions_by_name["undo"].trigger()
check("undo rotation", [t.pdoc.doc[i].rotation for i in (0, 1)] == [0, 0])

# --- reorder: move pages 1 and 2 (indices 0,1) to the end ---------------------------
first_texts = [t.pdoc.doc[i].get_text()[:20] for i in range(6)]
new = t.pdoc.move_pages([0, 1], 6)
check("move pages to end", [t.pdoc.doc[i].get_text()[:20] for i in range(6)] == first_texts[2:] + first_texts[:2], str(new))
t.pdoc.undo()

# --- reorder via a real drop on the thumbnail pane ------------------------------------
from PySide6.QtGui import QDropEvent  # noqa: E402
mime = pages_mime(t.pdoc, [4])
pos = t.thumbs.visualRect(t.thumbs.model().index(0, 0)).center() - QPoint(0, 40)
ev = QDropEvent(QPointF(pos), Qt.MoveAction | Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
t.thumbs.dropEvent(ev)
check("drop reorders page 5 to front", t.pdoc.doc[0].get_text().startswith("Page 5"), t.pdoc.doc[0].get_text()[:12])
check("reorder keeps page count", t.pdoc.page_count == 6)
t.pdoc.undo()

# --- cut / copy / paste pages -----------------------------------------------------------
t.thumbs.select_pages([1])
t.cut_pages()
check("cut page", t.pdoc.page_count == 5)
t.thumbs.select_pages([3])
t.paste_pages()
check("paste after selection", t.pdoc.page_count == 6 and t.pdoc.doc[4].get_text().startswith("Page 2"),
      t.pdoc.doc[4].get_text()[:12])
t.pdoc.undo(); t.pdoc.undo()

# --- keyboard copy/paste/delete in the thumbnail pane --------------------------------------
from PySide6.QtGui import QKeyEvent as _KE  # noqa: E402
t.thumbs.setFocus()
t.thumbs.select_pages([0])
QApplication.sendEvent(t.thumbs, _KE(QEvent.KeyPress, Qt.Key_C, Qt.ControlModifier))
QApplication.sendEvent(t.thumbs, _KE(QEvent.KeyPress, Qt.Key_V, Qt.ControlModifier))
check("Ctrl+C / Ctrl+V pages in thumbnails", t.pdoc.page_count == 7 and t.pdoc.doc[1].get_text().startswith("Page 1"))
t.thumbs.select_pages([1])
QApplication.sendEvent(t.thumbs, _KE(QEvent.KeyPress, Qt.Key_Delete, Qt.NoModifier))
check("Delete key removes page", t.pdoc.page_count == 6)

badge = t.thumbs._badge(t.thumbs.item(0).icon().pixmap(60, 78), 3)
check("multi-page drag badge", not badge.isNull())

# --- drag pages from one file to another (copy) -------------------------------------------
t2 = w.tabs.widget(1)
mime = pages_mime(t.pdoc, [0, 5])
ev = QDropEvent(QPointF(t2.thumbs.visualRect(t2.thumbs.model().index(0, 0)).center() + QPoint(0, 60)),
                Qt.MoveAction | Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
t2.thumbs.dropEvent(ev)
check("drag pages into other file", t2.pdoc.page_count == 5 and t.pdoc.page_count == 6,
      f"{t2.pdoc.page_count} {[t2.pdoc.doc[i].get_text()[:8] for i in range(5)]}")
check("dropped pages in place", t2.pdoc.doc[1].get_text().startswith("Page 1") and t2.pdoc.doc[2].get_text().startswith("Page 6"))

# --- extract to new PDF ---------------------------------------------------------------------
t.thumbs.select_pages([2, 3])
w.actions_by_name["extract"].trigger()
check("copy pages to new PDF", w.tabs.count() == 3 and w.tab.pdoc.page_count == 2)
w.tabs.setCurrentWidget(t)

# --- text selection and copy -------------------------------------------------------------------
v = t.view
check("an opened file starts on the Move tool", w.mode == "hand" and v.mode == "hand"
      and w.actions_by_name["mode_hand"].isChecked())
w.set_mode("select")
v.set_zoom(1.0)
pump()
v.go_to_page(0)
pump()
r = text_pos(v, 0, "quick")
a, b = r.topLeft().toPoint() + QPoint(1, 4), text_pos(v, 0, "lazy").bottomRight().toPoint() - QPoint(1, 4)
mouse(v.canvas, "press", a); mouse(v.canvas, "move", b); mouse(v.canvas, "release", b)
sel = v.selected_text()
check("text selection", sel.startswith("quick") and sel.rstrip().endswith("lazy"), repr(sel))
w.copy()
check("copy text to clipboard", QGuiApplication.clipboard().text() == sel)

# --- highlight ------------------------------------------------------------------------------------
w.set_mode("highlight")
r = text_pos(v, 0, "Confidential")
mouse(v.canvas, "press", r.topLeft().toPoint() + QPoint(1, 4))
mouse(v.canvas, "move", r.bottomRight().toPoint() - QPoint(1, 4))
mouse(v.canvas, "release", r.bottomRight().toPoint() - QPoint(1, 4))
p0 = t.pdoc.doc[0]
hl = [a for a in p0.annots() if a.type[0] == fitz.PDF_ANNOT_HIGHLIGHT]
check("highlight annotation", len(hl) == 1 and "Confidential" in p0.get_textbox(hl[0].rect))

# --- typewriter on a normal and a rotated page ---------------------------------------------------
w.set_mode("typewriter")
for pg in (0, 2):
    v.go_to_page(pg); pump()
    rr = v.page_rects[pg]
    p = rr.topLeft() + QPoint(100, 60)
    mouse(v.canvas, "press", p); pump()
    ed = v.canvas.findChildren(window.QWidget)
    from kosmospdf.pageview import TypewriterEditor  # noqa: E402
    ed = [e for e in v.canvas.findChildren(TypewriterEditor) if e.isVisible()][0]
    ed.setPlainText("Typed note\nsecond line")
    ed.commit(); pump()
    pp = t.pdoc.doc[pg]
    ft = [a for a in pp.annots() if a.type[0] == fitz.PDF_ANNOT_FREE_TEXT]
    vis = ft[0].rect * pp.rotation_matrix if ft else None
    check(f"typewriter page {pg + 1} (rotation {t.pdoc.doc[pg].rotation})",
          ft and abs(vis.x0 - 100 / v.zoom) < 2 and abs(vis.y0 - 60 / v.zoom) < 2, str(vis))
w.set_mode("select")
pump()
w.grab().save(os.path.join(OUT, "02-annotated.png"))

# the box being typed in shows its text in a dark theme too (Windows dark mode made it near-white on pale yellow)
from kosmospdf import theme  # noqa: E402
light_palette = QApplication.palette()
QApplication.setPalette(theme.kosmos_dark_palette()); pump()
tw = TypewriterEditor(v.canvas, 0, None, QPointF(40, 40), 16, "MMMM WWWW")
tw.show(); pump()
img = tw.grab().toImage()
inside = [QColor(img.pixel(x, y)).lightness() for x in range(3, img.width() - 3) for y in range(3, img.height() - 3)]
check("typewriter text is dark on its pale box in a dark theme", min(inside) < 60 and max(inside) > 200,
      f"darkest {min(inside)}, lightest {max(inside)}")
tw.close_controls()

QApplication.setPalette(light_palette); pump()
import re  # noqa: E402
urls = re.findall(r'url\("?([^")]*)"?\)', QApplication.instance().styleSheet())
# Arrows (font size box, highlight colour, zoom list) and the tabs' close buttons are images named
# in the stylesheet. A backslash in the path (any Windows path, before) is read as an escape, the
# image fails, and the platform's own arrow shows instead: invisible in Windows dark mode.
from PySide6.QtGui import QImage  # noqa: E402
check("the stylesheet's arrow and close images are named by paths a stylesheet can read, and load",
      len(urls) >= 6 and all("\\" not in u and not QImage(u).isNull() for u in urls), str(urls[:2]))

# --- the hand: drag the page about, with the Hand tool or with Space held ------------------------------
fit0, zoom0 = v.fit, v.zoom
v.set_zoom(2.5); v.go_to_page(1); pump()
hb, vb = v.horizontalScrollBar(), v.verticalScrollBar()
hb.setValue(hb.maximum() // 2); pump()
annots_before = sum(len(list(pg.annots())) for pg in t.pdoc.doc)


def pan(dx, dy):
    """Press in the window, move the mouse by (dx, dy) on the screen, and let go. The canvas
    scrolls under the mouse, so each event's canvas position is worked out from the viewport."""
    vp = v.viewport().rect().center()
    at = lambda q: v.canvas.mapFrom(v.viewport(), q)  # noqa: E731
    start = (hb.value(), vb.value())
    mouse(v.canvas, "press", at(vp))
    for k in (1, 2, 3):
        mouse(v.canvas, "move", at(vp + QPoint(dx * k // 3, dy * k // 3)))
    mouse(v.canvas, "release", at(vp + QPoint(dx, dy))); pump()
    return hb.value() - start[0], vb.value() - start[1]


w.set_mode("hand")
tb_actions = [x for x in w.toolbar.actions() if x.isVisible()]
check("the Move tool is on the toolbar as an icon alone, just left of Select",
      w.actions_by_name["mode_hand"].isChecked() and v.mode == "hand" and w.actions_by_name["mode_hand"].text() == "Move"
      and tb_actions.index(w.actions_by_name["mode_hand"]) + 1 == tb_actions.index(w.actions_by_name["mode_select"])
      and any(b.defaultAction() is w.actions_by_name["mode_hand"] and b.toolButtonStyle() == Qt.ToolButtonIconOnly
              for b in w.toolbar.findChildren(window.QToolButton)))
v.canvas.setFocus(); mouse(v.canvas, "move", v.canvas.mapFrom(v.viewport(), v.viewport().rect().center()))
check("the hand shows an open hand over the page", v.canvas.cursor().shape() == Qt.OpenHandCursor)
moved = pan(-120, -90)
check("dragging with the hand moves the page with the mouse, both ways", moved == (120, 90), str(moved))
check("the hand leaves the document and the selection alone",
      sum(len(list(pg.annots())) for pg in t.pdoc.doc) == annots_before and v.sel is None and v.sel_annot is None)
w.set_mode("select"); v.canvas.setFocus(); pump()
QTest.keyPress(v.canvas, Qt.Key_Space); pump()
check("holding Space borrows the hand while keeping Select", v.panning() and v.mode == "select"
      and v.canvas.cursor().shape() == Qt.OpenHandCursor)
moved = pan(60, 45)
check("dragging with Space held moves the page and selects no text", moved == (-60, -45) and v.sel is None, str(moved))
QTest.keyRelease(v.canvas, Qt.Key_Space); pump()
mouse(v.canvas, "move", v.page_rects[1].center()); pump()
check("letting go of Space gives Select back", not v.panning() and v.canvas.cursor().shape() != Qt.OpenHandCursor)
v.set_zoom(zoom0, fit=fit0); pump()

def ctrl_wheel(dy):
    from PySide6.QtGui import QWheelEvent
    pos = QPointF(v.viewport().rect().center())
    app.sendEvent(v.viewport(), QWheelEvent(pos, QPointF(v.viewport().mapToGlobal(pos.toPoint())), QPoint(),
                                            QPoint(0, dy), Qt.NoButton, Qt.ControlModifier, Qt.NoScrollPhase, False))


v.set_zoom(0.87); ctrl_wheel(120); pump()
z1 = v.zoom
ctrl_wheel(120); pump()
z2 = v.zoom
ctrl_wheel(-120); ctrl_wheel(-120); pump()
check("Ctrl+wheel zooms by round steps, from an in-between zoom to the next one",
      (round(z1 * 100), round(z2 * 100), round(v.zoom * 100)) == (90, 100, 80), f"{z1} {z2} {v.zoom}")
v.set_zoom(1.0)
for _ in range(3):
    ctrl_wheel(40)
pump()
z1 = v.zoom
ctrl_wheel(40); pump()
check("small touchpad movements add up to one step, not one each", (round(z1 * 100), round(v.zoom * 100)) == (110, 110),
      f"{z1} {v.zoom}")
w.actions_by_name["zoom_in"].trigger(); w.actions_by_name["zoom_in"].trigger(); pump()
check("Zoom In uses the same steps", round(v.zoom * 100) == 150, str(v.zoom))
# zooming keeps its place: the middle of the window, or the spot under the mouse
def spot(pos):
    """Where on its page (in points) the spot at this viewport position is."""
    i, fx, fy = v._spot_at(QPointF(pos))
    return i, round(fx * v.page_size(i)[0]), round(fy * v.page_size(i)[1])


def off_by(a, b):
    return 99 if a[0] != b[0] else max(abs(a[1] - b[1]), abs(a[2] - b[2]))


_mid = v.viewport().rect().center()
v.set_zoom(3.0); v.go_to_page(1); pump()
v.horizontalScrollBar().setValue(v.horizontalScrollBar().maximum() * 3 // 4)
v.verticalScrollBar().setValue(v.verticalScrollBar().value() + 500); pump()
_was = spot(_mid)
w.actions_by_name["zoom_in"].trigger(); pump()
_in = spot(_mid)
w.actions_by_name["zoom_out"].trigger(); w.actions_by_name["zoom_out"].trigger(); pump()
check("Zoom In and Out keep what is in the middle of the window there, not drifting up and left",
      v.horizontalScrollBar().value() > 0 and off_by(_was, _in) <= 2 and off_by(_was, spot(_mid)) <= 2,
      f"{_was} {_in} {spot(_mid)}")
w.zoom_box.textActivated.emit("400%"); pump()
check("so does choosing a zoom from the list", round(v.zoom * 100) == 400 and off_by(_was, spot(_mid)) <= 2, str(spot(_mid)))
_corner = QPoint(v.viewport().width() * 4 // 5, v.viewport().height() // 5)
_was = spot(_corner)
for _dy in (120, -120, -120):
    app.sendEvent(v.viewport(), QWheelEvent(QPointF(_corner), QPointF(v.viewport().mapToGlobal(_corner)), QPoint(),
                                            QPoint(0, _dy), Qt.NoButton, Qt.ControlModifier, Qt.NoScrollPhase, False))
    pump()
check("Ctrl+wheel zooms about the mouse: the spot under it stays under it", round(v.zoom * 100) == 300
      and off_by(_was, spot(_corner)) <= 2, f"{_was} {spot(_corner)} {v.zoom}")
v.set_zoom(zoom0, fit=fit0); pump()
w.set_mode("highlight")
w.open_files([os.path.join(SAMPLES, "scan.png")]); pump()     # an image: opened, but kept out of recent files
check("opening another file goes back to Move, in every tab", w.mode == "hand"
      and all(x.view.mode == "hand" for x in w.doc_tabs()), w.mode)
scan_tab = w.tab
w.detach_tab(scan_tab); scan_tab.pdoc.doc.close(); scan_tab.deleteLater()    # closed unsaved, without the prompt
w.tabs.setCurrentWidget(t); w.set_mode("select"); pump()

# --- move and delete an annotation ------------------------------------------------------------------
v.go_to_page(0); pump()
p0 = t.pdoc.doc[0]
ft = [a for a in p0.annots() if a.type[0] == fitz.PDF_ANNOT_FREE_TEXT][0]
old_rect = fitz.Rect(ft.rect)
c = v.to_canvas(0, old_rect).center().toPoint()
mouse(v.canvas, "press", c); mouse(v.canvas, "move", c + QPoint(50, 30)); mouse(v.canvas, "release", c + QPoint(50, 30))
p0 = t.pdoc.doc[0]
ft2 = [a for a in p0.annots() if a.type[0] == fitz.PDF_ANNOT_FREE_TEXT][0]
check("move annotation", abs(ft2.rect.x0 - old_rect.x0 - 50) < 2, f"{old_rect} -> {ft2.rect}")
from PySide6.QtGui import QKeyEvent  # noqa: E402
QApplication.sendEvent(v.canvas, QKeyEvent(QEvent.KeyPress, Qt.Key_Delete, Qt.NoModifier))
check("delete annotation", not [a for a in t.pdoc.doc[0].annots() if a.type[0] == fitz.PDF_ANNOT_FREE_TEXT])

# --- redaction --------------------------------------------------------------------------------------
on_toolbar = {b.defaultAction() for b in w.toolbar.findChildren(QToolButton)}
check("redaction tools are off the main toolbar",
      not on_toolbar & {w.actions_by_name[n] for n in ("mode_redact", "apply_redactions", "redact_search")})
check("redaction bar hidden until redacting", w.redact_bar.isHidden())
tb_actions = w.toolbar.actions()
check("OCR sits just right of Print", tb_actions[tb_actions.index(w.actions_by_name["print"]) + 1] is w.actions_by_name["ocr"])
v.canvas.setFocus(); pump()
QTest.keyClick(w, Qt.Key_R)
pump()
check("R starts redacting and shows the redaction bar", w.mode == "redact" and w.redact_bar.isVisible()
      and w.redact_count.text().startswith("Nothing marked"), w.mode)
check("redacting starts by selecting text", w.redact_by == "text" and v.redact_by == "text"
      and w.actions_by_name["redact_text"].isChecked())
r = text_pos(v, 0, "12345")
mouse(v.canvas, "press", r.topLeft().toPoint() + QPoint(1, 4))
mouse(v.canvas, "move", r.bottomRight().toPoint() - QPoint(1, 4))
mouse(v.canvas, "release", r.bottomRight().toPoint() - QPoint(1, 4))
check("redaction marked", t.pdoc.redaction_count() == 1)
check("redaction bar counts the marks", w.redact_count.text().startswith("1 area marked"), w.redact_count.text())
mark = next(t.pdoc.doc[0].annots(types=[fitz.PDF_ANNOT_REDACT]))
from kosmospdf.core import REDACT_MARK  # noqa: E402
check("a mark is drawn lightly: a faint mauve outline, no cross", mark.colors["stroke"]
      and all(abs(a - b) < 0.01 for a, b in zip(mark.colors["stroke"], REDACT_MARK)) and mark.opacity < 0.5,
      f"{mark.colors} {mark.opacity}")
from PySide6.QtWidgets import QMenuBar  # noqa: E402
_all_menu = lambda: [x for title, _ in w.MENU for x in w.menu_actions(title)]
check("the menu is behind a menu button at the left end of the toolbar, not in a menu bar",
      not w.findChildren(QMenuBar) and w.menu_button.isVisible() and w.toolbar.isAncestorOf(w.menu_button)
      and w.menu_button.mapTo(w.toolbar, QPoint(0, 0)).x() < 12
      and w.toolbar.actions()[0] is w._toolbar_widgets["menu"]
      and [title for title, _ in w.menu_contents()[1]] == ["File", "Open Recent", "Edit", "View", "Pages", "Tools"]
      and w.menu_contents()[2] == [w.actions_by_name[n] for n in ("preferences", "updates", "about")],
      f"{w.menu_button.mapTo(w.toolbar, QPoint(0, 0)).x()} {[title for title, _ in w.menu_contents()[1]]}")
# The menu is a panel laid over the window, with a subpanel beside it for each section.
_panel, _sub = w.menu_panel, w.menu_panel.sub
w.activateWindow(); settle(100)
w.actions_by_name["menu"].trigger(); settle(300)
_rows = lambda: [r.label() for r in _panel.rows]
check("F10 opens the menu under its button, the caret in its search box, with the sections and no subpanel yet",
      _panel.isVisible() and _panel.search.hasFocus() and w.menu_button.isChecked() and not _sub.isVisible()
      and _panel.parentWidget() is w and _panel.x() < 20 and _panel.y() >= w.menu_button.mapTo(w, QPoint(0, 0)).y() + w.menu_button.height()
      and [r.section for r in _panel.rows if r.section] == ["File", "Open Recent", "Edit", "View", "Pages", "Tools"]
      and "Preferences…" in _rows() and "About Kosmos PDF" in _rows(), f"{_panel.geometry()} {_rows()}")
QTest.mouseClick(next(r for r in _panel.rows if r.section == "Pages"), Qt.LeftButton); settle(200)
check("a click on a section opens its subpanel beside it",
      _sub.isVisible() and _sub.x() > _panel.geometry().right() and _panel.sub_section == "Pages"
      and w.actions_by_name["rotate_left"] in [r.action for r in _sub.list.rows] and w.rect().contains(_sub.geometry()),
      str(_sub.geometry()))
w.grab().save(os.path.join(work, "menu-pages.png"))
QTest.keyClick(_panel.search, Qt.Key_Escape); settle(100)
_closed_sub = _panel.isVisible() and not _sub.isVisible()
QTest.keyClick(_panel.search, Qt.Key_Right); settle(100)
check("Escape closes the subpanel first, and Right opens it again with the keys on its first command",
      _closed_sub and _sub.isVisible() and _sub.list.current.action is w.actions_by_name["rotate_left"])
QTest.keyClick(_panel.search, Qt.Key_Left); settle(100)
QTest.keyClicks(_panel.search, "rotate"); settle(200)
check("typing finds commands in any section, in the panel itself",
      not _sub.isVisible() and len(_rows()) == 3 and all("Rotate" in x for x in _rows())
      and {r.hint for r in _panel.rows} == {"Pages"}, str(_rows()))
QTest.keyClick(_panel.search, Qt.Key_Escape); QTest.keyClick(_panel.search, Qt.Key_Escape); settle(200)
check("Escape clears the search and then closes the menu, and the keys go back to the page",
      not _panel.isVisible() and not w.menu_button.isChecked() and w.tab.view.hasFocus())
QTest.mouseMove(w.menu_button); QTest.mouseClick(w.menu_button, Qt.LeftButton); settle(200)
_opened = _panel.isVisible() and w.menu_button.isChecked()
QTest.mouseClick(w.tab.view.viewport(), Qt.LeftButton, Qt.NoModifier, QPoint(w.tab.view.viewport().width() - 30, 30)); settle(200)
check("the button opens it, and a click anywhere else closes it", _opened and not _panel.isVisible() and not w.menu_button.isChecked())
w.actions_by_name["menu"].trigger(); settle(200)
_had_panel = w.actions_by_name["thumbs"].isChecked()
QTest.keyClicks(_panel.search, w.actions_by_name["thumbs"].text().replace("&", "")); settle(200)
QTest.keyClick(_panel.search, Qt.Key_Return); settle(200)
check("Enter runs the command found, and the menu closes",
      not _panel.isVisible() and w.actions_by_name["thumbs"].isChecked() != _had_panel, str(_rows()))
w.actions_by_name["thumbs"].trigger(); pump()
check("Print sits on the toolbar, just right of Save, and is the File menu's Print",
      tb_actions[tb_actions.index(w.actions_by_name["save"]) + 1] is w.actions_by_name["print"]
      and not w.toolbar.widgetForAction(w.actions_by_name["print"]).icon().isNull())
_size = w.size()
w.resize(w.toolbar.sizeHint().width(), _size.height()); pump()
check("a window as wide as the toolbar shows all of it", not w.toolbar.hidden_actions(),
      f"{w.width()} wide: {[x.text() for x in w.toolbar.hidden_actions()]}")
w.resize(700, _size.height()); pump()
_shown = [x for x in w.toolbar.actions() if x.isVisible()]
_gone = w.toolbar.hidden_actions()
check("a narrow window leaves toolbar items out from the right, and never the menu button at the left",
      _gone and _gone == _shown[-len(_gone):] and w.actions_by_name["mode_label"] in _gone
      and w.actions_by_name["open"] not in _gone and w.menu_button.isVisible()
      and w.menu_button.mapTo(w.toolbar, QPoint(0, 0)).x() < 12 and w.toolbar.width() <= 700,
      f"{len(_gone)} of {len(_shown)} left out, menu at {w.menu_button.geometry()}")
w.resize(w.toolbar.sizeHint().width(), _size.height()); pump()
check("widening the window brings them back", not w.toolbar.hidden_actions())
w.resize(_size); pump()
check("every action stays with the window, so its shortcut works without a menu bar",
      all(act in w.actions() for act in w.actions_by_name.values()))
tools_menu = w.menu_actions("Tools")
check("the Tools menu keeps only Redact for redaction",
      w.actions_by_name["mode_redact"] in tools_menu
      and not {w.actions_by_name[n] for n in ("redact_search", "apply_redactions")} & set(tools_menu)
      and w.actions_by_name["redact_search"] in w.redact_bar.actions()
      and w.actions_by_name["redact_search"].text() == "Search…")
# Part of one line and on into the next, in one drag.
words = t.pdoc.doc[0].get_text("words")
end_of_line = next(k for k in range(len(words) - 1) if words[k][4] == "fox" and words[k + 1][4] == "jumps"
                   and words[k][5:7] != words[k + 1][5:7])
fox, jumps = fitz.Rect(words[end_of_line][:4]), fitz.Rect(words[end_of_line + 1][:4])
a, b = v.to_canvas(0, fox), v.to_canvas(0, jumps)
mouse(v.canvas, "press", a.topLeft().toPoint() + QPoint(1, 4))
mouse(v.canvas, "move", b.bottomRight().toPoint() - QPoint(1, 4))
mouse(v.canvas, "release", b.bottomRight().toPoint() - QPoint(1, 4))
marks = [m.rect for m in t.pdoc.doc[0].annots(types=[fitz.PDF_ANNOT_REDACT])]
check("selecting text across a line break marks just those words, one mark per line",
      len(marks) == 3 and t.pdoc.doc[0].get_textbox(marks[-1]).strip() == "jumps"
      and t.pdoc.doc[0].get_textbox(marks[-2]).strip() == "fox", str([t.pdoc.doc[0].get_textbox(m) for m in marks]))
w.actions_by_name["redact_area"].trigger(); pump()
check("Area switches to drawing a box", w.redact_by == "area" and v.redact_by == "area")
head = text_pos(v, 0, "sample")
mouse(v.canvas, "press", head.topLeft().toPoint() - QPoint(4, 4))
mouse(v.canvas, "move", head.bottomRight().toPoint() + QPoint(4, 4))
mouse(v.canvas, "release", head.bottomRight().toPoint() + QPoint(4, 4))
check("a box drawn in Area mode is marked", t.pdoc.redaction_count() == 4)
pg0 = t.pdoc.doc[0]          # annotations stay valid only while their page does
box = v.to_canvas(0, list(pg0.annots(types=[fitz.PDF_ANNOT_REDACT]))[-1].rect)
from kosmospdf.pageview import ShoulderButton  # noqa: E402
mouse(v.canvas, "move", box.center().toPoint(), Qt.NoButton); pump()
mb = v.mark_button
check("hovering over a mark shows its shoulder button, the same as a note's",
      isinstance(mb, ShoulderButton) and mb.isVisible() and mb.popupMode() == QToolButton.InstantPopup
      and mb.geometry().topLeft() == QPoint(round(box.right()) + 3, round(box.top())), str(mb and mb.geometry()))
mouse(v.canvas, "move", (box.topRight() + QPointF(2, 5)).toPoint(), Qt.NoButton); pump()
check("it stays while the mouse crosses to it", mb.isVisible())
click_menu_item(mb, None)
check("clicking the button only opens its menu", t.pdoc.redaction_count() == 4)
click_menu_item(mb, "Remove mark")
check("Remove mark in its menu removes just that mark", t.pdoc.redaction_count() == 3 and mb.isHidden())
t.pdoc.undo(); pump()
check("undo brings the mark back", t.pdoc.redaction_count() == 4)
w.redact_bar.grab().save(os.path.join(OUT, "02b-redact-bar.png"))
w.set_redact_style("white")
check("the redaction style is remembered", dialogs.settings().value("redact/style") == "white"
      and w.redact_style_button.text() == "White Boxes")
asked = []
QFileDialog.getSaveFileName = staticmethod(lambda parent, title, start, *a: (asked.append(start) or start, ""))
original_text, n_tabs = t.pdoc.doc[0].get_text(), w.tabs.count()
w.apply_redactions(); pump()
ct = w.tab
want_path = os.path.join(work, "sample - Redacted.pdf")
check("Save Redacted Copy saves a new copy beside the original, named for it",
      ct is not t and w.tabs.count() == n_tabs + 1 and asked == [want_path] and ct.pdoc.path == want_path
      and os.path.exists(want_path), f"{asked} {ct.pdoc.path}")
saved = fitz.open(want_path)
check("the copy has the marked content removed, and no marks left",
      saved[0].get_text().count("12345") == original_text.count("12345") - 1
      and not any(True for p in saved for _ in p.annots(types=[fitz.PDF_ANNOT_REDACT])))
boxes = [d for d in saved[0].get_drawings() if d.get("fill") == (1.0, 1.0, 1.0) and d.get("color") == (0.0, 0.0, 0.0)]
check("white style: each redacted area is a white box with a black border", len(boxes) == 4, str(len(boxes)))
grey = t.pdoc.redacted_copy("grey")
grey_boxes = [d for d in grey.doc[0].get_drawings() if d.get("fill") and abs(d["fill"][0] - 0.82) < 0.01
              and d.get("color") is None]
check("grey style: each redacted area is a light grey box", len(grey_boxes) == 4, str(len(grey_boxes)))
saved.close()
w.set_redact_style("black")
check("the original is untouched: the same text, its marks still there",
      t.pdoc.doc[0].get_text() == original_text and t.pdoc.redaction_count() == 4)
check("the copy has no undo history to bring the text back", not ct.pdoc.can_undo())
check("making the copy ends redacting", w.mode == "select" and w.redact_bar.isHidden())
w.close_tab(ct); w.tabs.setCurrentWidget(t); pump()
for _ in range(3):
    t.pdoc.undo()
check("undo takes the marks off the original again", t.pdoc.redaction_count() == 0)
w.set_mode("redact"); w.set_redact_by("text")
w.actions_by_name["redact_done"].trigger()
check("Done hides the redaction bar", w.mode == "select" and w.redact_bar.isHidden())

# --- Bates numbering, including the rotated page ------------------------------------------------------
t.pdoc.checkpoint()
nxt = dialogs.stamp_bates(t.pdoc.doc, 1, "CRAIG", 6, "", "Bottom right", 10, 24, True)
t.pdoc.edited(range(t.pdoc.page_count))
ok = True
for i, page in enumerate(t.pdoc.doc):
    hits = page.search_for(f"CRAIG{i + 1:06d}")
    if not hits:
        ok = False; continue
    vr = hits[0] * page.rotation_matrix
    ok &= vr.x1 > page.rect.width - 60 and vr.y1 > page.rect.height - 40
check("Bates on every page, bottom right (incl. rotated)", ok and nxt == 7)
pump(200)
w.grab().save(os.path.join(OUT, "03-bates.png"))

# --- flatten -------------------------------------------------------------------------------------------
t.pdoc.flatten()
check("flatten removes annotations", sum(len(list(p.annots())) for p in t.pdoc.doc) == 0)

# --- save and reopen ---------------------------------------------------------------------------------------
out_path = os.path.join(work, "saved.pdf")
w.tabs.setCurrentWidget(t); pump()
had_dot = w._badges["save"]
w._write(t, out_path)
check("saving clears the dot on Save", had_dot and not w._badges["save"])
d = fitz.open(out_path)
check("saved file reopens", d.page_count == 6 and "CRAIG000006" in d[5].get_text())
d.close()

# --- combine PDF + image ----------------------------------------------------------------------------------
out = fitz.open()
from kosmospdf.core import load_any  # noqa: E402
out.insert_pdf(load_any(os.path.join(work, "second.pdf")))
out.insert_pdf(load_any(os.path.join(work, "scan.png"), "Letter"))
check("combine pdf + image", out.page_count == 4 and out[3].rect == fitz.Rect(0, 0, 612, 792))

# --- OCR the image page (synchronously wait for the QProcess) -------------------------------------------------
img_doc = PdfDocument(load_any(os.path.join(work, "scan.png"), "Letter"), title="scan.pdf")
it = w.add_doc(img_doc)
check("image has no text before OCR", not img_doc.doc[0].get_text().strip())
pump(10)
check("OCR button gets a dot for a scan", img_doc.needs_ocr() and w._badges["ocr"]
      and w.ocr_button.toolButtonStyle() == Qt.ToolButtonTextBesideIcon)
import time  # noqa: E402


def wait_for(job, seconds=300):
    """Pump until the external job ends (or give up, so a stuck tool fails the test rather than hanging it)."""
    deadline = time.monotonic() + seconds
    while job.proc.state() != job.proc.ProcessState.NotRunning:
        if time.monotonic() > deadline:
            print(f"FAIL {job.label} still running after {seconds}s; killed. Output so far: {job.log[-6:]}")
            job.proc.kill()
        job.proc.waitForFinished(100); pump(5)


job = window.ExternalJob(w, it, ["-l", "eng", "--skip-text", "--output-type", "pdf"], "OCR")
wait_for(job)
pump(20)
check("OCR adds searchable text", "quick brown fox" in img_doc.doc[0].get_text(), img_doc.doc[0].get_text()[:60])
check("OCR dot goes once the text is there", not img_doc.needs_ocr() and not w._badges["ocr"])
check("Save has a dot while there are unsaved changes", img_doc.modified and w._badges["save"])

# --- PDF/A ----------------------------------------------------------------------------------------------------
job = window.ExternalJob(w, it, ["--skip-text", "--tesseract-timeout", "0", "--output-type", "pdfa-2"], "PDF/A")
wait_for(job)
pump(20)
meta = img_doc.doc.xref_get_key(-1, "Root")
xmp = img_doc.doc.get_xml_metadata()
check("PDF/A-2 output", "pdfaid:part" in xmp and ("<pdfaid:part>2" in xmp or 'pdfaid:part="2"' in xmp), xmp[xmp.find("pdfaid"):][:60])

# --- tabs: move to new window and back --------------------------------------------------------------------------
n_before = len(window.WINDOWS)
w.move_tab_to_new_window(it)
pump()
w2 = window.WINDOWS[-1]
check("tab to new window", len(window.WINDOWS) == n_before + 1 and it.main_window() is w2)
w2.move_tab_to(it, w)
pump(50)
check("tab back; empty window closes", it.main_window() is w and w2 not in window.WINDOWS)

# --- pages dropped onto another tab in the tab bar ------------------------------------------------------------------
w.tabs.setCurrentWidget(t)
from PySide6.QtGui import QDragMoveEvent  # noqa: E402
tb = w.tabs.tabBar()
target = 1
mime = pages_mime(t.pdoc, [0])
before = w.tabs.widget(target).pdoc.page_count
tb.dropEvent(QDropEvent(QPointF(tb.tabRect(target).center()), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))
check("drop pages on a tab appends", w.tabs.widget(target).pdoc.page_count == before + 1)

# --- dragging thumbnails with the real mouse path ------------------------------------------------------------
w.tabs.setCurrentWidget(t)
pump(50)
th = t.thumbs
check("thumbnail viewport accepts drops", th.viewport().acceptDrops() and th.dragEnabled())
from kosmospdf import thumbs as thumbs_mod  # noqa: E402
started = []


class FakeDrag:
    def __init__(self, src): pass
    def setMimeData(self, m): started.append(m)
    def setPixmap(self, pm): pass
    def exec(self, *a): return Qt.IgnoreAction


real_drag, thumbs_mod.QDrag = thumbs_mod.QDrag, FakeDrag
c = th.visualRect(th.model().index(1, 0)).center()
mouse(th.viewport(), "press", c)
for dy in (5, 15, 30, 60):
    mouse(th.viewport(), "move", c + QPoint(0, dy))
mouse(th.viewport(), "release", c + QPoint(0, 60))
thumbs_mod.QDrag = real_drag
check("mouse drag on a thumbnail starts a page drag", started and started[0].hasFormat("application/x-kosmospdf-pages"))

# --- drop mark before the first page, and auto-scroll near the edge ----------------------------------------------
from PySide6.QtGui import QDragMoveEvent  # noqa: E402
from PySide6.QtCore import QMimeData  # noqa: E402


def drag_move(pane, pos, mime):
    ev = QDragMoveEvent(QPoint(pos), Qt.MoveAction | Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
    pane.dragMoveEvent(ev)
    pump(5)


mime = pages_mime(t.pdoc, [2])
th.scrollToTop(); pump()
drag_move(th, th.visualRect(th.model().index(0, 0)).center() - QPoint(0, 30), mime)
img = th.viewport().grab().toImage()
accent = th.colors.accent.name()
top_rows = [y for y in range(0, 6) if any(img.pixelColor(x, y).name() == accent for x in range(10, img.width() - 10))]
check("drop mark shows above the first page", th._drop_at == 0 and top_rows, f"drop_at={th._drop_at} rows={top_rows}")
th.dragLeaveEvent(None)
th.verticalScrollBar().setValue(th.verticalScrollBar().maximum()); pump()
start_val = th.verticalScrollBar().value()
drag_move(th, QPoint(th.viewport().width() // 2, 5), mime)
for _ in range(20):
    th._scroll_timer.isActive() and th._auto_scroll()
check("holding a page near the top scrolls the pane", start_val > 0 and th.verticalScrollBar().value() < start_val,
      f"{start_val} -> {th.verticalScrollBar().value()}")
th.dragLeaveEvent(None)
check("panel border is 1px", t.splitter.handleWidth() == 1)
check("the panel border takes the accent colour while it's held",
      f"QSplitter::handle:pressed {{ background:{w.colors.accent.name()}; }}" in QApplication.instance().styleSheet())

# --- typewriter stays open while the font size changes ---------------------------------------------------------
w.set_mode("typewriter")
v = t.view
v.go_to_page(1); pump()
p0 = v.page_rects[1].topLeft() + QPoint(80, 80)
mouse(v.canvas, "press", p0); pump()
ed = v.editor
ed.setPlainText("Size change")
w.font_size.setFocus(); pump(20)
check("note stays open when font box gets focus", v.editor is ed and ed.isVisible())
w.font_size.setValue(18); pump(20)
check("new size applies to the open note", ed.font_size == 18 and v.editor is ed)
mouse(v.canvas, "press", v.page_rects[1].topLeft() + QPoint(300, 500)); pump(20)
pg1 = t.pdoc.doc[1]
notes = [a for a in pg1.annots() if a.type[0] == fitz.PDF_ANNOT_FREE_TEXT]
from kosmospdf.core import parse_da_fontsize  # noqa: E402
check("clicking the page saves the note at the new size",
      len(notes) == 1 and parse_da_fontsize(t.pdoc.doc, notes[0]) == 18, str([a.info.get("content") for a in notes]))
if v.editor:
    v.editor.setPlainText(""); v.editor.commit()
w.font_size.setValue(12)
w.set_mode("select")

# --- editing an existing note: hidden while editing (no ghost), undo restores it --------------------------------
HIDDEN = fitz.PDF_ANNOT_IS_HIDDEN


def note_on(i):
    page = t.pdoc.doc[i]
    notes = [(a.info.get("content"), a.flags, fitz.Rect(a.rect)) for a in page.annots() if a.type[0] == fitz.PDF_ANNOT_FREE_TEXT]
    return notes[0] if notes else None


w.set_mode("typewriter")
text0, flags0, rect0 = note_on(1)
c = v.to_canvas(1, rect0).center().toPoint()
depth = len(t.pdoc._undo)
mouse(v.canvas, "press", c); pump()
check("clicking a note opens it for editing", v.editor is not None and v.editor.toPlainText() == text0)
check("note is hidden while being edited", note_on(1)[1] & HIDDEN)
v.editor.commit(); pump()
check("closing an unchanged note records no edit", len(t.pdoc._undo) == depth and not note_on(1)[1] & HIDDEN)
mouse(v.canvas, "press", c); pump()
v.editor.setPlainText("Edited note"); v.editor.commit(); pump()
check("edited note is saved and visible", note_on(1)[0] == "Edited note" and not note_on(1)[1] & HIDDEN)
t.pdoc.undo(); pump()
check("undo brings back the original note, visible", note_on(1)[0] == text0 and not note_on(1)[1] & HIDDEN)
w.set_mode("select")

# --- firm highlight colours, eraser, recolour, and selecting highlighted text ---------------------------------
from kosmospdf.pageview import HIGHLIGHT_COLORS  # noqa: E402


def highlights(i):
    page = t.pdoc.doc[i]
    return [(a.xref, tuple(round(c, 3) for c in a.colors["stroke"])) for a in page.annots(types=[fitz.PDF_ANNOT_HIGHLIGHT])]


def drag(a, b):
    mouse(v.canvas, "press", a); mouse(v.canvas, "move", b); mouse(v.canvas, "release", b); pump()


rnd = lambda rgb: tuple(round(c, 3) for c in rgb)  # noqa: E731
menu_items = [a.text() for a in w.color_button.menu().actions() if a.text()] if w.color_button.menu() else []
check("colour button offers the firm colours and Clear",
      menu_items == ["Yellow", "Green", "Purple", "Beige", "Clear (remove highlights)"], str(menu_items))
check("default highlight colour is the firm yellow", rnd(w.hl_color) == rnd((1.0, 1.0, 166 / 255)))
v.go_to_page(3); pump()
w.set_mode("highlight")
w.set_hl_color(HIGHLIGHT_COLORS["Green"])
r = text_pos(v, 3, "Confidential")
drag(r.topLeft().toPoint() + QPoint(1, 4), r.bottomRight().toPoint() - QPoint(1, 4))
check("highlight in firm green", [c for _, c in highlights(3)] == [rnd(HIGHLIGHT_COLORS["Green"])])

w.set_mode("select")
green, purple = rnd(HIGHLIGHT_COLORS["Green"]), rnd(HIGHLIGHT_COLORS["Purple"])
lazy, jumps = text_pos(v, 3, "lazy"), text_pos(v, 3, "jumps")
drag(lazy.topLeft().toPoint() + QPoint(1, 4), lazy.bottomRight().toPoint() - QPoint(1, 4))
w.actions_by_name["mode_highlight"].trigger(); pump()
check("Highlight button highlights the selected text and stays in Select",
      [c for _, c in highlights(3)] == [green, green] and w.mode == "select"
      and w.actions_by_name["mode_select"].isChecked(), str(highlights(3)))
drag(jumps.topLeft().toPoint() + QPoint(1, 4), jumps.bottomRight().toPoint() - QPoint(1, 4))
w.set_hl_color(HIGHLIGHT_COLORS["Purple"]); pump()
check("choosing a colour highlights the selected text in it", sorted(c for _, c in highlights(3)) == sorted([green, green, purple])
      and w.mode == "select")
drag(jumps.topLeft().toPoint() + QPoint(1, 4), lazy.bottomRight().toPoint() - QPoint(1, 4))
w.set_hl_color(None); pump()
check("Clear removes the highlights under the selected text", [c for _, c in highlights(3)] == [green])
w.set_hl_color(HIGHLIGHT_COLORS["Green"])
check("the button shows the colour under the highlighter, with an arrow for the colours",
      w.color_button.defaultAction() is w.actions_by_name["mode_highlight"]
      and w.color_button.popupMode() == QToolButton.MenuButtonPopup)

w.set_mode("select")
drag(r.topLeft().toPoint() + QPoint(2, 4), text_pos(v, 3, "12345").bottomRight().toPoint() - QPoint(1, 4))
check("dragging over a highlight still selects text", "onfidential account 12345" in v.selected_text() and v.sel_annot is None,
      repr(v.selected_text()))
v.clear_selection()
mouse(v.canvas, "move", r.center().toPoint(), Qt.NoButton); pump()
check("hovering over a highlight keeps the text cursor", v.canvas.cursor().shape() == Qt.IBeamCursor,
      str(v.canvas.cursor().shape()))
mouse(v.canvas, "press", r.center().toPoint()); mouse(v.canvas, "release", r.center().toPoint()); pump()
check("clicking a highlight doesn't select it as an object", v.sel_annot is None)
drag(r.topLeft().toPoint() + QPoint(1, 4), r.bottomRight().toPoint() - QPoint(1, 4))
w.set_hl_color(HIGHLIGHT_COLORS["Purple"]); pump()
check("selecting highlighted text and picking a colour recolours it (no stacking)",
      [c for _, c in highlights(3)] == [rnd(HIGHLIGHT_COLORS["Purple"])], str(highlights(3)))
t.pdoc.undo(); pump()
check("undo brings back the old colour", [c for _, c in highlights(3)] == [green])

w.set_mode("highlight")
w.set_hl_color(None)
drag(r.center().toPoint() - QPoint(10, 0), r.center().toPoint() + QPoint(10, 0))
check("eraser: dragging across removes the highlight", highlights(3) == [])
w.set_hl_color(HIGHLIGHT_COLORS["Beige"])
drag(r.topLeft().toPoint() + QPoint(1, 4), r.bottomRight().toPoint() - QPoint(1, 4))
w.set_hl_color(None)
mouse(v.canvas, "press", r.center().toPoint()); mouse(v.canvas, "release", r.center().toPoint()); pump()
check("eraser: clicking removes the highlight", highlights(3) == [])
w.set_hl_color(HIGHLIGHT_COLORS["Yellow"])
w.set_mode("select")

# --- double-click a word, then drag: extends a whole word at a time --------------------------------------------
w.set_mode("select")
v.go_to_page(4); pump()
brown = text_pos(v, 4, "brown").center().toPoint()
for kind in ("press", "release", "double"):
    mouse(v.canvas, kind, brown)
check("double-click selects a word", v.selected_text() == "brown", repr(v.selected_text()))
jr = text_pos(v, 4, "jumps")
mouse(v.canvas, "move", QPoint(int(jr.left() + jr.width() * 0.5), int(jr.center().y())))
sel = v.selected_text()
check("dragging after a double-click extends by characters", sel.startswith("brown fox ju") and sel != "brown fox jumps", repr(sel))
qr = text_pos(v, 4, "quick")
mouse(v.canvas, "move", QPoint(int(qr.left() + qr.width() * 0.6), int(qr.center().y())))
sel = v.selected_text()
check("dragging back keeps the whole first word, by characters", sel.endswith(" brown") and 6 < len(sel) < len("quick brown"),
      repr(sel))
mouse(v.canvas, "release", QPoint(int(qr.left() + qr.width() * 0.6), int(qr.center().y())))
check("selection stays after release", v.selected_text() == sel)
v.clear_selection()

# --- drag handle on the typewriter box --------------------------------------------------------------------------
w.set_mode("typewriter")
v.go_to_page(5); pump()
start = v.page_rects[5].topLeft() + QPoint(100, 120)
mouse(v.canvas, "press", start); pump()
ed = v.editor
ed.setPlainText("Movable note"); pump()
hd = ed.handle
check("typewriter box has a drag handle on its left", hd.isVisible() and hd.geometry().right() <= ed.geometry().left() + 1)
from PySide6.QtTest import QTest  # noqa: E402
w.activateWindow(); pump()
hc = hd.geometry().center()
# Window-level events (as a real mouse sends), so Qt's click-focus rules apply too.
QTest.mousePress(hd, Qt.LeftButton, Qt.NoModifier, hd.rect().center())
for k in range(1, 5):   # targets are fixed page positions, converted into the (moving) handle's coordinates
    QTest.mouseMove(hd, hd.mapFrom(v.canvas, hc + QPoint(15 * k, 10 * k))); pump(3)
QTest.mouseRelease(hd, Qt.LeftButton, Qt.NoModifier, hd.mapFrom(v.canvas, hc + QPoint(60, 40))); pump()
check("dragging the handle moves the box and keeps it open", v.editor is ed and hd.geometry().center() - hc == QPoint(60, 40),
      str(hd.geometry().center() - hc))
mouse(v.canvas, "press", v.page_rects[5].topLeft() + QPoint(400, 600)); pump()
if v.editor:
    v.editor.commit()
pg5 = t.pdoc.doc[5]
nt = [fitz.Rect(a.rect) for a in pg5.annots() if a.type[0] == fitz.PDF_ANNOT_FREE_TEXT]
want = fitz.Point(100 + 60, 120 + 40) / v.zoom
check("note is saved where the handle left it", nt and abs(nt[0].x0 - want.x) < 1 and abs(nt[0].y0 - want.y) < 1, f"{nt} want {want}")
del t.pdoc._undo[:-5]       # leave room under the undo cap (20 steps) so one more step can be counted
depth = len(t.pdoc._undo)
mouse(v.canvas, "press", v.to_canvas(5, nt[0]).center().toPoint()); pump()
hd = v.editor.handle
mouse(hd, "press", hd.rect().center()); mouse(hd, "move", hd.rect().center() + QPoint(-30, 50))
mouse(hd, "release", hd.rect().center() + QPoint(-30, 50)); pump()
v.editor.commit(); pump()
pg5 = t.pdoc.doc[5]
nt2 = [fitz.Rect(a.rect) for a in pg5.annots() if a.type[0] == fitz.PDF_ANNOT_FREE_TEXT]
check("moving an existing note with the handle is one edit", len(t.pdoc._undo) == depth + 1 and len(nt2) == 1
      and abs(nt2[0].x0 - (nt[0].x0 - 30 / v.zoom)) < 1, f"{nt2}")
t.pdoc.undo(); pump()
pg5 = t.pdoc.doc[5]
check("undo puts the note back", [round(a.rect.x0) for a in pg5.annots() if a.type[0] == fitz.PDF_ANNOT_FREE_TEXT] == [round(nt[0].x0)])
mouse(v.canvas, "press", v.page_rects[5].topLeft() + QPoint(200, 300)); pump()
ed = v.editor
ed.setPlainText("Nudge me"); pump()
g0 = ed.geometry().topLeft()
QTest.mouseClick(ed.handle, Qt.LeftButton, Qt.NoModifier, ed.handle.rect().center()); pump()
check("clicking the handle keeps the note open and focuses the handle",
      v.editor is ed and QApplication.focusWidget() is ed.handle, type(QApplication.focusWidget()).__name__)
for _ in range(3):
    QTest.keyClick(ed.handle, Qt.Key_Right)
QTest.keyClick(ed.handle, Qt.Key_Down, Qt.ShiftModifier); pump()
check("arrow keys nudge 1px, Shift+arrow 10px", ed.geometry().topLeft() - g0 == QPoint(3, 10), str(ed.geometry().topLeft() - g0))
QTest.keyClick(ed.handle, Qt.Key_Return); pump()
check("Enter returns to typing", QApplication.focusWidget() is ed and v.editor is ed)
QTest.mouseClick(v.canvas, Qt.LeftButton, Qt.NoModifier, v.page_rects[5].topLeft() + QPoint(450, 650)); pump()
if v.editor:
    v.editor.commit(); pump()
pg5 = t.pdoc.doc[5]
nudged = [fitz.Rect(a.rect) for a in pg5.annots() if a.type[0] == fitz.PDF_ANNOT_FREE_TEXT and a.info.get("content") == "Nudge me"]
want = fitz.Point(200 + 3, 300 + 10) / v.zoom
check("nudged note is saved at its new spot", nudged and abs(nudged[0].x0 - want.x) < 0.5 and abs(nudged[0].y0 - want.y) < 0.5,
      f"{nudged} want {want}")
# --- corner button: Cut / Delete menu (two clicks, so no accidental deletes) -------------------------------------

def notes_on(i):
    page = t.pdoc.doc[i]
    return [(a.info.get("content"), a.flags) for a in page.annots() if a.type[0] == fitz.PDF_ANNOT_FREE_TEXT]


mouse(v.canvas, "press", v.page_rects[5].topLeft() + QPoint(150, 420)); pump()
ed = v.editor
ed.setPlainText("Keep me"); pump()
bt = ed.remove_button
check("note box has a corner remove button", bt.isVisible() and bt.geometry().left() >= ed.geometry().right())
check("its menu offers only Delete note", [a.text() for a in bt.menu().actions()] == ["Delete note"])
click_menu_item(bt, None)
check("opening and dismissing the menu keeps the note open", v.editor is ed and ed.isVisible())
before = len(notes_on(5))
click_menu_item(bt, "Delete note")
check("Delete on a new note discards it", v.editor is None and len(notes_on(5)) == before)

existing = [a for a in t.pdoc.doc[5].annots() if a.type[0] == fitz.PDF_ANNOT_FREE_TEXT and a.info.get("content") == "Nudge me"]
pg5 = t.pdoc.doc[5]
er = fitz.Rect([a.rect for a in pg5.annots() if a.info.get("content") == "Nudge me"][0])
mouse(v.canvas, "press", v.to_canvas(5, er).center().toPoint()); pump()
del t.pdoc._undo[:-5]
depth = len(t.pdoc._undo)
click_menu_item(v.editor.remove_button, "Delete note")
check("Delete removes an existing note", "Nudge me" not in [c for c, _ in notes_on(5)] and len(t.pdoc._undo) == depth + 1)
t.pdoc.undo(); pump()
check("undo restores the deleted note, visible",
      [f & fitz.PDF_ANNOT_IS_HIDDEN for c, f in notes_on(5) if c == "Nudge me"] == [0], str(notes_on(5)))
w.set_mode("select")

# --- recent documents ------------------------------------------------------------------------------------------
recent = window.recent_files()
check("opened and saved files are in Recent, newest first",
      recent[:4] == [out_path, os.path.join(work, "sample - Redacted.pdf"), os.path.join(work, "second.pdf"),
                     os.path.join(work, "sample.pdf")], str(recent[:4]))
extra = os.path.join(work, "extra.pdf")
shutil.copy(os.path.join(work, "second.pdf"), extra)
window.remember_recent(extra)
window.remember_recent(os.path.join(work, "gone.pdf"))
acts = [item for item in w.recent_rows() if isinstance(item, tuple)]
check("missing files are greyed out as not found", acts[0][1] == "not found" and not acts[0][0].isEnabled())
check("entries show the file name and folder", acts[1][0].text() == "extra.pdf" and acts[1][1] == window.short_folder(extra)
      and acts[1][0].isEnabled(), f"{acts[1][0].text()} {acts[1][1]}")
check("the menu's Open Recent section holds them, and Clear at its end",
      w.menu_actions("Open Recent")[:2] == [acts[0][0], acts[1][0]] and w.menu_actions("Open Recent")[-1] is w.clear_recent_action)
acts = [x for x, _ in acts]
n_tabs = w.tabs.count()
acts[1].trigger(); pump()
check("choosing a recent file opens it", w.tabs.count() == n_tabs + 1 and w.tab.pdoc.path == extra)
w.close_tab(w.tab)
w.fill_recent_menu()
_listed = [x for x in w.open_recent_menu.actions() if x.toolTip() and not x.text().startswith("Clear")]
check("the Open button's arrow lists the same recent files, by name and folder",
      w.open_button.popupMode() == QToolButton.MenuButtonPopup and w.open_button.menu() is w.open_recent_menu
      and [x.toolTip() for x in _listed] == window.recent_files()
      and any(x.text().startswith("&1  extra.pdf\t") for x in _listed)
      and [x.text().endswith("not found") for x in _listed if "gone.pdf" in x.text()] == [True], str([x.text() for x in _listed]))
[x for x in w.open_recent_menu.actions() if x.toolTip() == extra][0].trigger(); pump()
check("and choosing one there opens it", w.tabs.count() == n_tabs + 1 and w.tab.pdoc.path == extra)
w.close_tab(w.tab)
w.clear_recent_action.trigger()
w.fill_recent_menu()
check("Clear empties the list", window.recent_files() == [] and not w.open_recent_menu.actions()[0].isEnabled()
      and [x.isEnabled() for x in w.menu_actions("Open Recent")] == [False])

# --- dark-mode fallback (for Flatpak, when the desktop theme isn't visible) --------------------------------------
from PySide6.QtGui import QColor, QPalette as _QP  # noqa: E402
from kosmospdf.theme import choose_palette  # noqa: E402
light = _QP(); light.setColor(_QP.Window, QColor("#faf9f8"))
dark_ok = _QP(); dark_ok.setColor(_QP.Window, QColor("#333339"))
check("dark desktop + light palette -> Kosmos dark palette",
      choose_palette(True, light).color(_QP.Window).name() == "#2e3440")
check("palette kept when it already matches", choose_palette(True, dark_ok) is dark_ok and choose_palette(False, light) is light)

# --- terms of use (the Windows build asks before first use) --------------------------------------------------------
check("the terms aren't accepted to begin with", not dialogs.terms_accepted())
td = dialogs.TermsDialog()
check("the terms dialog shows the terms, and I agree is off until the box is ticked",
      "NO WARRANTY" in td.text.toPlainText() and not td.ok.isEnabled() and td.quit.isEnabled())
td.agree.setChecked(True)
check("ticking the box enables I agree", td.ok.isEnabled())
td.ok.click()
check("agreeing is remembered, so the dialog isn't shown again", td.result() == QDialog.Accepted and dialogs.terms_accepted())
td2 = dialogs.TermsDialog(); td2.quit.click()
check("Quit declines without changing the answer", td2.result() == QDialog.Rejected and dialogs.terms_accepted())
dialogs.settings().setValue("terms/accepted", "0000-00-00")
check("a new version of the terms asks again", not dialogs.terms_accepted())

# --- single-instance handoff (on a private socket, never the real app's) ------------------------------------------
from kosmospdf import app as appmod  # noqa: E402
appmod.SOCKET_PATH = os.path.join(tempfile.mkdtemp(prefix="kosmospdf-test-sock-"), "s.sock")
check("no running instance -> handoff declines", appmod.send_to_running(["/x.pdf"]) is False)
received = []
server = appmod.InstanceServer(lambda files, token: received.append((files, token)))


def send_to_running(files, token=None):
    """As another launch would, from its own process: on Windows the sender waits for the
    running copy's answer, which here needs this process's event loop to run meanwhile."""
    import threading
    result = []
    t = threading.Thread(target=lambda: result.append(appmod.send_to_running(files, token)))
    t.start()
    while t.is_alive():
        pump(5)
    return result[0]


check("handoff reaches the running instance", send_to_running(["/a.pdf", "/b.pdf"]) and (pump(30) or True)
      and received == [(["/a.pdf", "/b.pdf"], None)], str(received))
send_to_running(["/c.pdf"], token="wayland-token-123")
for _ in range(200):          # (it arrives by way of a thread)
    pump(5)
    if len(received) > 1:
        break
check("on Wayland, the launch's activation token goes along with the files",
      received[-1] == (["/c.pdf"], "wayland-token-123"), str(received[-1]))
import json as _json  # noqa: E402
if appmod.WINDOWS:
    stranger, _ = appmod._connect()         # knows the port but sends no secret: not a launch of Kosmos PDF
    stranger.sendall(_json.dumps({"files": ["/d.pdf"]}).encode()); stranger.close(); pump(30)
    check("on Windows, a message without the secret is ignored", received[-1] == (["/c.pdf"], "wayland-token-123"))
    os.remove(appmod.SOCKET_PATH)
    check("no note of a running copy -> handoff declines", appmod.send_to_running(["/e.pdf"]) is False)
else:
    old, _ = appmod._connect()
    old.sendall(_json.dumps(["/d.pdf"]).encode()); old.close()
    for _ in range(200):          # (by way of a thread, as above: waited for, not given a fixed time)
        pump(5)
        if len(received) > 2:
            break
    check("a launch of an earlier version (files only) is still understood", received[-1] == (["/d.pdf"], None))
check("app modules don't load QtNetwork", "PySide6.QtNetwork" not in sys.modules)
os.environ.pop("DESKTOP_STARTUP_ID", None)
appmod.finish_startup_notification()   # nothing to finish: returns quietly
from kosmospdf import x11  # noqa: E402
saved_display = os.environ.pop("DISPLAY", None)
x11.bring_to_current_workspace(12345)       # no X display (e.g. Wayland, or offscreen): does nothing
x11.finish_startup_notification("abc_TIME1")
if saved_display is not None:
    os.environ["DISPLAY"] = saved_display
check("without an X display, the window-manager requests quietly do nothing", True)
class Win:   # a stand-in window: when it was last used, and whether it's on the workspace in view
    def __init__(self, used, here):
        self.last_used, self.here = used, here


older_here, newest_elsewhere, oldest = Win(5, True), Win(9, False), Win(1, True)
pick = appmod.window_for_files
check("a file from another launch goes to the window used most recently",
      pick([oldest, newest_elsewhere, older_here]) is newest_elsewhere)
check("…but one on the workspace in view comes first",
      pick([oldest, newest_elsewhere, older_here], lambda x: x.here) is older_here)
check("…and with none on this workspace, or where that can't be told, the most recent still wins",
      pick([Win(2, False), newest_elsewhere], lambda x: x.here) is newest_elsewhere
      and pick([oldest, newest_elsewhere], lambda x: None) is newest_elsewhere)
w_new = window.MainWindow()
check("opening a window counts as using it", w_new.last_used > w.last_used)
w_new.close(); pump()
n_tabs = w.tabs.count()
appmod.open_from_another_launch([os.path.join(work, "second.pdf")])
pump()
check("a file from another launch opens in a tab of the existing window", w.tabs.count() == n_tabs + 1 or
      any(tab.pdoc.title == "second.pdf" for tab in w.doc_tabs()))
check("handoff without a startup id is quiet", True)

# --- startup: the window first, then the document --------------------------------------------------------------
appmod.defer_import("colorsys")         # a module nothing here has loaded yet
import colorsys  # noqa: E402
check("deferred module isn't loaded by an import", type(colorsys) is appmod.DeferredModule)
check("deferred module loads on first use", colorsys.rgb_to_hsv(1, 0, 0) == (0, 1, 1)
      and type(sys.modules["colorsys"]) is not appmod.DeferredModule)
from kosmospdf import theme  # noqa: E402
check("icons drawn only at the sizes shown", theme.icon_sizes() == [12, 16], str(theme.icon_sizes()))
shutil.copy(os.path.join(work, "second.pdf"), os.path.join(work, "startup.pdf"))   # not open anywhere yet
w2 = window.MainWindow()
w2.show()
w2.open_when_shown([os.path.join(work, "startup.pdf")])
check("window says what it's opening, with no busy cursor", w2.empty.text().startswith("Opening startup.pdf")
      and not w2.doc_tabs() and QApplication.overrideCursor() is None)
pump(30)
check("document opens once the window is drawn", len(w2.doc_tabs()) == 1 and w2.empty.text() == window.EMPTY_TEXT
      and QApplication.overrideCursor() is None, f"{len(w2.doc_tabs())} tabs, {w2.empty.text()!r}")
for tab in w2.doc_tabs():
    tab.pdoc.modified = False
w2.close()
pump()

# --- scans without text ---------------------------------------------------------------------------------------
from kosmospdf.core import page_needs_ocr  # noqa: E402
scan = fitz.open(os.path.join(work, "scanned-letter.pdf"))
check("sample scan has no text, and every page needs OCR",
      not any(p.get_text().strip() for p in scan) and all(page_needs_ocr(p) for p in scan))
check("a text PDF doesn't need OCR", PdfDocument(fitz.open(os.path.join(work, "sample.pdf"))).needs_ocr() is False)
mixed = PdfDocument(fitz.open(os.path.join(work, "sample.pdf")))
mixed.insert_doc(scan, 3)
check("one scanned page among text pages is found", mixed.needs_ocr() is True)
check("a time budget lets a long check carry on later", mixed.needs_ocr(budget=-1) in (None, True)
      and mixed.needs_ocr() is True)

# --- find bar --------------------------------------------------------------------------------------------------
import re  # noqa: E402
import time  # noqa: E402
from kosmospdf.pageview import find_in_chars, search_pattern  # noqa: E402


ft = w.add_doc(PdfDocument(fitz.open(os.path.join(SAMPLES, "sample.pdf")), title="find.pdf"))
fb = w.findbar
settle(100)
ft.view.go_to_page(2); settle(100)
w.activateWindow(); settle(100)
QTest.keyClick(w, Qt.Key_F, Qt.ControlModifier)
pump()
check("Ctrl+F opens the find bar under the toolbar", fb.isVisible() and w.toolBarArea(fb) == Qt.TopToolBarArea
      and fb.y() > w.toolbar.y()
      and fb.edit.hasFocus())
texts = [p.get_text() for p in ft.pdoc.doc]
want = sum(len(re.findall(r"fox\s+jumps", tx)) for tx in texts)
QTest.keyClicks(fb.edit, "fox jumps")
settle()
check("typing finds every match, including ones wrapped onto the next line",
      len(ft.view.find_hits) == want and want > ft.pdoc.page_count, f"{len(ft.view.find_hits)} of {want}")
check("the first match shown is on the page in view", ft.view.find_hits[ft.view.find_index][0] == 2
      and fb.label.text() == f"{ft.view.find_index + 1} of {want}", fb.label.text())
wrapped = [h for h in ft.view.find_hits if len(h[1]) == 2]
check("a wrapped match is marked on both lines", bool(wrapped))
first = ft.view.find_index
QTest.keyClick(fb.edit, Qt.Key_Return)
check("Enter goes to the next match", ft.view.find_index == first + 1)
QTest.keyClick(fb.edit, Qt.Key_Return, Qt.ShiftModifier)
check("Shift+Enter goes back", ft.view.find_index == first)
w.actions_by_name["find_next"].trigger()
check("F3 / Ctrl+G step on as well", ft.view.find_index == first + 1)
fb.edit.setText("QUICK"); settle()
n_any = len(ft.view.find_hits)
fb.case.setChecked(True); settle()
check("Match Case leaves out other capitals", n_any > 0 and not ft.view.find_hits
      and fb.label.text() == "No matches" and fb.edit.property("notFound") is True, fb.label.text())
fb.case.setChecked(False)
fb.edit.setText("fox jump"); settle()
part = len(ft.view.find_hits)
fb.whole.setChecked(True); settle()
check("Whole Words skips parts of words", part == want and not ft.view.find_hits)
fb.whole.setChecked(False)
chars = [(fitz.Rect(i * 5, 0, i * 5 + 5, 10), c, 1) for i, c in enumerate("Plaintiff’s ﬁling")]
check("curly apostrophes and ligatures match plain typing",
      len(find_in_chars(chars, search_pattern("plaintiff's filing"))) == 1)
fb.edit.setText("lazy dog"); settle()
ft.pdoc.delete_pages([0]); settle()
check("matches are found again after pages change",
      len(ft.view.find_hits) == sum(len(re.findall(r"lazy\s+dog", tx)) for tx in texts[1:]) > 0, str(len(ft.view.find_hits)))
w.set_mode("redact"); pump()
check("find and redaction bars can both be open, one under the other",
      w.redact_bar.isVisible() and fb.isVisible() and fb.y() != w.redact_bar.y())
w.set_mode("select")
QTest.keyClick(fb.edit, Qt.Key_Escape)
check("Esc closes the bar and clears the marks", fb.isHidden() and not ft.view.find_hits)
w.actions_by_name["find"].trigger(); settle()
check("reopening brings the last search back", fb.isVisible() and fb.edit.text() == "lazy dog" and ft.view.find_hits)
fbtn = w.toolbar.widgetForAction(w.actions_by_name["find_bar"])
ocr_at = w.toolbar.actions().index(w.actions_by_name["ocr"])
check("Find button sits just after OCR, away from the zoom buttons, pressed while the bar is open",
      w.toolbar.actions()[ocr_at + 1] is w.actions_by_name["find_bar"] and fbtn.isChecked())
QTest.mouseClick(fbtn, Qt.LeftButton); pump()
check("clicking it again closes the bar", fb.isHidden() and not fbtn.isChecked() and not ft.view.find_hits)
QTest.mouseClick(fbtn, Qt.LeftButton); pump()
check("and once more opens it", fb.isVisible() and fbtn.isChecked())
check("the find field has a clear button", fb.edit.isClearButtonEnabled())
fb.edit.clear(); pump()
check("clearing the field removes the marks at once", not ft.view.find_hits and fb.label.text() == "")
fb.close_bar()
ft.pdoc.modified = False
w.close_tab(ft)
pump()

# --- the page panel folds away ------------------------------------------------------------------------------------
w.tabs.setCurrentWidget(t); pump()
pbtn = w.toolbar.widgetForAction(w.actions_by_name["thumbs"])
check("page panel button comes first on the toolbar after the menu button, pressed while the panel shows",
      w.toolbar.actions()[1] is w.actions_by_name["thumbs"] and pbtn.isChecked() and t.thumbs.isVisible())
total = sum(t.splitter.sizes())
t.splitter.setSizes([240, total - 240]); t.splitter.splitterMoved.emit(240, 1); pump()
QTest.mouseClick(pbtn, Qt.LeftButton); pump()
check("clicking it hides the panel in every tab", not pbtn.isChecked()
      and not any(tab.thumbs.isVisible() for tab in w.doc_tabs()))
QTest.mouseClick(pbtn, Qt.LeftButton); pump()
check("clicking again brings it back at the same width", t.thumbs.isVisible() and abs(t.splitter.sizes()[0] - 240) <= 2,
      str(t.splitter.sizes()))
t.splitter.setSizes([0, total]); t.splitter.splitterMoved.emit(0, 1); pump()
check("dragging the edge all the way left folds the panel away", not pbtn.isChecked() and not t.thumbs.isVisible())
w.actions_by_name["thumbs"].trigger(); pump()
check("F4 opens it again at its last width", t.thumbs.isVisible() and abs(t.splitter.sizes()[0] - 240) <= 2
      and not t.splitter.isCollapsible(1), str(t.splitter.sizes()))
def thumb_row(width):
    """The panel's width, and the left and right edges of the first row of thumbnails in it."""
    total = sum(t.splitter.sizes())
    t.splitter.setSizes([width, total - width]); pump(); pump()
    th = t.thumbs
    y0 = th.visualItemRect(th.item(0)).y()
    row = [th.visualItemRect(th.item(k)) for k in range(th.count()) if th.visualItemRect(th.item(k)).y() == y0]
    to_panel = lambda x: th.viewport().mapTo(th, QPoint(x, 0)).x()  # noqa: E731
    sb = th.verticalScrollBar().width() if th.verticalScrollBar().isVisible() else 0
    return th.width() - sb, to_panel(row[0].left()), to_panel(row[-1].right()), len(row)


pw, a, b, cols = thumb_row(250)
check("thumbnails sit in the middle of a one-column panel", cols == 1 and abs(a - (pw - b)) <= 3, f"{a}..{b} of {pw}")
pw, a, b, cols = thumb_row(420)
check("a wider panel's columns sit in the middle too", cols == 2 and abs(a - (pw - b)) <= 3, f"{a}..{b} of {pw}, {cols}")
thumb_row(240)
check("the panel's state and width are remembered", dialogs.settings().value("view/thumbs", type=bool) is True
      and dialogs.settings().value("view/thumbs_width", type=int) == 240)

# --- Bates numbering several files ---------------------------------------------------------------------------------
src_a, src_b = os.path.join(work, "sample.pdf"), os.path.join(work, "second.pdf")
pages_a, pages_b = fitz.open(src_a).page_count, fitz.open(src_b).page_count
original_a = open(src_a, "rb").read()
bf = dialogs.BatesFilesDialog(w)
bf.fields.prefix.setText("KOS"); bf.fields.suffix.setText(""); bf.fields.start.setValue(1); bf.fields.digits.setValue(6)
bf.list.add([src_a, src_b])
rows = lambda: [bf.list.list.item(k).text() for k in range(bf.list.list.count())]  # noqa: E731
check("each file shows the Bates range it will get",
      f"KOS000001 – KOS{pages_a:06d}" in rows()[0] and f"KOS{pages_a + 1:06d} – KOS{pages_a + pages_b:06d}" in rows()[1],
      str(rows()))
bf.list.list.item(1).setSelected(True); bf.list._move(-1)
check("moving a file up renumbers both", rows()[0].startswith("second.pdf") and f"KOS000001 – KOS{pages_b:06d}" in rows()[0]
      and f"KOS{pages_b + 1:06d} – KOS{pages_a + pages_b:06d}" in rows()[1], str(rows()))
check("the copies go to a Bates Numbered folder beside the first file by default",
      bf.folder.text() == os.path.join(work, "Bates Numbered"))
bf.naming.setCurrentIndex(bf.naming.findData("keep")); bf.folder.setText(work)
check("it won't save over an original", "original" in (bf.problem() or ""))
bf.naming.setCurrentIndex(bf.naming.findData("both")); bf.folder.setText(os.path.join(work, "Bates Numbered"))
check("the naming example shows the first file's new name", bf.example.text() == "e.g. KOS000001 - second.pdf"
      and bf.problem() is None, bf.example.text())
done, nxt = dialogs.number_files(bf.list.files(), bf.folder.text(), "both", 1, bf.fields)
check("numbered copies are named by their first Bates number, then their name",
      [os.path.basename(d) for d, _, _ in done] == ["KOS000001 - second.pdf", f"KOS{pages_b + 1:06d} - sample.pdf"]
      and nxt == pages_a + pages_b + 1, str(done))
copy_a = fitz.open(done[1][0])
check("the numbering carries on from one file to the next",
      f"KOS{pages_b + 1:06d}" in copy_a[0].get_text() and f"KOS{pages_a + pages_b:06d}" in copy_a[pages_a - 1].get_text())
copy_a.close()
check("the original files are unchanged", open(src_a, "rb").read() == original_a)
check("an image counts as one page, an unreadable file as none",
      dialogs.page_count(os.path.join(work, "scan.png")) == 1 and dialogs.page_count(os.path.join(work, "nope.pdf")) is None)
from PySide6.QtWidgets import QPushButton  # noqa: E402
check("the file list looks like a text box, with no Remove button",
      bf.list.list.property("field") is True
      and "Remove" not in [b.text() for b in bf.list.findChildren(QPushButton)])
bf.list.list.clearSelection(); bf.list.list.item(0).setSelected(True)
QTest.keyClick(bf.list.list, Qt.Key_Delete); pump()
check("Delete takes the selected file out, and the rest renumber",
      bf.list.files() == [src_a] and "KOS000001 – " in rows()[0], str(rows()))
bf.deleteLater()
# The whole command, as from the menu: its dialog filled in, and the closing message dismissed.
real_exec, real_box_exec = dialogs.BatesFilesDialog.exec, QMessageBox.exec


def fill_in(dlg):
    dlg.list.add([src_b, src_a])
    dlg.fields.prefix.setText("E2E"); dlg.fields.start.setValue(100)
    dlg.naming.setCurrentIndex(dlg.naming.findData("number"))
    dlg.folder.setText(os.path.join(work, "numbered"))
    return True


dialogs.BatesFilesDialog.exec = fill_in
QMessageBox.exec = lambda self: 0
try:
    w.bates_files()
finally:
    dialogs.BatesFilesDialog.exec, QMessageBox.exec = real_exec, real_box_exec
check("Bates Number Files numbers the files into copies named by Bates number, and remembers where it got to",
      sorted(os.listdir(os.path.join(work, "numbered"))) == ["E2E000100.pdf", f"E2E{100 + pages_b:06d}.pdf"]
      and int(dialogs.settings().value("bates/next")) == 100 + pages_a + pages_b,
      str(os.listdir(os.path.join(work, "numbered"))))

# --- dialogs use Lucide icons -----------------------------------------------------------------------------------
from PySide6.QtWidgets import QStyle  # noqa: E402
from kosmospdf.theme import LucideStyle  # noqa: E402
lstyle = LucideStyle(app.style().name())
discard = lstyle.standardIcon(QStyle.SP_DialogDiscardButton)
question = lstyle.standardIcon(QStyle.SP_MessageBoxQuestion)
from PySide6.QtWidgets import QDoubleSpinBox  # noqa: E402
spin = QDoubleSpinBox()
lstyle.polish(spin)
check("spin boxes keep their text off the left edge, like the other fields",
      spin.lineEdit().textMargins().left() == theme.SPIN_TEXT_MARGIN > 0)
check("dialog buttons and message boxes get Lucide icons, drawn once",
      not discard.isNull() and discard.cacheKey() == lstyle.standardIcon(QStyle.SP_DialogDiscardButton).cacheKey()
      and QSize(24, 24) in question.availableSizes()
      and lstyle.pixelMetric(QStyle.PM_MessageBoxIconSize) == 24, str(question.availableSizes()))

# --- exhibit labels ---------------------------------------------------------------------------------------------
from kosmospdf import labels  # noqa: E402
check("Label sits on the toolbar beside the typewriter, in the Tools menu, and L is its key",
      w.actions_by_name["mode_label"] in on_toolbar | {b.defaultAction() for b in w.toolbar.findChildren(QToolButton)}
      and w.actions_by_name["mode_label"].shortcut().toString() == "L"
      and w.actions_by_name["mode_label"] in w.menu_actions("Tools"))
check("designations follow on: 3 -> 4, A -> B, Z -> AA, 12-A -> 12-B",
      [labels.next_designation(x) for x in ("3", "A", "Z", "12-A", "09")] == ["4", "B", "AA", "12-B", "10"])
w.tabs.setCurrentWidget(t); pump()
v = t.view
v.go_to_page(0); pump()
params = dict(labels.DEFAULTS, caption="Plaintiff's Exhibit", designation="7", color=labels.COLORS["Blue"])
w.start_labelling(params)
check("the label tool is a mode of its own, with the settings handed to the view", w.mode == "label" and v.mode == "label"
      and v.label_params == params)
pr = v.page_rects[0]
spot = pr.topLeft() + QPoint(200, 150)
mouse(v.canvas, "move", spot, Qt.NoButton); pump()
gw, gh = 1.25 * 72 * v.zoom, 0.75 * 72 * v.zoom
check("a ghost label follows the mouse, centred on it, at the label's size for this zoom",
      v._ghost is not None and v._ghost[0] == 0 and abs(v._ghost[1].center().x() - spot.x()) < 1.5
      and abs(v._ghost[1].center().y() - spot.y()) < 1.5 and abs(v._ghost[1].width() - gw) < 1.5
      and abs(v._ghost[1].height() - gh) < 1.5, str(v._ghost))
corner = pr.topLeft() + QPoint(5, 5)
mouse(v.canvas, "move", corner, Qt.NoButton); pump()
check("the ghost stays on the page near an edge", v._ghost[1].left() >= pr.left() - 0.5 and v._ghost[1].top() >= pr.top() - 0.5)
depth = len(t.pdoc._undo)
mouse(v.canvas, "press", spot); mouse(v.canvas, "release", spot); pump()
p0 = t.pdoc.doc[0]
stamps = [a for a in p0.annots() if labels.is_label(a)]
lr = fitz.Rect(stamps[0].rect) if stamps else None
check("a click places the label there, as a stamp annotation 1.25 by 0.75 inch (the default)", len(stamps) == 1
      and abs(lr.width - 90) < 0.5 and abs(lr.height - 54) < 0.5
      and abs(v.to_canvas(0, lr).center().x() - spot.x()) < 1.5 and abs(v.to_canvas(0, lr).center().y() - spot.y()) < 1.5, str(lr))
check("placing it is one undo step and switches back to Select with the label selected",
      len(t.pdoc._undo) == depth + 1 and w.mode == "select" and v.sel_annot == (0, stamps[0].xref) and v.label_params is None)
check("it carries its settings, for editing later", labels.label_params(t.pdoc.doc, stamps[0].xref) == params)
check("the next label is numbered 8, with the same caption and colour",
      labels.remembered(dialogs.settings())["designation"] == "8"
      and labels.remembered(dialogs.settings())["caption"] == "Plaintiff's Exhibit"
      and labels.remembered(dialogs.settings())["color"] == labels.COLORS["Blue"])
pm = v.render(0).toImage()
c = v.to_canvas(0, lr)
dpr = pm.devicePixelRatio()
inside = pm.pixelColor(round((c.left() + 0.08 * c.width() - pr.left()) * dpr), round((c.top() + 0.6 * c.height() - pr.top()) * dpr))
want = QColor(labels.COLORS["Blue"])
check("it renders in its colour", all(abs(a - b) < 8 for a, b in zip(inside.getRgb()[:3], want.getRgb()[:3])), inside.name())
ap_xref = int(t.pdoc.doc.xref_get_key(stamps[0].xref, "AP/N")[1].split()[0])
check("its appearance is Kosmos PDF's own vector drawing", b"HeBo" in t.pdoc.doc.xref_stream(ap_xref)
      and b"Plaintiff's Exhibit" in t.pdoc.doc.xref_stream(ap_xref))
# drag it
cc = c.center().toPoint()
mouse(v.canvas, "press", cc); mouse(v.canvas, "move", cc + QPoint(40, 25)); mouse(v.canvas, "release", cc + QPoint(40, 25)); pump()
p0 = t.pdoc.doc[0]
moved_rect = fitz.Rect([a for a in p0.annots() if labels.is_label(a)][0].rect)   # copied: the page won't outlive the undo below
check("dragging moves the label, keeping its drawing", abs(moved_rect.x0 - lr.x0 - 40 / v.zoom) < 1.5
      and abs(moved_rect.y0 - lr.y0 - 25 / v.zoom) < 1.5 and b"HeBo" in t.pdoc.doc.xref_stream(ap_xref)
      and moved_rect.width == lr.width, f"{lr} -> {moved_rect}")
far = v.to_canvas(0, moved_rect).center().toPoint()
mouse(v.canvas, "press", far); mouse(v.canvas, "move", far + QPoint(2000, 2000)); mouse(v.canvas, "release", far + QPoint(2000, 2000)); pump()
p0 = t.pdoc.doc[0]
edge = [a for a in p0.annots() if labels.is_label(a)][0].rect
check("a label can't be dragged off the page", abs(edge.x1 - p0.rect.width) < 0.5 and abs(edge.y1 - p0.rect.height) < 0.5, str(edge))
t.pdoc.undo(); pump()
# hover button: Edit label… / Delete label
p0 = t.pdoc.doc[0]
box = v.to_canvas(0, [a for a in p0.annots() if labels.is_label(a)][0].rect)
mouse(v.canvas, "move", box.center().toPoint(), Qt.NoButton); pump()
lb = v.label_button
check("hovering over a label in Select shows a shoulder button like a note's",
      isinstance(lb, ShoulderButton) and lb.isVisible()
      and lb.geometry().topLeft() == QPoint(round(box.right()) + 3, round(box.top()))
      and [a.text() for a in lb.menu().actions() if a.text()] == ["Edit label…", "Delete label"], str(lb and lb.geometry()))
w.set_mode("highlight"); mouse(v.canvas, "move", box.center().toPoint(), Qt.NoButton); pump()
check("but not while highlighting", not lb.isVisible())
w.set_mode("select"); mouse(v.canvas, "move", box.center().toPoint(), Qt.NoButton); pump()
# edit through the dialog
from PySide6.QtWidgets import QDialog  # noqa: E402
def fake_exec(self):
    self.designation.setText("7-A"); self.color.setCurrentIndex(self.color.findData(labels.COLORS["Red"]))
    return QDialog.Accepted
real_exec = labels.LabelDialog.exec
labels.LabelDialog.exec = fake_exec
depth = len(t.pdoc._undo)
[a for a in lb.menu().actions() if a.text() == "Edit label…"][0].trigger(); pump()
labels.LabelDialog.exec = real_exec
p0 = t.pdoc.doc[0]
edited = [a for a in p0.annots() if labels.is_label(a)][0]
ep = labels.label_params(t.pdoc.doc, edited.xref)
check("Edit label… changes the number and colour in place, as one undo step", ep["designation"] == "7-A"
      and ep["color"] == labels.COLORS["Red"] and len(t.pdoc._undo) == depth + 1
      and b"7-A" in t.pdoc.doc.xref_stream(int(t.pdoc.doc.xref_get_key(edited.xref, "AP/N")[1].split()[0]))
      and abs(edited.rect.x0 - moved_rect.x0) < 0.01 and abs(edited.rect.y0 - moved_rect.y0) < 0.01, str(ep))
mouse(v.canvas, "move", box.center().toPoint(), Qt.NoButton); pump()
click_menu_item(lb, "Delete label")
check("Delete label removes it; undo brings it back", not [a for a in t.pdoc.doc[0].annots() if labels.is_label(a)])
t.pdoc.undo(); pump()
check("undo brings it back", len([a for a in t.pdoc.doc[0].annots() if labels.is_label(a)]) == 1)
# a rotated page: the label reads upright, and rotating a page keeps it so
v.go_to_page(2); pump()
w.start_labelling(dict(params, designation="8"))
rp = v.page_rects[2].topLeft() + QPoint(300, 200)
mouse(v.canvas, "move", rp, Qt.NoButton); mouse(v.canvas, "press", rp); mouse(v.canvas, "release", rp); pump()
p2 = t.pdoc.doc[2]
rot_label = [a for a in p2.annots() if labels.is_label(a)][0]
vis = rot_label.rect * p2.rotation_matrix
mat = t.pdoc.doc.xref_get_key(int(t.pdoc.doc.xref_get_key(rot_label.xref, "AP/N")[1].split()[0]), "Matrix")[1].strip("[]")
check("on a page rotated 90, the label is 1.25 by 0.75 inch as seen and its drawing is turned to match",
      p2.rotation == 90 and abs(vis.width - 90) < 0.5 and abs(vis.height - 54) < 0.5 and mat.split() == ["0", "1", "-1", "0", "0", "0"],
      f"{vis} {mat}")
centre_before = (vis.tl + vis.br) / 2 * p2.derotation_matrix
t.pdoc.rotate([2], 90); pump()
p2 = t.pdoc.doc[2]
rot_label = [a for a in p2.annots() if labels.is_label(a)][0]
vis2 = rot_label.rect * p2.rotation_matrix
mat2 = t.pdoc.doc.xref_get_key(int(t.pdoc.doc.xref_get_key(rot_label.xref, "AP/N")[1].split()[0]), "Matrix")[1].strip("[]")
centre_after = (vis2.tl + vis2.br) / 2 * p2.derotation_matrix
check("rotating the page turns the label upright again, centred where it was",
      p2.rotation == 180 and abs(vis2.width - 90) < 0.5 and abs(vis2.height - 54) < 0.5 and mat2.split() == ["-1", "0", "0", "-1", "0", "0"]
      and abs(centre_after - centre_before) < 1, f"{vis2} {mat2} {centre_before} {centre_after}")
t.pdoc.undo(); pump()
# Esc stops placing
w.start_labelling(params)
v.canvas.setFocus(); pump()
QApplication.sendEvent(v.canvas, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)); pump()
check("Esc while placing goes back to Select without placing", w.mode == "select" and v.label_params is None
      and not w.statusBar().currentMessage().startswith("Click where"), w.statusBar().currentMessage())
# the dialog: the number chosen but not placed (7) is offered again, with a live preview
dlg = labels.LabelDialog(w, labels.remembered(dialogs.settings()))
check("the label dialog offers the number last chosen, with a live preview",
      dlg.designation.text() == "7" and dlg.preview.pixmap() is not None and not dlg.preview.pixmap().isNull()
      and dlg.params()["caption"] == "Plaintiff's Exhibit")
check("the sizes offered are Small, Standard, Wide and Large, Standard (1.25 by 0.75) being the default",
      [dlg.size.itemText(i).split()[0] for i in range(dlg.size.count())] == ["Small", "Standard", "Wide", "Large"]
      and labels.SIZES["Wide"] == (1.75, 0.75)
      and labels.DEFAULTS["width"] == 1.25 and labels.SIZES["Standard"] == (1.25, 0.75))
check("the preset captions are in title case and the colours pale, like the highlighters",
      labels.CAPTIONS[:2] == ["Exhibit", "Plaintiff Exhibit"] and labels.COLORS["Yellow"] == "#ffffa6"
      and all(QColor(c).lightness() > 190 for c in labels.COLORS.values()))
check("the rounded black border is drawn in the label", b"0 G 2.0 w" in t.pdoc.doc.xref_stream(ap_xref)
      and b" c " in t.pdoc.doc.xref_stream(ap_xref))
# presets: save, choose, remove; they live in the settings, so they carry across files
from PySide6.QtWidgets import QInputDialog  # noqa: E402
check("no presets to begin with", dlg.preset.count() == 1 and not dlg.remove_button.isEnabled())
dlg.color.setCurrentIndex(dlg.color.findData(labels.COLORS["Green"])); dlg.size.setCurrentIndex(0); dlg._update()
QInputDialog.getText = staticmethod(lambda *a, **k: ("Green Plaintiff", True))
dlg.save_button.click(); pump()
saved = labels.presets(dialogs.settings())
check("Save… keeps the caption, colour and size under a name, and the dialog shows it chosen",
      saved == [{"name": "Green Plaintiff", "caption": "Plaintiff's Exhibit", "color": labels.COLORS["Green"],
                 "width": 1.0, "height": 0.625}] and dlg.preset.currentText() == "Green Plaintiff" and dlg.remove_button.isEnabled(),
      str(saved))
dlg.caption.setCurrentText("Exhibit"); pump()
check("changing a field steps away from the preset", dlg.preset.currentIndex() == 0)
dlg.preset.setCurrentIndex(1); dlg._preset_chosen(1); pump()
check("choosing the preset fills the fields again", dlg.params()["caption"] == "Plaintiff's Exhibit"
      and dlg.params()["color"] == labels.COLORS["Green"] and dlg.params()["width"] == 1.0)
dlg2 = labels.LabelDialog(w, labels.remembered(dialogs.settings()))
check("a new dialog (as in another file) offers the saved preset", dlg2.preset.itemText(1) == "Green Plaintiff")
dlg2.deleteLater()
dlg.remove_button.click(); pump()
check("Remove takes it away", labels.presets(dialogs.settings()) == [] and dlg.preset.count() == 1)
dlg.deleteLater()
v.go_to_page(0); pump(100)
w.grab().save(os.path.join(OUT, "05-label.png"))
w.set_mode("select")

# --- Label Exhibit Files: a set of files labelled in order, and renumbered on the fly --------------------------
check("Label Exhibit Files sits in the Tools menu after Bates Number Files",
      "label_files" in w.actions_by_name and w.menu_actions("Tools").index(w.actions_by_name["label_files"])
      == w.menu_actions("Tools").index(w.actions_by_name["bates_files"]) + 1)
check("file names get the designation, replacing one they already carry, and leave dates alone",
      labels.exhibit_name("/x/Contract.pdf", "3") == "Exhibit 3 - Contract.pdf"
      and labels.exhibit_name("/x/Exhibit 7 - Contract.pdf", "3") == "Exhibit 3 - Contract.pdf"
      and labels.exhibit_name("/x/B - Memo.pdf", "A", carried="B") == "Exhibit A - Memo.pdf"
      and labels.exhibit_name("/x/2024-01-05 - Letter.pdf", "2") == "Exhibit 2 - 2024-01-05 - Letter.pdf"
      and labels.exhibit_name("/x/scan.png", "2", "keep") == "scan.pdf")
lbl_dir = os.path.join(work, "lbl")
os.makedirs(lbl_dir, exist_ok=True)
contract, letter = os.path.join(lbl_dir, "Contract.pdf"), os.path.join(lbl_dir, "Letter.pdf")
shutil.copy(os.path.join(SAMPLES, "sample.pdf"), contract); shutil.copy(os.path.join(SAMPLES, "second.pdf"), letter)
lf = labels.LabelFilesDialog(w)
lf.fields.designation.setText("1"); lf.fields.caption.setCurrentText("Plaintiff Exhibit")
lf.list.add([contract, letter]); pump()
lrows = lambda: [lf.list.list.item(k).text() for k in range(lf.list.list.count())]  # noqa: E731
check("each file shows the name it will get, and that it has no label yet",
      lrows() == ["Exhibit 1 - Contract.pdf    was Contract.pdf    (no label yet)",
                  "Exhibit 2 - Letter.pdf    was Letter.pdf    (no label yet)"], str(lrows()))
check("by default the files themselves are labelled and renamed where they are, and the example shows the first name",
      lf.in_place.isChecked() and not lf.folder.isEnabled() and lf.example.text() == "e.g. Exhibit 1 - Contract.pdf"
      and lf.targets()[0] == os.path.join(lbl_dir, "Exhibit 1 - Contract.pdf") and lf.problem() is None, lf.example.text())
lf.copies.setChecked(True); pump()
check("copies instead go to an Exhibits folder beside the first file", lf.folder.isEnabled()
      and lf.folder.text() == os.path.join(lbl_dir, "Exhibits") and lf.problem() is None, lf.folder.text())
lf.list.list.item(1).setSelected(True); lf.list._move(-1)
check("moving a file up renumbers both", lrows()[0].startswith("Exhibit 1 - Letter.pdf") and lrows()[1].startswith("Exhibit 2 - Contract.pdf"), str(lrows()))
lf.folder.setText(lbl_dir); lf.naming.setCurrentIndex(lf.naming.findData("keep"))
check("it won't save over an original", "original" in (lf.problem() or ""), str(lf.problem()))
lf.naming.setCurrentIndex(lf.naming.findData("exhibit")); lf.folder.setText(os.path.join(lbl_dir, "Exhibits"))
done = labels.label_files(lf.list.files(), lf.targets(), lf.fields.params(), "Bottom right", 18.0)
ex_letter, ex_contract = os.path.join(lbl_dir, "Exhibits", "Exhibit 1 - Letter.pdf"), os.path.join(lbl_dir, "Exhibits", "Exhibit 2 - Contract.pdf")
check("labelled copies are named Exhibit N - name, in order",
      [d for d, _, _ in done] == [ex_letter, ex_contract] and [n for _, n, _ in done] == ["1", "2"]
      and not any(had for _, _, had in done) and sorted(os.listdir(os.path.join(lbl_dir, "Exhibits"))) == ["Exhibit 1 - Letter.pdf", "Exhibit 2 - Contract.pdf"])
with fitz.open(ex_contract) as d:
    pg = d[0]
    page_w, page_h = pg.rect.width, pg.rect.height
    first_page_labels = [a for a in pg.annots() if labels.is_label(a)]
    lrect = fitz.Rect(first_page_labels[0].rect) if first_page_labels else None
    lcaption = labels.label_params(d, first_page_labels[0].xref)["caption"] if first_page_labels else None
    others = sum(1 for p_ in list(d)[1:] for a in p_.annots() if labels.is_label(a))
check("each copy gets one label, bottom right of its first page, 18pt in from the edges",
      len(first_page_labels) == 1 and others == 0 and lrect and abs(page_w - lrect.x1 - 18) < 0.5
      and abs(page_h - lrect.y1 - 18) < 0.5, str(lrect))
check("the labels carry the caption and number", labels.file_labels(ex_contract) == ["2"] and labels.file_labels(ex_letter) == ["1"]
      and lcaption == "Plaintiff Exhibit")
check("the originals are untouched", labels.file_labels(contract) == [] and os.path.exists(contract))
lf.deleteLater()
# renumber the set in place, in the other order, with another colour: names and stickers change together
lf2 = labels.LabelFilesDialog(w)
lf2.fields.designation.setText("1"); lf2.fields._set_color(labels.COLORS["Green"])
lf2.list.add([ex_contract, ex_letter]); lf2.in_place.setChecked(True); pump()
l2rows = lambda: [lf2.list.list.item(k).text() for k in range(lf2.list.list.count())]  # noqa: E731
check("already-labelled files show their new name, old name and present number",
      l2rows() == ["Exhibit 1 - Contract.pdf    was Exhibit 2 - Contract.pdf    (now labelled 2)",
                   "Exhibit 2 - Letter.pdf    was Exhibit 1 - Letter.pdf    (now labelled 1)"] and lf2.problem() is None, str(l2rows()))
check("in place, the new names stay in each file's own folder and the folder box is off",
      [os.path.dirname(t) for t in lf2.targets()] == [os.path.join(lbl_dir, "Exhibits")] * 2 and not lf2.folder.isEnabled())
done2 = labels.label_files(lf2.list.files(), lf2.targets(), lf2.fields.params(), "Top left", 18.0, in_place=True)
new_contract, new_letter = os.path.join(lbl_dir, "Exhibits", "Exhibit 1 - Contract.pdf"), os.path.join(lbl_dir, "Exhibits", "Exhibit 2 - Letter.pdf")
check("renumbering in place renames the files, with the old names gone",
      sorted(os.listdir(os.path.join(lbl_dir, "Exhibits"))) == ["Exhibit 1 - Contract.pdf", "Exhibit 2 - Letter.pdf"]
      and all(had for _, _, had in done2), str(os.listdir(os.path.join(lbl_dir, "Exhibits"))))
with fitz.open(new_contract) as d:
    pg = d[0]                                     # annotations live only as long as their page
    relabelled = [a for a in pg.annots() if labels.is_label(a)]
    rrect = fitz.Rect(relabelled[0].rect) if relabelled else None
    rparams = labels.label_params(d, relabelled[0].xref) if relabelled else {}
check("…and renumbers the sticker in each, in its old place, with the new colour, rather than adding a second",
      labels.file_labels(new_contract) == ["1"] and labels.file_labels(new_letter) == ["2"] and len(relabelled) == 1
      and rrect == lrect and rparams.get("color") == labels.COLORS["Green"], f"{rrect} {lrect} {rparams}")
lf2.deleteLater()

# --- kosmospdf label: the same labelling from the command line, with no window, for scripts and AI assistants ---
import contextlib  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
from kosmospdf import cli  # noqa: E402


def label_cli(*argv):
    """Run `kosmospdf label ...`: (exit code, the JSON it printed or None, its error text)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(list(argv))
        except SystemExit as exc:       # argparse's own exit, for a command line it can't read
            code = exc.code
    return code, (json.loads(out.getvalue()) if out.getvalue().strip() else None), err.getvalue()


_terms = dialogs.settings().value("terms/accepted")
dialogs.settings().remove("terms/accepted")
code, got, err = label_cli("options")
check("the command line does nothing until the terms are accepted in the app", code == 1 and got is None and "terms" in err, err)
dialogs.accept_terms()
labels.save_presets(dialogs.settings(), [{"name": "Blue Plaintiff", "caption": "Plaintiff Exhibit", "color": labels.COLORS["Blue"],
                                          "width": 1.75, "height": 0.75}])
code, got, err = label_cli("options")
check("label options lists the saved presets and the colours, sizes and positions on offer", code == 0
      and got["presets"] == [{"name": "Blue Plaintiff", "caption": "Plaintiff Exhibit", "color": labels.COLORS["Blue"],
                              "width": 1.75, "height": 0.75}]
      and got["colors"] == dict(labels.COLORS) and got["sizes"]["Wide"] == {"width": 1.75, "height": 0.75}
      and got["positions"] == dialogs.POSITIONS, f"{code} {err}")
cli_dir = os.path.join(work, "cli")
os.makedirs(cli_dir, exist_ok=True)
c_contract, c_letter = os.path.join(cli_dir, "Contract.pdf"), os.path.join(cli_dir, "Letter.pdf")
shutil.copy(os.path.join(SAMPLES, "sample.pdf"), c_contract); shutil.copy(os.path.join(SAMPLES, "second.pdf"), c_letter)
c_out = os.path.join(cli_dir, "Exhibits")
code, got, err = label_cli("apply", c_contract, c_letter, "--start", "3", "--preset", "blue plaintiff", "--folder", c_out, "--dry-run")
check("label apply --dry-run says what it would do and changes nothing", code == 0 and got["dry_run"] is True
      and [(f["file"], f["designation"], f["relabelled"]) for f in got["files"]]
      == [(os.path.join(c_out, "Exhibit 3 - Contract.pdf"), "3", False), (os.path.join(c_out, "Exhibit 4 - Letter.pdf"), "4", False)]
      and got["label"]["caption"] == "Plaintiff Exhibit" and got["next_designation"] == "5" and not os.path.exists(c_out), f"{code} {err}")
code, got, err = label_cli("apply", c_contract, c_letter, "--start", "3", "--preset", "blue plaintiff", "--folder", c_out,
                           "--position", "top-right")
with fitz.open(os.path.join(c_out, "Exhibit 3 - Contract.pdf")) as d:
    pg = d[0]
    c_labels = [a for a in pg.annots() if labels.is_label(a)]
    c_rect = fitz.Rect(c_labels[0].rect) if c_labels else None
    c_params = labels.label_params(d, c_labels[0].xref) if c_labels else {}
    c_page_w = pg.rect.width
check("label apply --folder writes labelled copies with the preset's label, where asked, and leaves the originals alone",
      code == 0 and sorted(os.listdir(c_out)) == ["Exhibit 3 - Contract.pdf", "Exhibit 4 - Letter.pdf"]
      and c_params == {"caption": "Plaintiff Exhibit", "designation": "3", "color": labels.COLORS["Blue"], "width": 1.75, "height": 0.75}
      and c_rect and abs(c_rect.y0 - 18) < 0.5 and abs(c_page_w - c_rect.x1 - 18) < 0.5 and abs(c_rect.width - 126) < 0.5
      and labels.file_labels(c_contract) == [] and labels.file_labels(c_letter) == [], f"{code} {err} {c_rect} {c_params}")
code, got, err = label_cli("apply", c_contract, c_letter, "--start", "3", "--folder", c_out)
check("it won't replace copies already there unless told to", code == 1 and "--overwrite" in err
      and labels.file_labels(os.path.join(c_out, "Exhibit 3 - Contract.pdf")) == ["3"], err)
code, got, err = label_cli("apply", os.path.join(c_out, "Exhibit 4 - Letter.pdf"), os.path.join(c_out, "Exhibit 3 - Contract.pdf"),
                           "--start", "A", "--caption", "Joint Exhibit", "--color", "green", "--size", "2x1", "--in-place")
with fitz.open(os.path.join(c_out, "Exhibit B - Contract.pdf")) as d:
    pg = d[0]
    c_labels2 = [a for a in pg.annots() if labels.is_label(a)]
    c_params2 = labels.label_params(d, c_labels2[0].xref) if c_labels2 else {}
check("label apply --in-place renumbers and renames a labelled set, changing each sticker rather than adding one",
      code == 0 and sorted(os.listdir(c_out)) == ["Exhibit A - Letter.pdf", "Exhibit B - Contract.pdf"]
      and [(f["designation"], f["relabelled"], f["previous_designations"]) for f in got["files"]] == [("A", True, ["4"]), ("B", True, ["3"])]
      and len(c_labels2) == 1 and c_params2 == {"caption": "Joint Exhibit", "designation": "B", "color": labels.COLORS["Green"],
                                                "width": 2.0, "height": 1.0}, f"{code} {err} {c_params2}")
code, got, err = label_cli("show", os.path.join(c_out, "Exhibit A - Letter.pdf"), c_contract)
check("label show reports the labels each file carries",
      code == 0 and [f["labels"] for f in got["files"]] == [[{"page": 1, "designation": "A", "caption": "Joint Exhibit",
                                                              "color": labels.COLORS["Green"], "width": 2.0, "height": 1.0}], []], f"{code} {err}")
_bad = [label_cli("apply", c_contract, "--start", "1", "--preset", "Nope", "--in-place"),
        label_cli("apply", c_contract, "--start", "1", "--color", "puce", "--in-place"),
        label_cli("apply", c_contract, "--start", "1", "--folder", cli_dir, "--naming", "keep"),
        label_cli("apply", c_contract, os.path.join(cli_dir, "missing.pdf"), "--start", "1", "--in-place"),
        label_cli("apply", c_contract, c_contract, "--start", "1", "--in-place")]
check("a mistake is refused with a plain message and exit code 1, and nothing is changed",
      [c for c, _, _ in _bad] == [1] * 5 and all(g is None for _, g, _ in _bad)
      and ['Saved presets: "Blue Plaintiff"' in _bad[0][2], "Yellow" in _bad[1][2], "original" in _bad[2][2],
           "No such file" in _bad[3][2], "twice" in _bad[4][2]] == [True] * 5
      and sorted(os.listdir(cli_dir)) == ["Contract.pdf", "Exhibits", "Letter.pdf"] and labels.file_labels(c_contract) == [],
      str([e for _, _, e in _bad]))
check("a command line it can't read exits with 2, and neither --in-place nor --folder is assumed",
      label_cli("apply", c_contract, "--start", "1")[0] == 2 and labels.file_labels(c_contract) == [])
labels.save_presets(dialogs.settings(), [])
if _terms is None:
    dialogs.settings().remove("terms/accepted")
else:
    dialogs.settings().setValue("terms/accepted", _terms)
# the whole command from the menu, on a file open in a tab
w.open_files([new_letter]); pump()
open_tab = next(t_ for t_ in w.doc_tabs() if t_.pdoc.path == new_letter)
real_lf_exec, real_box_exec = labels.LabelFilesDialog.exec, QMessageBox.exec


def fill_in_labels(dlg):
    dlg.list.add([new_letter, new_contract]); dlg.fields.designation.setText("A"); dlg.in_place.setChecked(True)
    return True


labels.LabelFilesDialog.exec = fill_in_labels
QMessageBox.exec = lambda self: 0
try:
    w.label_files()
finally:
    labels.LabelFilesDialog.exec, QMessageBox.exec = real_lf_exec, real_box_exec
pump()
a_letter = os.path.join(lbl_dir, "Exhibits", "Exhibit A - Letter.pdf")
check("Label Exhibit Files renumbers from the menu, reopens the file that was in a tab at its new name, and moves the next label on to C",
      sorted(os.listdir(os.path.join(lbl_dir, "Exhibits"))) == ["Exhibit A - Letter.pdf", "Exhibit B - Contract.pdf"]
      and labels.file_labels(a_letter) == ["A"] and open_tab not in w.doc_tabs()
      and any(t_.pdoc.path == a_letter for t_ in w.doc_tabs()) and labels.remembered(dialogs.settings())["designation"] == "C",
      str(os.listdir(os.path.join(lbl_dir, "Exhibits"))))
w.close_tab(next(t_ for t_ in w.doc_tabs() if t_.pdoc.path == a_letter)); pump()
w.tabs.setCurrentWidget(t); pump()

# --- printing -------------------------------------------------------------------------------------------------
from PySide6.QtPrintSupport import QPrintDialog, QPrinter  # noqa: E402
from PySide6.QtGui import QKeySequence, QPageSize  # noqa: E402
from kosmospdf.core import mark_redaction  # noqa: E402
from kosmospdf import printing  # noqa: E402
w.tabs.setCurrentWidget(t); pump()
pdf_printer = printing.printer()
pdf_printer.setOutputFormat(QPrinter.PdfFormat)
pdf_printer.setPageSize(QPageSize(QPageSize.Letter))      # the sample's own size, so points line up
printed = os.path.join(OUT, "printed.pdf")
pdf_printer.setOutputFileName(printed)
real_print_exec, real_box_exec = QPrintDialog.exec, QMessageBox.exec
QPrintDialog.exec = lambda self: QPrintDialog.Accepted
check("File has Print…, on Ctrl+P", w.actions_by_name["print"].shortcut().matches(QKeySequence("Ctrl+P"))
      and any(a.text() == "&Print…" for a in w.menu_actions("File")))
t.thumbs.clearSelection()
from PySide6.QtWidgets import QPushButton, QWidget  # noqa: E402
seen = {}


def look_then_cancel(self):
    if sys.platform == "win32":
        return QPrintDialog.Rejected    # the system's own dialog there, which the app leaves as it is
    self.show(); pump()
    buttons = {b.text().replace("&", ""): b for b in self.findChildren(QPushButton) if b.isVisible()}
    seen["options shown"] = self.findChild(QWidget, "QPrintSettingsOutput").isVisible()
    seen["buttons"] = sorted(buttons)
    seen["cancel left of print"] = (buttons["Cancel"].mapTo(self, QPoint(0, 0)).x()
                                    < buttons["Print"].mapTo(self, QPoint(0, 0)).x())
    buttons["Cancel"].click()
    return self.result()


QPrintDialog.exec = look_then_cancel
if os.path.exists(printed):
    os.remove(printed)
w.actions_by_name["print"].trigger(); pump()
if sys.platform != "win32":
    check("the print dialog shows its options from the start, with no Options button",
          seen.get("options shown") and seen.get("buttons") == ["Cancel", "Print", "Properties"], str(seen))
    check("Cancel sits at the left, away from Print", seen.get("cancel left of print"), str(seen))
check("and Cancel still cancels: nothing is printed", not os.path.exists(printed))
QPrintDialog.exec = lambda self: QPrintDialog.Accepted
w.actions_by_name["print"].trigger(); pump()
out = fitz.open(printed)
check("Print sends every page, one printed page each", out.page_count == t.pdoc.page_count, str(out.page_count))
out.close()
pdf_printer.setPrintRange(QPrinter.PageRange); pdf_printer.setFromTo(2, 3)
check("a page range prints just those pages", printing.chosen_pages(pdf_printer, t.pdoc.page_count, 0, []) == [1, 2])
pdf_printer.setPrintRange(QPrinter.AllPages)
t.thumbs.select_pages([0, 2]); pump()
w.actions_by_name["print"].trigger(); pump()
out = fitz.open(printed)
check("pages selected in the page panel are offered, and printed, as the selection", out.page_count == 2,
      str(out.page_count))
out.close()
t.thumbs.clearSelection()
# With a redaction mark: the question first; Print Redacted prints with the content gone, the document unchanged.
t.pdoc.checkpoint()
secret = t.pdoc.doc[0].search_for("Confidential")[0]
mark_redaction(t.pdoc.doc[0], secret)
t.pdoc.edited([0])
asked = []


def answer_redacted(self):
    asked.append(self.text())
    for b in self.buttons():
        if b.text() == "Print Redacted":
            b.click()
    return 0


QMessageBox.exec = answer_redacted
w.actions_by_name["print"].trigger(); pump()
out = fitz.open(printed)
out_img = out[0].get_pixmap(dpi=72)
check("with redaction marks, Print asks first", asked and "marked for redaction" in asked[0], str(asked))
# The page is shrunk to fit inside the printer's margins, and centred: where the marked word lands on paper.
area = pdf_printer.pageRect(QPrinter.Point)
pw, ph = t.pdoc.doc[0].rect.width, t.pdoc.doc[0].rect.height
s = min(area.width() / pw, area.height() / ph)
cx = round(area.x() + (area.width() - pw * s) / 2 + s * (secret.x0 + secret.x1) / 2)
cy = round(area.y() + (area.height() - ph * s) / 2 + s * (secret.y0 + secret.y1) / 2)
check("Print Redacted blacks out the marked content on paper",
      sum(out_img.pixel(cx, cy)) < 60, str(out_img.pixel(cx, cy)))
check("and leaves the document itself as it was", t.pdoc.redaction_count() == 1 and "Confidential" in t.pdoc.doc[0].get_text())
out.close()
t.pdoc.undo(); pump()
QPrintDialog.exec, QMessageBox.exec = real_print_exec, real_box_exec

# --- page number field ----------------------------------------------------------------------------------------
w.tabs.setCurrentWidget(t); pump()
w.page_box.setText("4")
w.page_box.returnPressed.emit()
pump()
check("typing a page number jumps there", t.view.current_page == 3)

# --- preferences: the zoom a file opens at ------------------------------------------------------------------------
def new_tab_zoom():
    tab = w.add_doc(PdfDocument(fitz.open(os.path.join(SAMPLES, "sample.pdf")), title="zoom.pdf")); pump()
    got = (tab.view.fit, round(tab.view.zoom * 100), w.zoom_box.currentText())
    w.close_tab(tab); pump()
    return got


_empty = window.MainWindow(); _empty.show(); pump()
check("Preferences is at the foot of the menu, and can be used with no file open",
      w.actions_by_name["preferences"] in w.menu_contents()[2] and _empty.actions_by_name["preferences"].isEnabled()
      and not _empty.actions_by_name["save"].isEnabled())
_empty.close(); pump()
check("a file opens at Fit width until a zoom is chosen", new_tab_zoom()[0] == "width", str(new_tab_zoom()))
prefs = dialogs.PreferencesDialog(w)
check("the dialog shows the current choice", prefs.zoom.currentText() == "Fit width", prefs.zoom.currentText())
prefs.zoom.setEditText("nonsense")
check("something that is no zoom can't be accepted", not prefs.buttons.button(prefs.buttons.StandardButton.Ok).isEnabled())
prefs.zoom.setEditText("125"); prefs.accept()
others = [(t_.view.fit, t_.view.zoom) for t_ in w.doc_tabs()]
check("a percentage is remembered, and new files open at it", dialogs.settings().value("view/default_zoom") == "125%"
      and new_tab_zoom() == (None, 125, "125%"), f"{dialogs.settings().value('view/default_zoom')} {new_tab_zoom()}")
check("files already open keep their zoom", others == [(t_.view.fit, t_.view.zoom) for t_ in w.doc_tabs()])
prefs = dialogs.PreferencesDialog(w)
prefs.zoom.setCurrentIndex(prefs.zoom.findText("Fit page")); prefs.accept()
check("Fit page likewise", new_tab_zoom()[::2] == ("page", "Fit page"), str(new_tab_zoom()))
dialogs.settings().setValue("view/default_zoom", "garbled")
check("an unreadable setting falls back to Fit width", new_tab_zoom()[0] == "width")
dialogs.settings().remove("view/default_zoom")

# the tool a file opens with, and the typewriter size and highlight colour as last used
prefs = dialogs.PreferencesDialog(w)
check("the tool a file opens with is Move unless chosen", prefs.tool.currentData() == "hand")
prefs.tool.setCurrentIndex(prefs.tool.findData("select")); prefs.accept()
w.set_mode("highlight")
_tool_path = os.path.join(OUT, "tool.pdf"); shutil.copy(os.path.join(SAMPLES, "sample.pdf"), _tool_path)
w.open_files([_tool_path]); settle(100)
check("with Select chosen, an opened file puts the window on Select", w.mode == "select" and w.tab.view.mode == "select")
w.close_tab(w.tab); pump()
w.set_hl_color(None); w.set_hl_color(HIGHLIGHT_COLORS["Green"]); w.font_size.setValue(14); pump()
_w2 = window.MainWindow(); _w2.show(); pump()
check("a new window starts on the chosen tool, with the typewriter size and highlight colour last used",
      _w2.mode == "select" and _w2.actions_by_name["mode_select"].isChecked() and _w2.font_size.value() == 14
      and _w2.hl_color == HIGHLIGHT_COLORS["Green"], f"{_w2.mode} {_w2.font_size.value()} {_w2.hl_color}")
w.set_hl_color(None)
_w3 = window.MainWindow()
check("the eraser is not carried over: the colour before it is", _w3.hl_color == HIGHLIGHT_COLORS["Green"])
_w2.close(); _w3.close(); pump()
for _k in ("tools/open_with", "tools/typewriter_size", "tools/highlight"):
    dialogs.settings().remove(_k)
w.set_hl_color(HIGHLIGHT_COLORS["Yellow"]); w.font_size.setValue(12); w.set_mode("select")
for _k in ("tools/typewriter_size", "tools/highlight"):     # again: putting the window back saved them
    dialogs.settings().remove(_k)

# --- a window opens as the last one was left: its size, and maximized or not ---------------------------------------
for _k in ("window/size", "window/maximized"):       # as on a first run: windows closed earlier in this run left theirs
    dialogs.settings().remove(_k)
_w2 = window.MainWindow()
_first = _w2.size()
_w2.show(); _w2.resize(1000, 700); pump(); _w2.close(); pump()
_w3 = window.MainWindow(); _w3.show(); pump()
check("a window opens at the size the last one was closed at", (_first.width(), _first.height()) == (1200, 860)
      and (_w3.width(), _w3.height()) == (1000, 700) and not _w3.isMaximized(), f"{_first} {_w3.size()}")
_w3.showMaximized(); pump(); _w3.close(); pump()
_w4 = window.MainWindow()
_state = bool(_w4.windowState() & Qt.WindowMaximized)
_w4.show(); pump()
check("closed maximized, the next opens maximized, and remembers the size to go back to",
      _state and _w4.isMaximized() and dialogs.settings().value("window/size") == QSize(1000, 700),
      f"{_state} {_w4.isMaximized()} {dialogs.settings().value('window/size')}")
_t4 = _w4.add_doc(PdfDocument(fitz.open(os.path.join(SAMPLES, "sample.pdf")), title="a.pdf"))
_t5 = _w4.add_doc(PdfDocument(fitz.open(os.path.join(SAMPLES, "sample.pdf")), title="b.pdf")); pump()
_n = len(window.WINDOWS)
_w4.move_tab_to_new_window(_t5); pump()
_w5 = window.WINDOWS[-1]
check("a tab pulled out of a maximized window gets an ordinary window", len(window.WINDOWS) == _n + 1
      and not _w5.isMaximized() and _w5.width() == 1000)
for _x in (_w5, _w4):
    for _tab in _x.doc_tabs():
        _tab.pdoc.modified = False
    _x.close(); pump()
for _k in ("window/size", "window/maximized"):
    dialogs.settings().remove(_k)

# --- Presentation View: the document alone, for a shared screen -----------------------------------------------------------
w.tabs.setCurrentWidget(t); w.set_thumbs(True); w.findbar.open_bar(); pump()
_view = w.menu_actions("View")
_cb = w.clean_pinned
_narrow = w.size()
w.resize(700, _narrow.height()); pump()
_stays = (_cb.isVisible() and w.menu_button.isVisible() and bool(w.toolbar.hidden_actions())
          and all(w.toolbar.widgetForAction(x).geometry().right() < _cb.geometry().left()
                  for x in w.toolbar.actions() if x.isVisible() and x not in w.toolbar.hidden_actions()))
w.resize(_narrow); pump()
check("Presentation View has a button at the right end of the toolbar, and a narrow window keeps it and the menu button",
      _stays and _cb.defaultAction() is w.actions_by_name["clean"] and not _cb.icon().isNull() and not _cb.isChecked()
      and _cb.geometry().right() > w.toolbar.width() - 12 and _cb.geometry().left() > w.toolbar.width() - 60,
      f"{_stays} {_cb.geometry()} {w.menu_button.geometry()}")
_cb.click(); pump()
_on = not w.toolbar.isVisible() and w.clean_view
w.clean_button.click(); pump()
check("the button turns Presentation View on, and the one on the tab bar turns it off again", _on and w.toolbar.isVisible()
      and not w.clean_view)
w.findbar.open_bar(); pump()
check("Presentation View is in the View menu, and the way back is not shown until it is on",
      w.actions_by_name["clean"] in _view and not w.clean_right.isVisible())
w.activateWindow(); settle(100)
QTest.keyClick(w, Qt.Key_F8); pump()
check("F8 hides the toolbar, find bar, page panel and status bar, and leaves the tabs and the page",
      not w.toolbar.isVisible() and not w.findbar.isVisible() and not w.statusBar().isVisible()
      and not t.thumbs.isVisible() and w.tabs.tabBar().isVisible() and t.view.isVisible()
      and w.actions_by_name["clean"].isChecked())
check("a button at the right end of the tabs is the way back: the toolbar's Presentation View button over again, pressed",
      w.clean_right.isVisible()
      and w.clean_button.mapTo(w, QPoint(0, 0)).x() > w.width() - 80 and w.clean_button.isChecked()
      and w.clean_button.icon().pixmap(18).toImage() == w.actions_by_name["clean"].icon().pixmap(18).toImage()
      and w.actions_by_name["clean"].icon().pixmap(18).toImage() != w.actions_by_name["thumbs"].icon().pixmap(18).toImage(),
      str(w.clean_button.geometry()))
_lb = {b.defaultAction(): b for b in w.clean_left.findChildren(QToolButton)}
_pb, _ob = _lb[w.actions_by_name["thumbs"]], _lb[w.actions_by_name["open"]]
check("at the left end of the tabs are the page panel's button and Open, with its list of recent files",
      w.clean_left.isVisible() and _pb.isVisible() and _ob.isVisible() and _pb.x() < _ob.x()
      and w.clean_left.mapTo(w, QPoint(0, 0)).x() < 10 and w.tabs.tabBar().mapTo(w, QPoint(0, 0)).x() >= w.clean_left.width()
      and _ob.menu() is w.open_recent_menu and not _pb.icon().isNull() and not _pb.isChecked())
_cm = w.clean_menu_button
check("the menu button is there too, at the far left as on the toolbar",
      _cm.isVisible() and not _cm.icon().isNull() and _cm.mapTo(w, QPoint(0, 0)).x() < 12 and _cm.x() < _pb.x())
w.actions_by_name["menu"].trigger(); settle(200)
check("and F10 opens the same menu under it", w.menu_panel.isVisible() and _cm.isChecked() and not w.menu_button.isChecked()
      and w.menu_panel.y() >= _cm.mapTo(w, QPoint(0, 0)).y() + _cm.height() and w.menu_panel.x() < 20, str(w.menu_panel.geometry()))
QTest.keyClick(w.menu_panel.search, Qt.Key_Escape); settle(100)
check("(and Escape closes it)", not w.menu_panel.isVisible() and not _cm.isChecked())
_bar = w.tabs.tabBar()
_mid = lambda x: x.mapTo(w, QPoint(0, 0)).y() + x.height() / 2     # noqa: E731
check("they stand in the middle of the tab bar's height, not against its bottom edge",
      all(abs(_mid(b) - _mid(_bar)) <= 0.5 for b in (w.clean_button, _cm, _pb, _ob)),
      f"{[_mid(b) for b in (w.clean_button, _cm, _pb, _ob)]} bar {_mid(_bar)}")
check("the tab bar's buttons are smaller than the toolbar's, with room above and below",
      w.clean_button.height() < w.menu_button.height() and w.clean_button.height() <= w.tabs.tabBar().height() - 6
      and _pb.height() == w.clean_button.height(), f"{w.clean_button.height()} in {w.tabs.tabBar().height()}")
w.grab().save(os.path.join(OUT, "06-clean-view.png"))
_pb.click(); pump()
_shown = t.thumbs.isVisible() and _pb.isChecked()
_pr = t.view.page_rects[t.view.current_page]
check("with the panel opened beside a page at a set zoom, the page is centred in the room left, with no sideways scroll bar",
      t.view.fit is None and t.view.horizontalScrollBar().maximum() == 0
      and abs(_pr.left() + _pr.width() / 2 - t.view.viewport().width() / 2) <= 1, f"{_pr} {t.view.viewport().width()}")
w.grab().save(os.path.join(OUT, "06b-clean-view-panel.png"))
QTest.keyClick(w, Qt.Key_F4); pump()
check("the panel's button (or F4) shows and hides the panel there, for the moment only: the setting is left alone",
      _shown and not t.thumbs.isVisible() and dialogs.settings().value("view/thumbs", type=bool) is True)
_pb.click(); pump()                # left showing: leaving Presentation View goes by how it was before, all the same
QTest.keyClick(w, Qt.Key_F, Qt.ControlModifier); pump()
_found = w.findbar.isVisible()
w.findbar.close_bar()
w.tabs.setCurrentIndex(1); pump()
check("shortcuts still work (Ctrl+F opens the find bar), and other tabs follow the panel's button too",
      _found and w.tab.thumbs.isVisible())
w.tabs.setCurrentWidget(t); pump()
w.clean_button.click(); pump()
check("the button brings everything back, the page panel as it was set",
      w.toolbar.isVisible() and w.statusBar().isVisible() and t.thumbs.isVisible() and not w.clean_right.isVisible()
      and not w.clean_left.isVisible() and w.tabs.tabBar().mapTo(w, QPoint(0, 0)).x() < 10
      and not w.actions_by_name["clean"].isChecked() and dialogs.settings().value("view/thumbs", type=bool) is True)
_w2 = window.MainWindow(); _w2.show(); pump()
_t2 = _w2.add_doc(PdfDocument(fitz.open(os.path.join(SAMPLES, "sample.pdf")), title="clean.pdf")); pump()
_w2.actions_by_name["clean"].trigger(); pump()
_was_clean = not _w2.toolbar.isVisible() and w.toolbar.isVisible()
_t2.pdoc.modified = False
_w2.close_tab(_t2)            # (a second window then closes itself: look before it does)
check("it is one window's view, and closing the last tab ends it, so the toolbar is never lost",
      _was_clean and not _w2.toolbar.isHidden() and not _w2.clean_view and not _w2.actions_by_name["clean"].isChecked())
pump()

# --- Ctrl- and Shift-click in the page panel ----------------------------------------------------------------------
def panel_click(row, mod=Qt.NoModifier):
    th = t.thumbs
    QTest.mouseClick(th.viewport(), Qt.LeftButton, mod, th.visualItemRect(th.item(row)).center()); pump()
    return th.selected_pages()


w.tabs.setCurrentWidget(t); t.thumbs.setFocus(); pump()
panel_click(0)
_at = t.view.current_page
_picked = [panel_click(2, Qt.ControlModifier), panel_click(4, Qt.ControlModifier)]
check("Ctrl-click adds pages that are apart to the selection, and the page in view stays put",
      _picked == [[0, 2], [0, 2, 4]] and t.view.current_page == _at, f"{_picked} {t.view.current_page}")
check("Ctrl-click on a selected page takes it out again", panel_click(2, Qt.ControlModifier) == [0, 4])
check("a plain click goes back to one page, and goes to it", panel_click(1) == [1] and t.view.current_page == 1)
check("Shift-click selects the run, and Ctrl-click adds to that",
      panel_click(3, Qt.ShiftModifier) == [1, 2, 3] and panel_click(5, Qt.ControlModifier) == [1, 2, 3, 5])
panel_click(0)

# the toolbar manager: what is on the toolbar, and in what order
def toolbar_now(win):
    """What shows on the toolbar, in order: action names, "|" for a divider, "?" for a widget."""
    names = {a_: n for n, a_ in win.actions_by_name.items()}
    return [("|" if x.isSeparator() else names.get(x, "?")) for x in win.toolbar.actions()
            if x.isVisible() and x is not win._toolbar_widgets["menu"]]      # (the menu button, always first)


def prefs_do(steps, ok=True):
    """Open Preferences from the menu, as the user does, do these steps in it, and press OK or Cancel."""
    def run(self):
        steps(self)
        pump()
        self.accept() if ok else self.reject()
        return int(ok)
    _exec = dialogs.PreferencesDialog.exec
    dialogs.PreferencesDialog.exec = run
    try:
        w.actions_by_name["preferences"].trigger(); pump()
    finally:
        dialogs.PreferencesDialog.exec = _exec


def pick(lst, key):
    lst.setCurrentRow(lst.keys().index(key)); pump()


def roomy():
    """Make the window wide enough for the whole toolbar, whatever the system's fonts make
    that: a widget the toolbar has no room for is hidden, which is not what is being checked."""
    w.resize(max(w.width(), w.toolbar.sizeHint().width() + 60), w.height()); pump()


_size_before = w.size()
roomy()
_tb_before = toolbar_now(w)
_usual = ["thumbs", "|", "open", "save", "print", "ocr", "find_bar", "|", "undo", "redo", "|", "?", "?", "zoom_out", "?",
          "zoom_in", "|", "rotate_left", "rotate_right", "|", "mode_hand", "mode_select", "?", "mode_typewriter", "?",
          "mode_label"]
check("the toolbar starts with the usual buttons, and Presentation View at the right end beside the menu button",
      w.clean_pinned.isVisible() and dialogs.TOOLBAR_DEFAULT[-1] == "clean" and _tb_before == _usual and w.page_box.isVisible() and w.zoom_box.isVisible()
      and w.color_button.isVisible() and w.font_size.isVisible(), str(_tb_before))
check("every item has its buttons, and the lists know every item",
      set(dialogs.TOOLBAR_ITEMS) == set(window.TOOLBAR_MEMBERS) == set(dialogs.TOOLBAR_ALL) - {"|"}
      and set(dialogs.TOOLBAR_EXTRAS) < set(dialogs.TOOLBAR_ITEMS))
prefs = dialogs.PreferencesDialog(w, w.toolbar_icons())
check("Preferences shows the toolbar in one list, in order with its dividers, and what can be added in the other",
      prefs.chosen.keys() == dialogs.TOOLBAR_DEFAULT and prefs.available.keys() == ["|"] + list(dialogs.TOOLBAR_EXTRAS)
      and prefs.chosen.item(0).text() == "Page panel" and not prefs.chosen.item(0).icon().isNull()
      and not prefs.reset_button.isEnabled() and not prefs.up_button.isEnabled() and not prefs.add_button.isEnabled(),
      f"{prefs.chosen.keys()} {prefs.available.keys()}")
from kosmospdf import theme as _theme  # noqa: E402
_four = [prefs.add_button, prefs.remove_button, prefs.up_button, prefs.down_button]
_imgs = [b.icon().pixmap(18).toImage() for b in _four]
check("Add, Remove, Move Up and Move Down each carry their own chevron, drawn as the icons on OK and Cancel are",
      not any(b.icon().isNull() for b in _four) and all(_imgs[i] != _imgs[k] for i in range(4) for k in range(i))
      and _imgs == [_theme.dialog_icon(f"chevron-{n}").pixmap(18).toImage() for n in ("right", "left", "up", "down")]
      and not any(b.isEnabled() for b in _four)       # nothing selected yet: and still at full colour
      and _imgs == [b.icon().pixmap(18, b.icon().Mode.Disabled).toImage() for b in _four]
      and [b.text() for b in _four] == ["&Add", "Re&move", "Move &Up", "Move &Down"])
prefs.reject()
_seen = {}
_w2 = window.MainWindow(); _w2.show(); pump()


def rearrange(d):
    pick(d.chosen, "print"); d.remove_item()
    pick(d.chosen, "undo"); d.remove_button.click()
    pump(); _seen["live"] = toolbar_now(w)
    pick(d.chosen, "find"); d.move_item(-1); d.up_button.click()        # Find to before Save
    pick(d.chosen, "zoom"); pick(d.available, "fit"); d.add_item()      # the fits after the zoom
    pick(d.available, "redact"); d.chosen.clearSelection(); d.add_button.click()    # nothing selected: at the end
    pick(d.available, "|"); pick(d.chosen, "label"); d.add_item()       # a divider between Label and Redact
    _seen["divider stays"] = d.available.keys()[0] == "|"
    _seen["keys"] = d.toolbar_keys()


prefs_do(rearrange)
_now = toolbar_now(w)
_want = ["thumbs", "|", "open", "find_bar", "save", "ocr", "|", "?", "?", "zoom_out", "?", "zoom_in", "fit_width", "fit_page",
         "|", "rotate_left", "rotate_right", "|", "mode_hand", "mode_select", "?", "mode_typewriter", "?", "mode_label", "|",
         "clean", "mode_redact"]
check("items can be taken off, added and moved, and the toolbar follows, with no divider doubled where a group went",
      _now == _want and _seen["divider stays"], str(_now))
check("Presentation View, no longer the last item, is a button in its place like the rest, and leaves the right end",
      not w.clean_pinned.isVisible() and w.toolbar.widgetForAction(w.actions_by_name["clean"]) is not None)
check("the toolbar changes as it is done, before OK, and in every window",
      "print" not in _seen["live"] and "undo" not in _seen["live"] and toolbar_now(_w2) == _now, str(_seen["live"]))
roomy()
check("the widgets come through being moved: page box, zoom box, highlight colours and font size",
      all(x.isVisible() for x in (w.page_box, w.page_total, w.zoom_box, w.color_button, w.font_size))
      and w.color_button.menu() is not None and w.open_button.menu() is w.open_recent_menu
      and w.open_button.popupMode() == QToolButton.MenuButtonPopup)
check("what is taken off stays in the menus, with its shortcut", w.actions_by_name["print"] in w.menu_actions("File")
      and all(w.actions_by_name[n].isVisible() and w.actions_by_name[n] in w.actions() for n in ("print", "undo", "redo")))
_btn = {n: w.toolbar.widgetForAction(w.actions_by_name[n]) for n in ("mode_redact", "ocr", "mode_typewriter", "fit_page", "save")}
check("buttons keep their looks wherever they are: a word beside OCR, Typewriter and Redact, an icon alone for the rest",
      [_btn[n].toolButtonStyle() == Qt.ToolButtonTextBesideIcon for n in _btn] == [True, True, True, False, False]
      and w.color_button.toolButtonStyle() == Qt.ToolButtonTextBesideIcon and w.ocr_button is _btn["ocr"]
      and not any(b.icon().isNull() for b in _btn.values()))
_btn["mode_redact"].click(); pump()
check("the Redact button switches to redacting, and shows pressed", w.mode == "redact" and w.redact_bar.isVisible()
      and _btn["mode_redact"].isChecked())
w.set_mode("select")
_w3 = window.MainWindow(); _w3.show(); pump()
check("a window opened afterwards has the same toolbar", toolbar_now(_w3) == _now)
_w2.close(); _w3.close(); pump()
prefs = dialogs.PreferencesDialog(w, w.toolbar_icons())
check("the dialog opens on the toolbar as arranged, with the rest in their usual order on the left",
      prefs.toolbar_keys() == _seen["keys"] and prefs.available.keys() == ["|", "print", "undo", "pages", "bates",
                                                                              "bates_files", "label_files", "combine"]
      and prefs.reset_button.isEnabled(), str(prefs.available.keys()))
pick(prefs.chosen, "open")
check("Open can be moved but not taken off", not prefs.remove_button.isEnabled() and prefs.down_button.isEnabled())
prefs.remove_item()
_kept = "open" in prefs.toolbar_keys()
# a drag, as Qt leaves the lists after one: Open dropped on the left, Print dropped in at the top on the right
prefs.available.addItem(prefs.chosen.takeItem(prefs.chosen.keys().index("open")))
prefs.chosen.insertItem(0, prefs.available.takeItem(prefs.available.keys().index("print")))
pump()
check("dragging between the lists works the same: Print goes on where dropped, and Open, dragged off, goes back",
      _kept and prefs.toolbar_keys()[:4] == ["print", "thumbs", "open", "|"] and "open" not in prefs.available.keys()
      and "print" not in prefs.available.keys(),
      str(prefs.toolbar_keys()))
check("two dividers are never left together in the list", "|,|" not in ",".join(prefs.toolbar_keys()))
prefs.reject(); pump()
prefs_do(lambda d: (pick(d.chosen, "save"), d.remove_item(), pump(), _seen.update(cancel=toolbar_now(w))), ok=False)
check("Cancel puts the toolbar back as it was when the dialog opened", "save" not in _seen["cancel"] and toolbar_now(w) == _now)


def strip(d):
    for key in [k for k in d.toolbar_keys() if k != "open"]:
        pick(d.chosen, key); d.remove_item()


prefs_do(strip)
check("with everything taken off, Open and the menu button remain", toolbar_now(w) == ["open"] and w.menu_button.isVisible()
      and not w.clean_pinned.isVisible()
      and not w.page_box.isVisible() and not w.font_size.isVisible(), str(toolbar_now(w)))
prefs_do(lambda d: d.reset_button.click())
check("Reset to Default puts the toolbar back as it first was", toolbar_now(w) == _tb_before and w.clean_pinned.isVisible()
      and dialogs.toolbar_layout() == dialogs.TOOLBAR_DEFAULT)
# choices made with the tick boxes this replaced are carried over
dialogs.settings().remove("toolbar/layout")
dialogs.settings().setValue("toolbar/hidden", "print,undo,rotate"); dialogs.settings().setValue("toolbar/shown", "redact,bates")
w.apply_toolbar(); pump()
check("a toolbar set up with the earlier tick boxes comes across as it was",
      toolbar_now(w) == ["thumbs", "|", "open", "save", "ocr", "find_bar", "|", "?", "?", "zoom_out", "?", "zoom_in", "|",
                         "mode_hand", "mode_select", "?", "mode_typewriter", "?", "mode_label", "mode_redact", "|", "bates"]
      and w.clean_pinned.isVisible(),
      str(toolbar_now(w)))
dialogs.settings().setValue("toolbar/layout", "nonsense,save,save,|,zoom")
check("a damaged setting still gives a toolbar, with Open on it", dialogs.toolbar_layout() == ["open", "save", "|", "zoom"])
for _k in dialogs.PreferencesDialog.TOOLBAR_KEYS:
    dialogs.settings().remove(_k)
w.apply_toolbar(); pump()
check("(toolbar back to the usual for the rest of the run)", toolbar_now(w) == _tb_before)
w.resize(_size_before); pump()

# a file reopens at the page and zoom it was left at
_left = os.path.join(OUT, "left.pdf")
shutil.copy(os.path.join(SAMPLES, "sample.pdf"), _left)


def reopen(leave=None):
    """Open the file, say where it came up, optionally move (zoom, fit, page), and close it."""
    w.open_files([_left]); settle(100)
    tab = w.tab
    got = (tab.view.fit, round(tab.view.zoom * 100), tab.view.current_page)
    if leave:
        tab.view.set_zoom(leave[0], leave[1]); tab.view.go_to_page(leave[2]); pump()
    w.close_tab(tab); pump()
    return got


first = reopen(leave=(1.5, None, 2))
check("a file not seen before opens at the default zoom, on its first page", first[0] == "width" and first[2] == 0, str(first))
back = reopen(leave=(None, "page", 1))
check("closed at 150% on page 3, it reopens there", back == (None, 150, 2), str(back))
back = reopen()
check("a fit is remembered as a fit", back[0] == "page" and back[2] == 1, str(back))
dialogs.settings().setValue("view/default_zoom", "200%")
check("the file's own place wins over the default zoom", reopen()[0] == "page")
prefs = dialogs.PreferencesDialog(w)
prefs.remember.setChecked(False); prefs.accept()
back = reopen(leave=(0.5, None, 2))
check("with remembering turned off, files open at the default, and nothing is kept",
      back == (None, 200, 0) and dialogs.settings().value("view/files") is None, str(back))
prefs = dialogs.PreferencesDialog(w)
prefs.remember.setChecked(True); prefs.accept()
reopen(leave=(0.5, None, 2))
w.clear_recent()
check("Clear Recent Documents forgets where files were left as well", reopen() == (None, 200, 0))
dialogs.settings().remove("view/default_zoom"); dialogs.forget_views()

# --- Help > Check for Updates ------------------------------------------------------------------------------------
from PySide6.QtCore import QObject, Signal  # noqa: E402
from PySide6.QtGui import QDesktopServices  # noqa: E402
from kosmospdf import updates  # noqa: E402

said, opened, press = [], [], [False]
real_box_exec, real_open_url = QMessageBox.exec, QDesktopServices.openUrl
real_latest, real_flatpak, real_id, real_superseded = (updates.latest_release, updates.FlatpakUpdate, updates.FLATPAK_ID,
                                                       updates.superseded)


def _box_exec(self):
    said.append(self.text())
    if press[0] and self.defaultButton():
        self.defaultButton().click()
    return 0


class FakeFlatpak(QObject):
    """Stands in for Flatpak's update service, which a test must not set going."""
    progress = Signal(int)
    done = Signal(str, str)
    stopped = False

    def start(self, window_id=""):
        self.asked = window_id

    def stop(self):
        self.stopped = True


def look(latest):
    """Help > Check for Updates outside the Flatpak, with GitHub answering `latest`
    (or failing, if that is an exception); what the app then said."""
    def answer(timeout=15):
        if isinstance(latest, Exception):
            raise latest
        return latest
    updates.latest_release = answer
    del said[:]
    w.actions_by_name["updates"].trigger()
    for _ in range(200):
        if w.update_check.finished:
            break
        pump(1)
    return said[-1] if said else ""


QMessageBox.exec = _box_exec
QDesktopServices.openUrl = staticmethod(lambda url: opened.append(url.toString()) or True)
try:
    mine = updates.__version__
    check("version numbers compare by number, not by spelling",
          updates.version_key("0.10.0") > updates.version_key("0.9.9") and updates.version_key("v0.5.1") == (0, 5, 1)
          and updates.version_key("soon") == ())
    bare = window.MainWindow()
    check("Check for Updates is at the foot of the menu, and works with no document open",
          w.actions_by_name["updates"] in w.menu_contents()[2] and bare.actions_by_name["updates"].isEnabled())
    bare.close()

    updates.FLATPAK_ID = None
    text = look(mine)
    check("with nothing newer released, it says this is the latest version", f"{mine} is the latest version" in text, text)
    text = look("0.0.1")
    check("an older release than the one running is not offered", "latest version" in text and not opened, text)
    text = look("99.0.0")
    check("a newer release is announced with both version numbers, and nothing is downloaded unasked",
          "99.0.0 is available" in text and mine in text and not opened, text)
    press[0] = True
    look("v99.0.0")
    press[0] = False
    check("its button opens the download", len(opened) == 1 and opened[0] in (updates.INSTALLER, updates.DOWNLOAD_PAGE),
          str(opened))
    text = look(OSError("no network here"))
    check("when the check can't be made, it says so and why", "Couldn't check" in text and "no network here" in text, text)

    updates.FLATPAK_ID, updates.FlatpakUpdate, updates.superseded = "law.kosmos.KosmosPDF", FakeFlatpak, lambda: False
    del said[:]
    w.check_for_updates()
    job = w.update_check
    w.check_for_updates()
    check("inside the Flatpak it asks Flatpak to update, once however often it is clicked",
          isinstance(job.worker, FakeFlatpak) and w.update_check is job and job.dlg.isVisible() and not said)
    job.worker.progress.emit(40)
    check("the installation shows its progress", job.dlg.value() == 40 and "Installing" in job.dlg.labelText(),
          f"{job.dlg.value()} {job.dlg.labelText()}")
    job.worker.done.emit("updated", "")
    check("once installed, it says to close and reopen the app", job.finished and not job.dlg.isVisible()
          and "has been updated" in said[-1] and "open it again" in said[-1], str(said))

    def flatpak_says(outcome, detail=""):
        del said[:]
        w.check_for_updates()
        w.update_check.worker.done.emit(outcome, detail)
        return said[-1] if said else ""

    text = flatpak_says("current")
    check("with nothing to install, it says this is the latest version", f"{mine} is the latest version" in text, text)
    updates.superseded = lambda: True
    text = flatpak_says("current")
    check("if the update went in while the app was running, it says to reopen it", "already installed" in text, text)
    updates.superseded = lambda: False
    text = flatpak_says("denied")
    check("if updating was turned down, it says so and gives the command to do it by hand",
          "isn't allowed" in text and "flatpak update law.kosmos.KosmosPDF" in text, text)
    text = flatpak_says("failed", "While pulling: no route to host")
    check("a failure is reported with its reason", "couldn't be updated" in text and "no route to host" in text, text)
    del said[:]
    w.check_for_updates()
    job = w.update_check
    job.dlg.findChild(QPushButton).click()
    job.worker.done.emit("updated", "")
    check("Cancel calls the update off, and a late answer is ignored", job.worker.stopped and job.finished and not said,
          str(said))

    # Without being asked: once a day inside the Flatpak, unless turned off in Preferences.
    from kosmospdf.dialogs import settings as _us, PreferencesDialog as _UPrefs
    _real_dbus = updates.QDBusMessage
    updates.QDBusMessage = updates.QDBusMessage or object
    _us().remove(updates.LAST_QUIET); _us().remove(updates.AUTOMATIC)
    _now = updates.time.time()
    _due0 = updates.quiet_due(_now)
    quiet = updates.QuietUpdate(w); quiet.timer.stop()
    del said[:]
    quiet.look()
    _first = quiet.worker
    quiet.look()
    _same, _due1 = quiet.worker is _first, updates.quiet_due()
    _first.done.emit("current", "")
    check("inside the Flatpak the app asks for an update by itself, once, and notes when",
          _due0 and isinstance(_first, FakeFlatpak) and _same and not _due1 and not updates.quiet_due()
          and updates.quiet_due(_now + updates.QUIET_EVERY + 60) and abs(float(_us().value(updates.LAST_QUIET)) - _now) < 60)
    check("when there is nothing newer it says nothing", quiet.worker is None and quiet.box is None and not said)
    _us().remove(updates.LAST_QUIET)
    quiet.look(); quiet.worker.done.emit("failed", "no route to host")
    check("nor when the request fails", quiet.box is None and not said and not quiet.told)
    _us().remove(updates.LAST_QUIET)
    quiet.look(); quiet.worker.done.emit("updated", ""); pump()
    _box = quiet.box
    check("when a new version was installed, a note that doesn't hold up the work says to close and reopen",
          _box is not None and _box.isVisible() and not _box.isModal() and "has been installed" in _box.text()
          and "open it again" in _box.text() and not said, str(said))
    _us().remove(updates.LAST_QUIET)
    quiet.look()
    check("and it doesn't ask again in that run", quiet.worker is None)
    _box.close(); quiet.told = False
    _prefs = _UPrefs(w); _shown = not _prefs.auto_update.isHidden() and _prefs.auto_update.isChecked()
    _prefs.auto_update.setChecked(False); _prefs.accept()
    quiet.look()
    check("Preferences turns automatic updates off", _shown and not updates.automatic() and not updates.quiet_due() and quiet.worker is None)
    updates.FLATPAK_ID = None
    _prefs = _UPrefs(w); _hidden = _prefs.auto_update.isHidden(); _prefs.reject()
    _us().remove(updates.AUTOMATIC)
    check("outside the Flatpak there is no such switch, and nothing is asked", _hidden and not updates.quiet_due())
    quiet.deleteLater(); updates.QDBusMessage = _real_dbus
finally:
    QMessageBox.exec, QDesktopServices.openUrl = real_box_exec, real_open_url
    updates.latest_release, updates.FlatpakUpdate, updates.FLATPAK_ID, updates.superseded = (
        real_latest, real_flatpak, real_id, real_superseded)

# --- Ctrl+Home and Ctrl+End ---------------------------------------------------------------------------------------
w.tabs.setCurrentWidget(t)
w.activateWindow(); pump(100)
_bar = t.view.verticalScrollBar()
t.view.canvas.setFocus(); pump()
QTest.keyClick(w, Qt.Key_End, Qt.ControlModifier); pump()
_at_end = _bar.value() == _bar.maximum() > 0 and t.view.current_page == t.pdoc.page_count - 1
QTest.keyClick(w, Qt.Key_Home, Qt.ControlModifier); pump()
check("Ctrl+End goes to the bottom of the document and Ctrl+Home back to the top",
      _at_end and _bar.value() == _bar.minimum() and t.view.current_page == 0,
      f"{_at_end} {_bar.value()} {t.view.current_page} of {t.pdoc.page_count}")
# In a text box the keys are the box's own, and the document stays where it is.
QTest.keyClick(w, Qt.Key_End, Qt.ControlModifier); pump()
w.page_box.setFocus(); w.page_box.setText("12"); pump()
QTest.keyClick(w.page_box, Qt.Key_Home, Qt.ControlModifier); pump()
check("typed in a text box, Ctrl+Home leaves the document where it is",
      _bar.value() == _bar.maximum() > 0, f"{_bar.value()} of {_bar.maximum()}")
t.view.go_to_end(bottom=False); t.view.canvas.setFocus(); pump()

# --- two scans open at once, each numbering its palette the same way ---------------------------------------------
# MuPDF's store would give the second file the first one's palette (see core.claim_store).
def palette_scan(name, paper):
    """A one-page PDF whose page is a single indexed image, every pixel index 1, with
    `paper` as palette entry 1. Built the same way each time, so two of them differ only
    in the palette, which has the same object number in both."""
    doc = fitz.open()
    page = doc.new_page(width=200, height=200)
    pal, img, con = doc.get_new_xref(), doc.get_new_xref(), doc.get_new_xref()
    for xref, obj, data in (
            (pal, "<<>>", bytes((90, 90, 90)) + bytes(paper)),
            (img, f"<</Type/XObject/Subtype/Image/Width 2/Height 2/BitsPerComponent 8"
                  f"/ColorSpace[/Indexed/DeviceRGB 1 {pal} 0 R]>>", b"\x01\x01\x01\x01"),
            (con, "<<>>", b"200 0 0 200 0 0 cm /Im1 Do")):
        doc.update_object(xref, obj)
        doc.update_stream(xref, data, compress=False)
    doc.xref_set_key(page.xref, "Resources", f"<</XObject<</Im1 {img} 0 R>>>>")
    doc.xref_set_key(page.xref, "Contents", f"{con} 0 R")
    path = os.path.join(OUT, name)
    doc.save(path)
    doc.close()
    return path


def paper_seen(tab):
    pm = tab.view.render(0)
    return pm.toImage().pixelColor(pm.width() // 2, pm.height() // 2).name()


w.open_files([palette_scan("palette-dark.pdf", (20, 20, 20))])
_dark_tab = w.tab
pump(200)
w.open_files([palette_scan("palette-white.pdf", (255, 255, 255))])
_white_tab = w.tab
pump(200)
_thumb = _white_tab.thumbs.item(0).icon().pixmap(60, 60).toImage()
check("two scans open together are each drawn in their own colours, pages and thumbnails",
      paper_seen(_white_tab) == "#ffffff" and paper_seen(_dark_tab) == "#141414" and paper_seen(_white_tab) == "#ffffff"
      and _thumb.pixelColor(_thumb.width() // 2, _thumb.height() // 2).name() == "#ffffff",
      f"{paper_seen(_white_tab)} {paper_seen(_dark_tab)}")
for _tab in (_dark_tab, _white_tab):
    w.close_tab(_tab)

# --- 0.6.3: redaction removes everything under a mark, and nothing beside it -----------------------------------------
from kosmospdf import core, labels as _labels, app as _app  # noqa: E402
from kosmospdf.core import mark_redaction  # noqa: E402
from kosmospdf.pageview import nearest_char, word_bounds, page_chars  # noqa: E402


def _model(doc, **kw):
    return PdfDocument(fitz.open("pdf", doc.tobytes()), title="t.pdf", **kw)


_d = fitz.open(); _pg = _d.new_page(width=612, height=792)
for _n, _line in enumerate(["First line keeps this text", "Second has SECRETNAME inside it", "Third line also stays whole"]):
    _pg.insert_text((72, 100 + _n * 13.8), _line, fontsize=12, fontname="tiro")
_wd = fitz.Widget(); _wd.field_name = "ssn"; _wd.field_type = fitz.PDF_WIDGET_TYPE_TEXT
_wd.rect = fitz.Rect(72, 200, 250, 220); _wd.field_value = "123-45-6789"; _pg.add_widget(_wd)
_pg.add_ink_annot([[(72, 270), (120, 250), (160, 280), (200, 255)]])
_sh = _pg.new_shape(); _sh.draw_polyline([(100 + 4 * k, 350 + (10 if k % 2 else -10)) for k in range(40)])
_sh.finish(color=(0, 0, 1), width=1); _sh.commit()                      # a signature, running on to x=256
_sh = _pg.new_shape()
for _y in (450, 470): _sh.draw_line((72, _y), (540, _y))
_sh.finish(color=(0, 0.5, 0), width=0.5); _sh.commit()                  # a table's rules
_pg.insert_text((80, 464), "cell 987-65-4321", fontsize=10)
_m = _model(_d); _mp = _m.doc[0]
for _r in (_mp.search_for("SECRETNAME")[0], fitz.Rect(70, 195, 255, 225), fitz.Rect(70, 245, 205, 285),
           fitz.Rect(95, 335, 250, 365), _mp.search_for("987-65-4321")[0]):
    mark_redaction(_mp, _r)
_copy = _m.redacted_copy("black")
_cpath = os.path.join(OUT, "redacted-063.pdf"); _copy.save(_cpath)
_rd = fitz.open(_cpath); _rp = _rd[0]; _txt = _rp.get_text()
_cols = [d["color"] for d in _rp.get_drawings()]
check("redacting a word leaves the lines above and below whole",
      "SECRETNAME" not in _txt and "First line keeps this text" in _txt and "Third line also stays whole" in _txt
      and "Second has" in _txt and "inside it" in _txt, repr(_txt[:90]))
check("a filled-in form field under a mark is removed, value and all",
      not list(_rp.widgets()) and "123-45-6789" not in _txt
      and not any("123-45-6789" in _rd.xref_object(x) for x in range(1, _rd.xref_length())))
check("an ink annotation under a mark is removed", not list(_rp.annots()))
check("a drawing mostly under a mark is removed whole, where it runs past the mark too", (0.0, 0.0, 1.0) not in _cols, _cols)
check("rules that a mark only crosses stay, and the text under the mark still goes",
      (0.0, 0.5, 0.0) in _cols and "987-65" not in _txt and "cell" in _txt)
check("the original is left with its marks and its content", _m.redaction_count() == 5 and "SECRETNAME" in _m.doc[0].get_text())

_d = fitz.open(); _pg = _d.new_page(width=612, height=792)
_pg.insert_text((200, 300), "SECRETNAME", fontsize=14); _pg.insert_text((200, 500), "other words stay", fontsize=14)
_pg.set_cropbox(fitz.Rect(50, 80, 500, 700)); _pg.set_rotation(90)
_m = _model(_d); _mp = _m.doc[0]; _r = _mp.search_for("SECRETNAME")[0]; mark_redaction(_mp, _r)
_vis = _r * _mp.rotation_matrix
_rp = _m.redacted_copy("black").doc[0]; _px = _rp.get_pixmap()
check("on a page both turned and cropped, the box is drawn where the redacted text was",
      _px.pixel(int((_vis.x0 + _vis.x1) / 2), int((_vis.y0 + _vis.y1) / 2)) == (0, 0, 0)
      and "other words stay" in _rp.get_text() and "SECRET" not in _rp.get_text() and _rp.rotation == 90)

# OCR with marks unapplied asks first, as PDF/A and Flatten do.
_asked = []
_real_ask, _real_need = window.MainWindow._ask_redacted_copy, window.MainWindow._need_ocrmypdf
window.MainWindow._ask_redacted_copy = lambda self, doing: (_asked.append(doing), False)[1]
window.MainWindow._need_ocrmypdf = lambda self: True
_marked = os.path.join(OUT, "marked-063.pdf")
_d = fitz.open(); _d.new_page().insert_text((72, 100), "Marked SECRETNAME here"); _d.save(_marked)
w.open_files([_marked]); _mt = w.tab; pump()
mark_redaction(_mt.pdoc.doc[0], fitz.Rect(100, 85, 200, 105)); _mt.pdoc.edited([0])
w.ocr()
window.MainWindow._ask_redacted_copy, window.MainWindow._need_ocrmypdf = _real_ask, _real_need
check("OCR on a document with unapplied redaction marks offers the redacted copy first, and stops if declined",
      _asked == ["OCR"] and not w.jobs and _mt.pdoc.redaction_count() == 1)

# A redacted copy can't be saved over its original, nor any file over one open in another tab.
_warned = []
_real_save_name, _real_warning = QFileDialog.getSaveFileName, QMessageBox.warning
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (_marked, ""))
QMessageBox.warning = staticmethod(lambda *a, **k: _warned.append(a[2]))
_rt = w.redacted_copy(_mt); pump()
_saved_over = w.save_as(_rt)
check("a redacted copy is not saved over its original, which is open in another tab",
      _saved_over is False and len(_warned) == 1 and "SECRETNAME" in fitz.open(_marked)[0].get_text())
# Typed without ".pdf", the name the dialog checked isn't the one written: ask about that one.
_bare = os.path.join(OUT, "bare-063")
with open(_bare + ".pdf", "wb") as _f: _f.write(b"an existing file")
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (_bare, ""))
_real_question = QMessageBox.question
_questions = []
QMessageBox.question = staticmethod(lambda *a, **k: (_questions.append(a[2]), QMessageBox.No)[1])
_kept = w.save_as(_rt) is False and open(_bare + ".pdf", "rb").read() == b"an existing file"
QMessageBox.question = _real_question
check("Save As with the name typed without .pdf asks before replacing the file of that name", _kept and len(_questions) == 1)
QFileDialog.getSaveFileName, QMessageBox.warning = _real_save_name, _real_warning
for _tab in (_rt, _mt):
    _tab.pdoc.modified = False
    w.close_tab(_tab)

# --- 0.6.3: saving ------------------------------------------------------------------------------------------------
_enc = os.path.join(OUT, "locked-063.pdf")
_d = fitz.open(); _d.new_page().insert_text((72, 100), "protected")
_d.save(_enc, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="open", owner_pw="own", permissions=int(fitz.PDF_PERM_PRINT))
from PySide6.QtWidgets import QInputDialog  # noqa: E402
_real_text = QInputDialog.getText
QInputDialog.getText = staticmethod(lambda *a, **k: ("open", True))
w.open_files([_enc]); _et = w.tab; pump()
QInputDialog.getText = _real_text
_perm = _et.pdoc.permissions
_et.pdoc.rotate([0], 90); _et.pdoc.undo(); _et.pdoc.rotate([0], 90)
w.save(_et)
_e = fitz.open(_enc)
check("a file opened with a password is saved protected by the same password, with the same restrictions",
      bool(_e.needs_pass) and _e.authenticate("open") == 2 and _e[0].rotation == 90 and _e.permissions == _perm
      and not fitz.open(_enc).authenticate("wrong"), f"{_et.pdoc.password!r} {_perm}")
w.close_tab(_et)

_six = os.path.join(OUT, "six-063.pdf")
_d = fitz.open()
for _n in range(6): _d.new_page().insert_text((72, 100), f"Page {_n + 1} words here")
_d.embfile_add("note.txt", b"attached"); _d.set_page_labels([{"startpage": 0, "prefix": "A-", "style": "D", "firstpagenum": 1}])
_d.save(_six)
w.open_files([_six]); _st = w.tab; _sv = _st.view; pump()
_st.pdoc.move_pages([4, 1], 0)
check("moving pages keeps the document's attachments and page labels, and puts the pages in order",
      [_st.pdoc.doc[i].get_text().split()[1] for i in range(6)] == ["2", "5", "1", "3", "4", "6"]
      and _st.pdoc.doc.embfile_count() == 1 and bool(_st.pdoc.doc.get_page_labels()))
_st.pdoc.delete_pages([0]); pump()
_pg0 = _st.pdoc.doc[0]             # (an annotation lives only as long as its page object)
_nx = [_pg0.add_freetext_annot(fitz.Rect(72, 200 + 40 * k, 200, 230 + 40 * k), f"note {k}", fontsize=12).xref for k in range(3)]
_st.pdoc.edited([0]); pump()
_sv.sel_annot = (0, _nx[0])
_keys = [_st.pdoc.key(i) for i in range(5)]
w.save(_st); pump()
_sv.canvas.repaint()
check("saving leaves the open document's pages and annotations numbered as they were",
      _keys == [_st.pdoc.key(i) for i in range(5)] and _sv.sel_annot == (0, _nx[0]))
_sv.delete_selected_annot(); pump()
check("so Delete after a save removes the annotation that was selected, not another",
      sorted(a.info["content"] for a in _st.pdoc.doc[0].annots()) == ["note 1", "note 2"])
_st.pdoc.to_bytes()
check("and the bytes handed to OCR are made from a copy, the open document untouched", _keys[1:] == [_st.pdoc.key(i) for i in range(1, 5)])

# A note still being typed goes into the save; one being edited isn't written hidden.
_sv.go_to_page(1); pump()
_sv.start_typewriter(1, fitz.Point(100, 300)); _sv.editor.setPlainText("typed and not yet finished")
w.save(_st); pump()
_on_disk = [a.info["content"] for a in fitz.open(_six)[1].annots()]
check("a note still being typed is part of the save", _on_disk == ["typed and not yet finished"] and _sv.editor is None, str(_on_disk))
_pg1 = _st.pdoc.doc[1]
_note = next(_pg1.annots())
_sv.edit_freetext(1, _note); _sv.editor.setPlainText("typed, then edited")
w.save(_st); pump()
_on_disk = [(a.info["content"], bool(a.flags & fitz.PDF_ANNOT_IS_HIDDEN)) for a in fitz.open(_six)[1].annots()]
check("a note open for editing is saved with its new text, and not hidden", _on_disk == [("typed, then edited", False)], str(_on_disk))
_sv.start_typewriter(1, fitz.Point(100, 400)); _sv.editor.setPlainText("closing with this open")
_st.pdoc.settle()
check("and a note being typed counts as an unsaved change when the tab is closed", _st.pdoc.modified is True)
w.save(_st)

# Changed on disk by something else since it was opened: ask before replacing that version.
_st.pdoc.rotate([0], 90)
with open(_six, "ab") as _f: _f.write(b"\n% another program wrote this\n")
_questions = []
QMessageBox.question = staticmethod(lambda *a, **k: (_questions.append(a[2]), QMessageBox.No)[1])
_declined = w.save(_st) is False and open(_six, "rb").read().endswith(b"wrote this\n")
QMessageBox.question = _real_question
check("a file changed on disk by another program is not saved over without asking",
      _declined and len(_questions) == 1 and "changed by another program" in _questions[0])

# The thumbnail selection follows the pages: after a delete, the pages that moved up aren't selected.
_st.thumbs.select_pages([1, 3]); pump()
_st.delete_pages(); pump()
check("after deleting the selected pages, no other pages are left selected in their place",
      _st.pdoc.page_count == 3 and _st.thumbs.selected_pages() == [], str(_st.thumbs.selected_pages()))
_st.thumbs.select_pages([0, 1]); _sv.go_to_page(2); pump()
_shown = _st.target_pages()
_st.thumbs.setVisible(False)
check("with the page panel hidden, a page command means the page in view, not the panel's unseen selection",
      _shown == [0, 1] and _st.target_pages() == [2])
_st.thumbs.setVisible(True)
_st.pdoc.modified = False
w.close_tab(_st)

# --- 0.6.3: Bates numbering, file lists, printing, thumbnail drops
import struct  # noqa: E402
_bd = os.path.join(work, "bates-review"); os.makedirs(_bd, exist_ok=True)
_bd_tops = set(app.topLevelWidgets())


def _bd_pdf(name, pages, text="page"):
    d = fitz.open()
    for k in range(pages):
        d.new_page(width=612, height=792).insert_text((72, 100), f"{text} {k + 1}")
    d.save(os.path.join(_bd, name)); d.close()
    return os.path.join(_bd, name)


def _bd_tiff(name, frames):
    """An uncompressed 8 by 8 grey TIFF of several pages, one directory after another."""
    data = b"II*\0" + struct.pack("<I", 8)
    for k in range(frames):
        tags = [(256, 8), (257, 8), (258, 8), (259, 1), (262, 1), (273, len(data) + 2 + 9 * 12 + 4), (277, 1), (278, 8), (279, 64)]
        after = tags[5][1] + 64 if k < frames - 1 else 0
        data += struct.pack("<H", 9) + b"".join(struct.pack("<HHII", tag, 4, 1, v) for tag, v in tags) + struct.pack("<I", after)
        data += bytes([200]) * 64
    with open(os.path.join(_bd, name), "wb") as f_:
        f_.write(data)
    return os.path.join(_bd, name)


def _bd_rows(dlg):
    return [dlg.list.list.item(k).text() for k in range(dlg.list.list.count())]


_bd_real = QMessageBox.question, QMessageBox.information, QMessageBox.warning, QMessageBox.exec
_bd_said = []
QMessageBox.information = staticmethod(lambda *a, **k: _bd_said.append(a[2]))
_bd_out = os.path.join(_bd, "numbered")
_bd_two = _bd_pdf("two.pdf", 2)
_bd_dlg = dialogs.BatesFilesDialog(None, [_bd_tiff("production.tif", 2), _bd_two])
_bd_dlg.fields.prefix.setText("TIF"); _bd_dlg.fields.suffix.setText(""); _bd_dlg.fields.start.setValue(1); _bd_dlg.fields.digits.setValue(6)
_bd_dlg.folder.setText(_bd_out); _bd_dlg.naming.setCurrentIndex(_bd_dlg.naming.findData("number"))
_bd_shown, _bd_want = [(a, b) for _, a, b in _bd_dlg.ranges()], _bd_dlg.targets()
_bd_dlg.accept()
_bd_done, _bd_next = dialogs.number_files(_bd_dlg.list.files(), _bd_out, "number", 1, _bd_dlg.fields)
check("a TIFF of two pages takes two Bates numbers, in the list as in the run",
      _bd_shown == [(1, 2), (3, 4)] == [(a, b) for _, a, b in _bd_done] and _bd_want == [d for d, _, _ in _bd_done],
      f"{_bd_shown} {_bd_done}")
_bd_before = open(_bd_want[0], "rb").read()
_bd_dlg.fields.prefix.setText("TIF")
try:
    dialogs.number_files([_bd_two], _bd_out, "number", 1, _bd_dlg.fields); _bd_error = ""
except FileExistsError as exc:
    _bd_error = str(exc)
check("a file in the way that nobody agreed to replace stops the numbering and is left as it was",
      "TIF000001.pdf" in _bd_error and open(_bd_want[0], "rb").read() == _bd_before
      and sorted(os.listdir(_bd_out)) == ["TIF000001.pdf", "TIF000003.pdf"], _bd_error or "no error")
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
_bd_dlg.accept()
dialogs.number_files(_bd_dlg.list.files(), _bd_out, "number", 1, _bd_dlg.fields)
check("copies the user agreed to replace are replaced", open(_bd_want[0], "rb").read() != _bd_before)

# What can be typed in the prefix.
_bd_dlg.fields.prefix.setText("O’Neil–“A”…\u00a0")
_bd_doc = fitz.open(); _bd_doc.new_page()
dialogs.stamp_bates(_bd_doc, 1, **_bd_dlg.fields.values())
check("curly quotes, dashes and the like are stamped as plain ones, as the preview shows",
      _bd_doc[0].get_text().strip() == _bd_dlg.fields.fmt(1) == "O'Neil-\"A\"... 000001", repr(_bd_doc[0].get_text()))
_bd_latin = "".join(map(chr, [*range(0x21, 0x7f), *range(0xa1, 0x100)])).replace("\u00ad", "")
_bd_doc = fitz.open(); _bd_doc.new_page(width=3000)
dialogs.stamp_bates(_bd_doc, 1, _bd_latin, 1, "", "Bottom left", 10, 24, False)
_bd_dlg.fields.prefix.setText(_bd_latin)
check("every character the dialog accepts is stamped as itself", _bd_dlg.fields.problem() is None
      and _bd_doc[0].get_text().strip() == _bd_latin + "1", repr(_bd_doc[0].get_text()))
_bd_refused = []
for _bd_c in "€日Š\t":
    _bd_dlg.fields.prefix.setText(f"A{_bd_c}")
    _bd_refused.append(_bd_c in (_bd_dlg.problem() or ""))
check("a character that can't be stamped is refused by name", all(_bd_refused), str(_bd_refused))
_bd_one = dialogs.BatesDialog(None, 3, 1)
_bd_one.fields.prefix.setText("€"); _bd_said.clear(); _bd_one.accept()
check("in the open document's Bates dialog too", _bd_one.result() == 0 and "euro sign" in "".join(_bd_said), str(_bd_said))
_bd_refused = []
for _bd_c in ("A/B-", "../ESC", "A\\", "A:", "A*", "A?", "“A”", "<A", "A>", "A|"):
    _bd_dlg.fields.prefix.setText(_bd_c)
    _bd_refused.append("name can't have" in (_bd_dlg.problem() or ""))
_bd_dlg.naming.setCurrentIndex(_bd_dlg.naming.findData("keep"))
check("a prefix that can't be in a file's name is refused when the files are named by number, and only then",
      all(_bd_refused) and _bd_dlg.problem() is None, f"{_bd_refused} {_bd_dlg.problem()}")

# The file list.
_bd_dlg = dialogs.BatesFilesDialog(None, [_bd_two, _bd_two])
_bd_dlg.fields.prefix.setText("D"); _bd_dlg.fields.suffix.setText(""); _bd_dlg.fields.start.setValue(1); _bd_dlg.fields.digits.setValue(2)
check("a file listed twice shows each copy's own numbers", "D01 – D02" in _bd_rows(_bd_dlg)[0] and "D03 – D04" in _bd_rows(_bd_dlg)[1],
      str(_bd_rows(_bd_dlg)))
_bd_calls, _bd_ranges = [], _bd_dlg.ranges
_bd_dlg.ranges = lambda: _bd_calls.append(1) or _bd_ranges()
_bd_dlg.fields.prefix.setText("E")
check("a keystroke works the numbers out once, not once for every file", len(_bd_calls) == 1, str(len(_bd_calls)))
_bd_list = dialogs.FileList("*")
_bd_list.add(["/a", "/b", "/c", "/d"])
_bd_moves = []
for _bd_sel, _bd_step in (((0, 1), -1), ((2, 3), 1), ((0, 2), -1), ((0, 2, 3), 1), ((1, 2), -1)):
    _bd_list._sort(); _bd_list.list.clearSelection()
    for _bd_k in _bd_sel:
        _bd_list.list.item(_bd_k).setSelected(True)
    _bd_list._move(_bd_step)
    _bd_moves.append("".join(_bd_list.files()).replace("/", ""))
check("Move Up and Move Down keep a block of files in order, at the ends of the list too",
      _bd_moves == ["abcd", "abcd", "acbd", "bacd", "bcad"], str(_bd_moves))
_bd_list = dialogs.FileList("*")
_bd_list.add([f"/{n_}.pdf" for n_ in ("Exhibit 10", "exhibit 3", "Exhibit 2", "2024 notes", "Exhibit 1", "Answer")])
_bd_list._sort()
check("Sort by Name puts Exhibit 2 before Exhibit 10",
      _bd_list.files() == [f"/{n_}.pdf" for n_ in ("2024 notes", "Answer", "Exhibit 1", "Exhibit 2", "exhibit 3", "Exhibit 10")],
      str(_bd_list.files()))

# With every open file numbered, the preview allows for the tabs before this one.
_bd_win = window.MainWindow(); _bd_win.show()
_bd_win.open_files([_bd_pdf("first.pdf", 5), _bd_two]); pump()
_bd_seen, _bd_exec = [], dialogs.BatesDialog.exec


def _bd_number_all(dlg):
    dlg.fields.prefix.setText("ALL"); dlg.fields.suffix.setText(""); dlg.fields.digits.setValue(3); dlg.start.setValue(1)
    _bd_seen.append(dlg.preview.text()); dlg.all_docs.setChecked(True); _bd_seen.append(dlg.preview.text())
    return True


dialogs.BatesDialog.exec = _bd_number_all
try:
    _bd_win.bates()
finally:
    dialogs.BatesDialog.exec = _bd_exec
check("the Bates preview shows the numbers this file gets when all the open files are numbered",
      "ALL001  …  ALL002" in _bd_seen[0] and "ALL006  …  ALL007" in _bd_seen[1]
      and "ALL006" in _bd_win.tab.pdoc.doc[0].get_text(), f"{_bd_seen} {_bd_win.tab.pdoc.doc[0].get_text()!r}")

# Settings that can't be read.
_bd_s = dialogs.settings()
_bd_saved = {k: _bd_s.value(k) for k in ("bates/prefix", "bates/next", "bates/digits", "bates/size", "bates/margin",
                                         "ocr/langs", "ocr/mode", "images/page_size")}
_bd_failed = []
for _bd_bad in ("", "abc", "nan", "99999999999999", ["a", "b"]):
    for _bd_k in _bd_saved:
        _bd_s.setValue(_bd_k, _bd_bad)
    try:
        _bd_one = dialogs.BatesDialog(None, 3, 1); _bd_f = _bd_one.fields
        dialogs.BatesFilesDialog(None); dialogs.OcrDialog(None); dialogs.CombineDialog(None, [_bd_two])
        if (_bd_f.start.value(), _bd_f.digits.value(), _bd_f.font_size.value(), _bd_f.margin.value()) != (1, 6, 10, 24):
            _bd_failed.append((_bd_bad, _bd_f.values()))
    except Exception as exc:
        _bd_failed.append((_bd_bad, repr(exc)))
check("dialogs open with their usual values when the saved ones are damaged", not _bd_failed, str(_bd_failed))
_bd_s.setValue("ocr/mode", "redo"); _bd_ocr = dialogs.OcrDialog(None)
_bd_off = _bd_ocr.deskew.isEnabled(); _bd_ocr.skip.setChecked(True)
check("with Redo OCR the mode used last, Straighten starts out greyed, as it is in that mode",
      not _bd_off and _bd_ocr.deskew.isEnabled())
for _bd_k, _bd_v in _bd_saved.items():
    _bd_s.remove(_bd_k) if _bd_v is None else _bd_s.setValue(_bd_k, _bd_v)

# Pages typed in the print dialog's Pages box: Qt leaves them to CUPS, in the options of a printer there isn't
# one of here, so a stand-in for its engine holds them.


class _BdEngine:
    def __init__(self, options): self.options = options
    def property(self, key): return self.options
    def setProperty(self, key, value): self.options = value


class _BdPrinter(QPrinter):
    def printEngine(self): return self.engine


_bd_got = []
for _bd_o in (["number-up", "1", "page-ranges", "1,3-5"], ["page-ranges", "2-5", "page-set", "even", "number-up", "1"],
              ["number-up", "1", "page-set", "even"], None):
    _bd_e = _BdEngine(_bd_o); _bd_got.append((printing.take_cups_pages(_bd_e, 10), _bd_e.options))
check("the print dialog's Pages box is read, and taken out of what CUPS is told",
      _bd_got == [([0, 2, 3, 4], ["number-up", "1"]), ([1, 3], ["number-up", "1"]),
                  (None, ["number-up", "1", "page-set", "even"]), (None, None)], str(_bd_got))
_bd_was = printing._printer, printing.print_pages, QPrintDialog.exec
_bd_p = _BdPrinter(QPrinter.HighResolution); _bd_p.setOutputFormat(QPrinter.PdfFormat)
_bd_p.setOutputFileName(os.path.join(_bd, "never.pdf")); _bd_sent = []
printing._printer, QPrintDialog.exec = _bd_p, lambda self: QPrintDialog.Accepted
printing.print_pages = lambda p_, doc, pages, progress=None: _bd_sent.append(list(pages)) or True
_bd_doc = fitz.open(os.path.join(_bd, "first.pdf"))
try:
    for _bd_o in (["page-ranges", "4"], ["number-up", "1"]):
        _bd_p.engine = _BdEngine(_bd_o); printing.print_dialog(None, _bd_doc, "Test")
finally:
    printing._printer, printing.print_pages, QPrintDialog.exec = _bd_was
check("only the pages typed there are drawn and sent, and every page when none are", _bd_sent == [[3], [0, 1, 2, 3, 4]], str(_bd_sent))

# Dropping pages in the blank space after the last one, at each width of the panel.
_bd_win.resize(1500, 900); _bd_win.open_files([_bd_pdf("seven.pdf", 7)]); pump()
_bd_th, _bd_drops = _bd_win.tab.thumbs, {}
for _bd_w in (330, 480, 640):
    _bd_win.tab.splitter.setSizes([_bd_w, 900]); pump(300)
    _bd_r = [_bd_th.visualItemRect(_bd_th.item(k)) for k in range(7)]
    _bd_cols = sum(r_.y() == _bd_r[0].y() for r_ in _bd_r)
    _bd_drops[_bd_cols] = [(_bd_th.drop_index(QPoint(r_.center().x() + 5, _bd_r[6].center().y() - 5)),
                            _bd_th.drop_index(QPoint(r_.center().x() - 5, _bd_r[6].bottom() + 60))) for r_ in _bd_r[:_bd_cols]]
check("with three columns, pages dropped beside or below the last page go after it", _bd_drops.get(3) == [(7, 7)] * 3, str(_bd_drops))
check("with one column they go where they did, and with two, below the last row is after the last page",
      _bd_drops.get(1) == [(6, 7)] and _bd_drops.get(2) == [(7, 7), (7, 7)],
      str(_bd_drops))
QMessageBox.question, QMessageBox.information, QMessageBox.warning, QMessageBox.exec = _bd_real
for _bd_t in _bd_win.doc_tabs():
    _bd_t.pdoc.modified = False
_bd_win.close(); pump()
# These dialogs have no parent to delete them. Left until the script ends, they are deleted along with
# the application, which can crash as it exits.
for _bd_t in set(app.topLevelWidgets()) - _bd_tops - {_bd_win}:
    _bd_t.deleteLater()
app.sendPostedEvents(None, QEvent.DeferredDelete); pump()

# --- 0.6.3: selecting text ------------------------------------------------------------------------------------------
_d = fitz.open(); _pg = _d.new_page()
_pg.insert_text((72, 100), "Short line", fontsize=12); _pg.insert_text((72, 113.8), "This is a considerably longer line", fontsize=12)
_ch = page_chars(_pg)
_end = nearest_char(_ch, fitz.Point(72 + 160, 96))
_gap = next(i for i, c in enumerate(_ch) if c[1] == " ")
check("past the end of a short line, the nearest character is that line's last, not one on the next line",
      _ch[_end][2] == _ch[0][2] and _ch[_end][1] == "e")
check("a double-click on the space between two words takes neither word", word_bounds(_ch, _gap) == (_gap, _gap))

# --- 0.6.3: exhibit labels on cropped pages, file names, the label command -------------------------------------------
_lbdir = os.path.join(OUT, "labels-lb"); shutil.rmtree(_lbdir, ignore_errors=True); os.makedirs(_lbdir)


def _lb_drawn(doc):
    """Where the (yellow) label is really drawn on the first page, from the rendered pixels."""
    pix = doc[0].get_pixmap(alpha=False)
    s, n, wd = pix.samples, pix.n, pix.stride
    rows = [y for y in range(pix.height) if b"\xff\xff\xa6" in s[y * wd:(y + 1) * wd]]
    cols = [x for x in range(pix.width)
            if any(s[y * wd + x * n:y * wd + x * n + 3] == b"\xff\xff\xa6" for y in rows[::4])]
    return (cols[0], rows[0], cols[-1] + 1, rows[-1] + 1) if rows and cols else None


def _lb_off(got, center):
    """Whether the drawn label is anything but upright, whole (1.25 by 0.75 inch) and centred there."""
    return got is None or any(abs(a - b) > 4 for a, b in
                              zip(got, (center[0] - 45, center[1] - 27, center[0] + 45, center[1] + 27)))


_lb_wrong = {"placed": [], "edited": [], "turned": []}
for _lb_boxes in ({}, {"CropBox": "[50 60 500 700]"}, {"CropBox": "[0 0 500 700]"}, {"MediaBox": "[-20 -30 592 762]"},
                  {"MediaBox": "[-20 -30 592 762]", "CropBox": "[30 40 500 700]"}, {"CropBox": "[50 60 300 400]", "UserUnit": "2"}):
    for _lb_rot in (0, 90, 180, 270):
        _lb_d = fitz.open(); _lb_x = _lb_d.new_page(width=612, height=792).xref
        for _lb_k, _lb_val in _lb_boxes.items():
            _lb_d.xref_set_key(_lb_x, _lb_k, _lb_val)
        _lb_d.xref_set_key(_lb_x, "Rotate", str(_lb_rot))
        _lb_d = fitz.open("pdf", _lb_d.tobytes()); _lb_pg = _lb_d[0]
        _lb_xref = _labels.add_label(_lb_pg, _labels.label_rect_at(_lb_pg, fitz.Point(200, 120), _labels.DEFAULTS), _labels.DEFAULTS)
        _lb_got = _lb_drawn(_lb_d)
        if _lb_off(_lb_got, (200, 120)):
            _lb_wrong["placed"].append((_lb_boxes, _lb_rot, _lb_got))
        _lb_pg = _lb_d[0]
        for _lb_n in "23":
            _labels.update_label(_lb_pg, _lb_xref, dict(_labels.DEFAULTS, designation=_lb_n))
        _lb_got = _lb_drawn(_lb_d)
        if _lb_off(_lb_got, (200, 120)):
            _lb_wrong["edited"].append((_lb_boxes, _lb_rot, _lb_got))
        _lb_pg = _lb_d[0]; _lb_h = _lb_pg.rect.height
        _lb_pg.set_rotation((_lb_rot + 90) % 360); _labels.fix_rotation(_lb_pg)
        _lb_got = _lb_drawn(_lb_d)
        if _lb_off(_lb_got, (_lb_h - 120, 200)):         # a quarter turn clockwise takes (x, y) to (height - y, x)
            _lb_wrong["turned"].append((_lb_boxes, _lb_rot, _lb_got))
check("a label is drawn where it is put, whatever the page's rotation, crop, origin or unit", not _lb_wrong["placed"],
      str(_lb_wrong["placed"][:3]))
check("…stays there when it is edited", not _lb_wrong["edited"], str(_lb_wrong["edited"][:3]))
check("…and stays there, upright, when the page is rotated", not _lb_wrong["turned"], str(_lb_wrong["turned"][:3]))
_lb_d = fitz.open(); _lb_pg = _lb_d.new_page()
_lb_xref = _labels.add_label(_lb_pg, fitz.Rect(20, 20, 110, 74), dict(_labels.DEFAULTS, caption="Plaintiff\u2019s (Joint) Exhibit \u00e9"))
check("a curly apostrophe in a caption survives in the annotation's text",
      _lb_d[0].load_annot(_lb_xref).info["content"] == "Plaintiff\u2019s (Joint) Exhibit \u00e9 1", _lb_d.xref_get_key(_lb_xref, "Contents")[1])


def _lb_pdf(name, pages=1, marks=()):
    """A PDF in the test's folder, with labels given as (page index, designation)."""
    d = fitz.open()
    for k in range(pages):
        d.new_page().insert_text((72, 100), f"{name} {k}")
    for k, designation in marks:
        _labels.add_label(d[k], fitz.Rect(20, 20, 110, 74), dict(_labels.DEFAULTS, designation=designation))
    d.save(os.path.join(_lbdir, name)); d.close()
    return os.path.join(_lbdir, name)


_lb_terms = dialogs.settings().value("terms/accepted")
dialogs.accept_terms()          # as the command line needs; put back at the end of this block
_lb_f = _lb_pdf("Combined.pdf", 3, ((0, "1"), (1, "2"), (2, "3")))
_lb_g = _lb_pdf("Later.pdf", 2, ((1, "5"),))
_lb_res = label_cli("apply", _lb_f, _lb_g, "--start", "7", "--in-place", "--naming", "keep")
_lb_show = [[(x["page"], x["designation"]) for x in f["labels"]] for f in label_cli("show", _lb_f, _lb_g)[1]["files"]]
check("labelling a combined PDF changes the label on its first page only, and reports the others as left alone",
      _lb_show == [[(1, "7"), (2, "2"), (3, "3")], [(1, "8"), (2, "5")]]
      and [(f["relabelled"], f["previous_designations"], [x["designation"] for x in f["other_labels"]]) for f in _lb_res[1]["files"]]
      == [(True, ["1"], ["2", "3"]), (False, [], ["5"])], f"{_lb_show} {_lb_res}")

_lb_same = ("Doe - Affidavit", "2024 - Tax Return", "NDA - Acme", "Exhibit List - Smith", "Exhibit 2024-01-05 - Letter")
check("naming a file keeps the words, years and dates its name starts with",
      all(_labels.exhibit_name(f"/x/{s}.pdf", "1") == f"Exhibit 1 - {s}.pdf" for s in _lb_same),
      str([_labels.exhibit_name(f"/x/{s}.pdf", "1") for s in _lb_same]))
check("an earlier Exhibit prefix is replaced, whatever form its number takes, and so is the file's own label",
      all(_labels.exhibit_name(f"/x/Exhibit {s} - Letter.pdf", "1") == "Exhibit 1 - Letter.pdf"
          for s in ("7", "B", "AA", "P-1", "12A", "12-A", "A-B", "3.2"))
      and _labels.exhibit_name("/x/2024 - Letter.pdf", "1", carried="2024") == "Exhibit 1 - Letter.pdf"
      and _labels.exhibit_name("/x/Exhibit Pl 3 - Letter.pdf", "1", carried="Pl 3") == "Exhibit 1 - Letter.pdf")
_lb_f, _lb_g = _lb_pdf("Contract.pdf"), _lb_pdf("Letter.pdf")
_lb_one = label_cli("apply", _lb_f, _lb_g, "--start", "P-1", "--in-place")[1]["files"]
_lb_two = label_cli("apply", _lb_one[1]["file"], _lb_one[0]["file"], "--start", "P-1", "--in-place")[1]["files"]
check("running P-1, P-2 again in another order swaps the names, without piling prefixes up",
      [os.path.basename(f["file"]) for f in _lb_two] == ["Exhibit P-1 - Letter.pdf", "Exhibit P-2 - Contract.pdf"]
      and all(os.path.exists(f["file"]) for f in _lb_two), str(_lb_two))

_lb_f, _lb_g = _lb_pdf("One.pdf"), _lb_pdf("Two.pdf")
_lb_before = sorted(os.listdir(_lbdir))
_lb_bad = {s: label_cli("apply", _lb_f, _lb_g, "--start", s, "--in-place") for s in ("3/4", "3\\4", "3:4", "(1)", "1.", "\u00b2")}
check("a start value that can't be numbered on from, or can't go in a file name, is refused with nothing changed",
      all(code == 1 and got is None and s in err for s, (code, got, err) in _lb_bad.items()) and sorted(os.listdir(_lbdir)) == _lb_before,
      str(_lb_bad))
_lb_dlg = _labels.LabelFilesDialog(w, [_lb_f, _lb_g])
_lb_dlg.in_place.setChecked(True); _lb_dlg.fields.designation.setText("3/4"); _lb_said = _lb_dlg.problem()
_lb_dlg.fields.designation.setText("P-1")
check("…and by the dialog too", "3/4" in (_lb_said or "") and _lb_dlg.problem() is None, str(_lb_said))
_lb_dlg.deleteLater()
_lb_bad = [label_cli("apply", _lb_f, "--start", "1", "--folder", _lb_g, "--dry-run"),
           label_cli("apply", _lb_f, "--start", "1", "--folder", os.path.join(_lb_g, "Sub"), "--dry-run"),
           label_cli("apply", _lb_f, "--start", "1", "--folder", "")]
check("a folder that is really a file is refused in a dry run as well, and so is an empty folder name",
      all(code == 1 and got is None for code, got, _ in _lb_bad) and "not a folder" in _lb_bad[0][2] and "--folder" in _lb_bad[2][2]
      and sorted(os.listdir(_lbdir)) == _lb_before, str(_lb_bad))

_lb_real = _labels.label_file
def _lb_failing(src, dst, *a):
    open(dst, "wb").write(b"half")
    raise OSError("disk full")
_labels.label_file = _lb_failing
try:
    _lb_res = label_cli("apply", _lb_f, "--start", "1", "--in-place")
finally:
    _labels.label_file = _lb_real
check("a file that fails while it is being labelled leaves no temporary file behind",
      _lb_res[0] == 1 and "disk full" in _lb_res[2] and sorted(os.listdir(_lbdir)) == _lb_before, str(sorted(os.listdir(_lbdir))))

_lb_img = os.path.join(_lbdir, "photo.png")
fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 40), False).save(_lb_img)
_lb_bytes = open(_lb_img, "rb").read()
_lb_res = label_cli("apply", _lb_img, _lb_f, "--start", "1", "--in-place")
check("labelling an image in place keeps the image beside the labelled PDF, while a PDF is replaced",
      _lb_res[0] == 0 and open(_lb_img, "rb").read() == _lb_bytes and not os.path.exists(_lb_f)
      and {"Exhibit 1 - photo.pdf", "Exhibit 2 - One.pdf"} <= set(os.listdir(_lbdir)), f"{_lb_res} {os.listdir(_lbdir)}")

_lb_f = _lb_pdf("\u65e5\u672c.pdf")
_lb_out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
with contextlib.redirect_stdout(_lb_out):
    _lb_code = cli.main(["show", _lb_f])
_lb_out.flush()
check("the label command reports a file name outside the system's code page rather than failing on it",
      _lb_code == 0 and json.loads(_lb_out.buffer.getvalue().decode("utf-8"))["files"][0]["file"] == _lb_f)
if _lb_terms is None:
    dialogs.settings().remove("terms/accepted")
else:
    dialogs.settings().setValue("terms/accepted", _lb_terms)

# --- 0.6.3: labelling files in place puts everything back if a file can't be replaced --------------------------------
_ldir = os.path.join(OUT, "labels-063"); shutil.rmtree(_ldir, ignore_errors=True); os.makedirs(_ldir)
_lfiles = []
for _name in ("Alpha.pdf", "Bravo.pdf", "Charlie.pdf"):
    _d = fitz.open(); _d.new_page().insert_text((72, 100), _name); _d.save(os.path.join(_ldir, _name))
    _lfiles.append(os.path.join(_ldir, _name))
_before = {f: open(f, "rb").read() for f in _lfiles}
_LABEL_PARAMS = dict(_labels.DEFAULTS, designation="1")
_real_replace = os.replace
def _failing_replace(src, dst, *a, **k):
    if src.endswith(".kosmospdf-tmp") and "Exhibit 2" in os.path.basename(dst):
        raise PermissionError("in use by another program")
    return _real_replace(src, dst, *a, **k)
_ltargets = _labels.targets_for(_lfiles, "1")
_lerr = None
os.replace = _failing_replace
try:
    _labels.label_files(_lfiles, _ltargets, _LABEL_PARAMS, "Bottom right", 18.0, in_place=True)
except PermissionError as _exc:
    _lerr = _exc
finally:
    os.replace = _real_replace
check("labelling in place that fails part-way leaves every original as it was, and nothing else behind",
      _lerr is not None and sorted(os.listdir(_ldir)) == ["Alpha.pdf", "Bravo.pdf", "Charlie.pdf"]
      and all(open(f, "rb").read() == _before[f] for f in _lfiles), str(sorted(os.listdir(_ldir))))

# --- 0.6.3: handing files to the running copy, the icon cache, menu search -----------------------------------------
import threading  # noqa: E402
from PySide6.QtCore import QUrl  # noqa: E402
from PySide6.QtGui import QAction  # noqa: E402
from PySide6.QtWidgets import QWidget  # noqa: E402
from kosmospdf import theme as _ap_theme  # noqa: E402
from kosmospdf.menupanel import MenuPanel  # noqa: E402
_ap_was = (_app.SOCKET_PATH, _app.WINDOWS)


def _ap_wait(done):
    for _ in range(100):
        if done():
            break
        pump(20)


# Nothing here runs the event loop while the files are sent, as when the window is busy.
_app.SOCKET_PATH = os.path.join(OUT, "ap-063.sock")
_ap_got = []
_ap_server = _app.InstanceServer(lambda files, token: _ap_got.append((files, token, threading.current_thread())))
_ap_sent = [_app.send_to_running([f"/{n}.pdf"]) for n in range(40)]
_ap_long = ["/x/" + "é" * 100 + f"{n}.pdf" for n in range(600)]
_ap_sent.append(_app.send_to_running(_ap_long, "a-token"))
_ap_early = len(_ap_got)
_ap_wait(lambda: len(_ap_got) == 41)
check("a busy window still takes the files of many launches at once, in order, and of one with very many files",
      all(_ap_sent) and _ap_early == 0 and [g[0] for g in _ap_got] == [[f"/{n}.pdf"] for n in range(40)] + [_ap_long]
      and _ap_got[-1][1] == "a-token", f"sent {_ap_sent.count(True)}, received {len(_ap_got)}")
check("the files are opened in the main thread, whichever thread received them",
      all(g[2] is threading.main_thread() for g in _ap_got))
_ap_server.close()
check("once the app is quitting, a new launch is not told that its files were taken",
      _app.send_to_running(["/late.pdf"]) is False)

_app.WINDOWS = True                     # the way Windows does it (a port and a secret), which works here too
_app.SOCKET_PATH = os.path.join(OUT, "ap-063.json")
_ap_got.clear()
_ap_server = _app.InstanceServer(lambda files, token: _ap_got.append(files))
_ap_ok = _app.send_to_running(["/w.pdf"])
_ap_secret, _ap_server.secret = _ap_server.secret, "another"
_ap_stranger = _app.send_to_running(["/stranger.pdf"])
_ap_server.secret = _ap_secret
_ap_conn, _ = _app._connect()
with _ap_conn:
    _ap_conn.sendall(b"3")              # not a message at all: the server goes on listening
_ap_again = _app.send_to_running(["/w2.pdf"])
_ap_wait(lambda: len(_ap_got) == 2)
_ap_server.close()
check("on Windows, a launch gets its answer while the window is busy, and only with the right secret",
      _ap_ok and _ap_again and not _ap_stranger and _ap_got == [["/w.pdf"], ["/w2.pdf"]],
      f"{_ap_ok} {_ap_stranger} {_ap_again} {_ap_got}")
_app.SOCKET_PATH, _app.WINDOWS = _ap_was

_ap_win = window.MainWindow()
_ap_win.showMaximized(); pump()
_ap_win.showMinimized(); pump()
_ap_min = _ap_win.isMinimized()
_ap_win.last_used = max(x.last_used for x in window.WINDOWS) + 1
_app.open_from_another_launch([os.path.join(SAMPLES, "sample.pdf")]); pump()
check("a maximized window that was minimized comes back maximized when a file is handed to it",
      _ap_min and _ap_win.isMaximized() and not _ap_win.isMinimized() and _ap_win.tabs.count() == 1)
_ap_win.close(); pump()

_ap_cwd = os.getcwd()
_ap_dir = os.path.realpath(tempfile.mkdtemp(prefix="args", dir=OUT))
_ap_url = QUrl.fromLocalFile(os.path.join(_ap_dir, "Exhibit é 100%.pdf")).toString(QUrl.FullyEncoded)
os.chdir(_ap_dir)
open("-draft.pdf", "w").close()
_ap_files = _app.files_in(["--dev", "--new-instance", _ap_url, "-draft.pdf", "-missing.pdf", "plain.pdf"])
os.chdir(_ap_cwd)
check("a file:// address and a file whose name starts with - are opened; options are not taken for files",
      _ap_files == [os.path.join(_ap_dir, n) for n in ("Exhibit é 100%.pdf", "-draft.pdf", "plain.pdf")],
      f"{_ap_url} {_ap_files}")

_ap_cache = _ap_theme.CACHE_DIR
_ap_theme.CACHE_DIR = os.path.join(OUT, "ap-icons")
shutil.rmtree(_ap_theme.CACHE_DIR, ignore_errors=True)
_ap_icon = _ap_theme.icon_file("x", QColor("#123456"))
_ap_whole = open(_ap_icon, encoding="utf-8").read()
open(_ap_icon, "w").close()             # as a write cut short by a full disk or a crash left it
_ap_theme.icon_file("x", QColor("#123456"))
check("an icon left empty in the cache is written again, and no temporary file stays behind",
      "#123456" in _ap_whole and open(_ap_icon, encoding="utf-8").read() == _ap_whole
      and os.listdir(_ap_theme.CACHE_DIR) == [os.path.basename(_ap_icon)], str(os.listdir(_ap_theme.CACHE_DIR)))
_ap_theme.CACHE_DIR = os.path.join(_ap_icon, "icons")       # inside a file, so it can't be created
_ap_spare = _ap_theme.icon_file("x", QColor("#123456"))
_ap_theme.CACHE_DIR = _ap_cache
check("with a cache folder that can't be written, icons go to a temporary folder and the app still starts",
      open(_ap_spare, encoding="utf-8").read() == _ap_whole and not _ap_spare.startswith(_ap_icon), _ap_spare)

_ap_act = QAction("A&&B.pdf")
_ap_save = QAction("&Save")
_ap_host = QWidget()
_ap_panel = MenuPanel(lambda: ([_ap_save], [("Recent", [_ap_act])], []), _ap_host)
_ap_found = []
for _ap_text in ("a&b", "save", "a&&b"):
    _ap_panel.search.setText(_ap_text)
    _ap_found.append([r.label() for r in _ap_panel.rows if r.action is not None])
check("searching the menu for a&b finds a recent file shown as A&B.pdf",
      _ap_found == [["A&B.pdf"], ["Save"], []], str(_ap_found))

# --- 0.6.3: launches at the same moment ----------------------------------------------------------------------------
_real_socket_path = _app.SOCKET_PATH
_app.SOCKET_PATH = os.path.join(OUT, "launch-063.sock")
_first, _second = _app.LaunchLock(), _app.LaunchLock()
_got = (_first.acquire(), _second.acquire())
_first.release()
_after = _second.acquire()
_second.release()
_app.SOCKET_PATH = _real_socket_path
check("of two launches at the same moment, only one goes on to start the app; the other waits for it",
      _got == (True, False) and _after is True, str(_got))

# --- 0.6.3: the open items and the second pass of the review ---------------------------------------------------------
from kosmospdf import core as _core  # noqa: E402


def _spots(page):
    return [(c["c"], round(c["bbox"][0], 1)) for b in page.get_text("rawdict")["blocks"] for ln in b.get("lines", [])
            for sp in ln["spans"] for c in sp["chars"] if not c["c"].isspace()]


# MuPDF leaves the rest of a line one character to the left of where it was; it is put back.
_d = fitz.open(); _pg = _d.new_page()
_pg.insert_text((72, 100), "The witness SECRETNAME was sworn and SECRETNAME testified", fontsize=12, fontname="tiro")
_pg.insert_text((72, 120), "Another line stays exactly where it was", fontsize=12, fontname="tiro")
_was = [x for x in _spots(_pg)]
_marks = _pg.search_for("SECRETNAME")
_gone = {n for n, (c, x) in enumerate(_was) if any(m.x0 - 0.5 <= x < m.x1 - 0.5 for m in _marks) and n < 60}
_core.redact_page(_pg, _marks, "black")
_now = _spots(_pg)
_left = [x for n, x in enumerate(_was) if not ("".join(c for c, _ in _was[max(0, n - 9):n + 10]).find("SECRETNAME") >= 0
                                                 and any(m.x0 - 0.5 <= x[1] < m.x1 for m in _marks) and n < 48)]
check("after a word is redacted, the words after it on the line stand exactly where they did",
      len(_now) == len(_left) and all(a[0] == b[0] and abs(a[1] - b[1]) < 0.3 for a, b in zip(_left, _now))
      and "SECRETNAME" not in _pg.get_text(), f"{len(_now)} {len(_left)} {[(a, b) for a, b in zip(_left, _now) if abs(a[1] - b[1]) >= 0.3][:2]}")

# A file that opens without a password but restricts what may be done keeps its restrictions.
_own = os.path.join(OUT, "restricted-063.pdf")
_d = fitz.open(); _d.new_page().insert_text((72, 100), "restricted")
_d.save(_own, encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="boss", permissions=int(fitz.PDF_PERM_PRINT | fitz.PDF_PERM_ACCESSIBILITY))
_perm = fitz.open(_own).permissions
w.open_files([_own]); _ot = w.tab; pump()
_ot.pdoc.rotate([0], 90); w.save(_ot)
_e = fitz.open(_own)
check("a file with restrictions but no password to open it is saved with the same restrictions",
      not _e.needs_pass and _e.permissions == _perm and bool(_e.metadata.get("encryption")) and _e[0].rotation == 90, f"{_e.permissions} {_perm}")
w.close_tab(_ot)

# A redacted copy leaves out what the document carries beside its pages.
_d = fitz.open()
for _n in range(2): _d.new_page().insert_text((72, 100), f"Page {_n} names SECRETNAME")
_d.set_metadata({"title": "Doe v. Roe - SECRETNAME.docx", "author": "J. Doe"})
_d.set_toc([[1, "Deposition of SECRETNAME", 1]]); _d.embfile_add("original.txt", b"SECRETNAME unredacted")
_m = PdfDocument(fitz.open("pdf", _d.tobytes()), title="carried.pdf")
_core.mark_redaction(_m.doc[0], _m.doc[0].search_for("SECRETNAME")[0])
_cp = os.path.join(OUT, "carried-063.pdf"); _m.redacted_copy().save(_cp)
_e = fitz.open(_cp)
_raw = b"".join((_e.xref_stream(x) or b"") + _e.xref_object(x).encode() for x in range(1, _e.xref_length()) if x not in _e[1].get_contents())
check("a redacted copy leaves out the document's title and author, its bookmarks and its attached files",
      _core.carried(_e) == (False, 0, 0) and b"SECRETNAME" not in _raw and _core.carried(_m.doc) == (True, 1, 1), str(_core.carried(_e)))
_asked = []
_real_question = QMessageBox.question
QMessageBox.question = staticmethod(lambda *a, **k: (_asked.append(a[2]), QMessageBox.No)[1])
_ct = w.add_doc(_m); pump(); w.apply_redactions()
QMessageBox.question = _real_question
check("and the prompt says so before the copy is made", len(_asked) == 1 and "1 bookmark" in _asked[0] and "1 attached file" in _asked[0]
      and "properties" in _asked[0], _asked[0] if _asked else "")
_m.modified = False; w.close_tab(_ct)

# A file lent by the document portal (the Flatpak, outside the home folder): only its own name is written.
_lent_dir = os.path.join(OUT, "lent-063"); shutil.rmtree(_lent_dir, ignore_errors=True); os.makedirs(_lent_dir)
_lent = os.path.join(_lent_dir, "Contract")
_d = fitz.open(); _d.new_page().insert_text((72, 100), "lent"); _m = PdfDocument(fitz.open("pdf", _d.tobytes()), title="Contract.pdf")
_real_portal = _core.in_portal
_core.in_portal = window.in_portal = lambda path: os.path.dirname(os.path.realpath(path)) == os.path.realpath(_lent_dir)
_names = []
_real_replace2 = os.replace
os.replace = lambda src, dst, *a, **k: (_names.append(dst), _real_replace2(src, dst, *a, **k))[1]
_real_save_name = QFileDialog.getSaveFileName
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (_lent, ""))
_lt = w.add_doc(_m); pump(); _ok = w.save_as(_lt)
QFileDialog.getSaveFileName = _real_save_name
os.replace = _real_replace2
_core.in_portal = window.in_portal = _real_portal
check("a file lent by the document portal is saved under exactly the name lent, with nothing written beside it",
      _ok is True and os.listdir(_lent_dir) == ["Contract"] and fitz.open(_lent, filetype="pdf")[0].get_text().strip() == "lent"
      and not any(os.path.dirname(n) == _lent_dir for n in _names), f"{os.listdir(_lent_dir)} {_names}")
check("the portal's folder is told from an ordinary one", _core.in_portal("/run/user/1000/doc/1a2b3c/Contract.pdf")
      and _core.in_portal("/run/flatpak/doc/1a2b3c/Contract.pdf")
      and not _core.in_portal(os.path.join(OUT, "x.pdf")))
w.close_tab(_lt)

# --- the page view
_pv = os.path.join(OUT, "view-063.pdf")
_d = fitz.open(); _pg = _d.new_page(width=1600, height=800)
for _n in range(3): _pg.insert_text((72, 100 + _n * 13.8), f"Highlight line {_n} of three", fontsize=12)
_pg.insert_text((1400, 400), "FARRIGHT", fontsize=12)
_sq = _pg.add_rect_annot(fitz.Rect(300, 300, 400, 350)); _sq.set_border(width=4); _sq.update(); _sqx = _sq.xref
_d.new_page(width=1600, height=800)
_d.save(_pv)
w.open_files([_pv]); _vt = w.tab; _vv = _vt.view; pump()
for _n in range(3):
    _vv.add_highlight(0, [_vv.pdoc.doc[0].search_for(f"Highlight line {_n} of three")[0]])
_vv.erase_highlights(0, [_vv.pdoc.doc[0].search_for("Highlight line 1 of three")[0]])
check("erasing the highlight on one line leaves the highlights on the lines above and below",
      len(list(_vv.pdoc.doc[0].annots(types=[fitz.PDF_ANNOT_HIGHLIGHT]))) == 2)
_vv.set_zoom(3.0); pump()
_vv.find("FARRIGHT"); _vv.find_more(5); _vv.find_step(1); pump()
_at, _bar = _vv.to_canvas(*_vv.find_hits[0][:1], _vv.find_hits[0][1][0]), _vv.horizontalScrollBar()
check("Find scrolls sideways to a match that is off to the right of a wide page",
      _bar.value() <= _at.left() and _at.right() <= _bar.value() + _vv.viewport().width(), f"{_at} {_bar.value()}")
_vv.set_zoom(1.0); pump()
def _rect_of(xref):
    page = _vv.pdoc.doc[0]             # (an annotation lives only as long as its page object)
    return fitz.Rect(annot_of(page, xref).rect)


_size = lambda: [round(v) for v in _rect_of(_sqx)]
_s0 = _size()
for _n in range(4):
    _vv.sel_annot = (0, _sqx); _vv.move_annot(0, QPointF(10, 10))
_s1 = _size()
check("a bordered box from another program keeps its size however often it is moved",
      (_s1[2] - _s1[0], _s1[3] - _s1[1]) == (_s0[2] - _s0[0], _s0[3] - _s0[1]) and _s1[0] - _s0[0] == 40 and _s1[1] - _s0[1] == 40, f"{_s0} {_s1}")
_vv.sel_annot = (0, _sqx); _vv.move_annot(0, QPointF(0, 5000))
check("an annotation dragged past the edge of its page stays on the page", _size()[3] <= 800 and _size()[1] > 600, str(_size()))
_core.mark_redaction(_vv.pdoc.doc[0], fitz.Rect(500, 300, 600, 330)); _vv.pdoc.edited([0])
_rx = next(_vv.pdoc.doc[0].annots(types=[fitz.PDF_ANNOT_REDACT])).xref
_vt.pdoc.set_modified(False); _vv.sel_annot = (0, _rx); _vv.move_annot(0, QPointF(0, 50))
check("a redaction mark can be moved, and the move counts as a change",
      _vt.pdoc.modified and round(_rect_of(_rx).y0) == 350)
_vv.start_typewriter(0, fitz.Point(100, 500)); _vv.editor.setPlainText("“Smart” — quote’s • end")
_ed = _vv.editor; _x0 = _ed.anchor.x() - _vv.page_rects[0].left()
_vv.set_zoom(2.0); pump()
check("a note being typed stays on its spot of the page when the zoom changes",
      _vv.editor is _ed and abs((_ed.anchor.x() - _vv.page_rects[0].left()) - 2 * _x0) < 2 and abs(_ed.font_px - 2 * _vv.font_size) < 0.01)
_vv.finish_editing(); _vv.set_zoom(1.0); pump()
_pg0 = _vv.pdoc.doc[0]
_note = next(a for a in _pg0.annots(types=[fitz.PDF_ANNOT_FREE_TEXT]))
check("a note with curly quotes, a dash and a bullet gets a box wide enough for all of it",
      _note.rect.width >= fitz.Font("helv").text_length("“Smart” — quote’s • end", _vv.font_size), str(_note.rect.width))
_vv.go_to_page(1); pump(); _vt.pdoc.delete_pages([1]); pump()
check("deleting the last page while it is the current one leaves the current page on the document", _vv.current_page == 0)
_before = (_vt.pdoc.modified, len(_vt.pdoc._undo)); _vt.pdoc.modified = False; _vt.pdoc.delete_pages([])
check("deleting no pages is not a change", _vt.pdoc.modified is False and len(_vt.pdoc._undo) == _before[1])
_vv.finish_editing(); _vt.pdoc.modified = False
w.close_tab(_vt)

# --- the window
_amp = os.path.join(OUT, "Smith&Jones-063.pdf"); _d = fitz.open(); _d.new_page(); _d.save(_amp)
w.open_files([_amp]); _at2 = w.tab; pump()
check("an ampersand in a file's name shows in its tab", w.tabs.tabText(w.tabs.indexOf(_at2)) == "Smith&&Jones-063.pdf")
w.close_tab(_at2)
_zero = os.path.join(OUT, "zero-063.pdf")
with open(_zero, "wb") as _f:
    _f.write(b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
             b"trailer<</Root 1 0 R/Size 3>>\n%%EOF\n")
_warned = []
_real_warning = QMessageBox.warning
QMessageBox.warning = staticmethod(lambda *a, **k: _warned.append(a[2]))
_count = w.tabs.count(); w.open_files([_zero]); pump()
check("a PDF with no pages is refused with a message, not opened", w.tabs.count() == _count and len(_warned) == 1, str(_warned))
# OCR that can't be started ends with a message; the dialog doesn't stay up for good.
_warned.clear()
_path, os.environ["PATH"] = os.environ.get("PATH", ""), ""
_job = window.ExternalJob(w, t, [], "OCR"); w.jobs.add(_job)
os.environ["PATH"] = _path
_until = time.monotonic() + 10
while not _job.over and time.monotonic() < _until:
    app.processEvents(); time.sleep(0.01)
check("if the OCR program can't be started, the job ends and says so",
      _job.over and _job not in w.jobs and not _job.dlg.isVisible() and len(_warned) == 1 and "could not be started" in _warned[0]
      and not os.path.exists(_job.tmp.name), str(_warned))
QMessageBox.warning = _real_warning
# Cancel while quitting leaves every tab open, the ones already answered for too.
_w2 = window.MainWindow(); window.WINDOWS.append(_w2) if _w2 not in window.WINDOWS else None
for _n in range(2):
    _d = fitz.open(); _d.new_page(); _w2.add_doc(PdfDocument(fitz.open("pdf", _d.tobytes()), title=f"quit {_n}.pdf")).pdoc.set_modified(True)
_answers = [QMessageBox.Discard, QMessageBox.Cancel]
QMessageBox.question = staticmethod(lambda *a, **k: _answers.pop(0))
_w2.close(); pump()
QMessageBox.question = _real_question
check("Cancel part-way through quitting leaves every tab open, the earlier ones too",
      _w2.tabs.count() == 2 and all(tb.pdoc.modified and not tb.pdoc.doc.is_closed for tb in _w2.doc_tabs()) and not _answers)
for _tb in _w2.doc_tabs(): _tb.pdoc.modified = False
_w2.close(); pump()
# A WebP picture, which MuPDF can't read itself.
from PySide6.QtGui import QImageWriter as _QIW  # noqa: E402
if b"webp" in [bytes(f) for f in _QIW.supportedImageFormats()]:
    _webp = os.path.join(OUT, "picture-063.webp"); _im = QImage(300, 200, QImage.Format_RGB32); _im.fill(0x2060c0); _im.save(_webp)
    check("a WebP picture opens as a page", _core.image_to_pdf(_webp, "Letter").page_count == 1)

# --- 0.6.3: the small items left from the review -------------------------------------------------------------------------
import struct as _struct, zlib as _zlib  # noqa: E402,E401
from kosmospdf.labels import exhibit_name as _exname, next_designation as _nextd  # noqa: E402
from kosmospdf import pageview as _pv  # noqa: E402

# Undoing back to what is in the file is not a change to save.
_up = os.path.join(OUT, "undo-saved-063.pdf")
_d = fitz.open(); _d.new_page(); _d.new_page(); _d.save(_up); _d.close()
w.open_files([_up]); _ut = w.tab; pump()
_ut.pdoc.rotate([0], 90); w.save(_ut)
_ut.pdoc.rotate([1], 90); _m1 = _ut.pdoc.modified
_ut.pdoc.undo(); _m2 = _ut.pdoc.modified
_ut.pdoc.undo(); _m3 = _ut.pdoc.modified
_ut.pdoc.redo(); _m4 = _ut.pdoc.modified
_ut.pdoc.redo(); _m5 = _ut.pdoc.modified
_ut.pdoc.undo()
_pg0 = _ut.pdoc.doc[0]; _pg0.add_highlight_annot(fitz.Rect(10, 10, 50, 20)); _ut.pdoc.edited([0])    # a change with no undo step
_m6 = _ut.pdoc.modified
_ut.pdoc.rotate([1], 90); _ut.pdoc.undo(); _m7 = _ut.pdoc.modified
check("undoing back to the saved state leaves nothing to save; any other state does",
      (_m1, _m2, _m3, _m4, _m5, _m6, _m7) == (True, False, True, False, True, True, True), str((_m1, _m2, _m3, _m4, _m5, _m6, _m7)))
_ut.pdoc.set_modified(False); w.close_tab(_ut)

check("a designation keeps each letter's case when it moves on", (_nextd("Aa"), _nextd("AZ"), _nextd("z"), _nextd("Z"), _nextd("12-a")) == ("Ab", "BA", "aa", "AA", "12-b"),
      str((_nextd("Aa"), _nextd("AZ"), _nextd("z"), _nextd("Z"), _nextd("12-a"))))
check("a file named only by its number is renamed, not given two prefixes",
      (_exname("/x/Exhibit 3.pdf", "1"), _exname("/x/Exhibit A.pdf", "2"), _exname("/x/Exhibit Map.pdf", "1"),
       _exname("/x/Exhibit 3 - Deed.pdf", "1"), _exname("/x/Exhibit 2024-01-05.pdf", "1"), _exname("/x/exhibit p-1.pdf", "P-2", carried="P-1"))
      == ("Exhibit 1.pdf", "Exhibit 2.pdf", "Exhibit 1 - Exhibit Map.pdf", "Exhibit 1 - Deed.pdf", "Exhibit 1 - Exhibit 2024-01-05.pdf", "Exhibit P-2.pdf"),
      str((_exname("/x/Exhibit 3.pdf", "1"), _exname("/x/Exhibit A.pdf", "2"), _exname("/x/Exhibit Map.pdf", "1"), _exname("/x/Exhibit 2024-01-05.pdf", "1"), _exname("/x/exhibit p-1.pdf", "P-2", carried="P-1"))))

# A PNG that says it lies on its side (eXIf) is turned upright.
_im = QImage(300, 200, QImage.Format_RGB32); _im.fill(0xffffff)
for _x in range(40):
    for _y in range(40):
        _im.setPixel(_x, _y, 0xff0000)            # red at the picture's stored top left
_plain = os.path.join(OUT, "plain-063.png"); _im.save(_plain)
_raw = open(_plain, "rb").read()
_exif = b"II*\x00\x08\x00\x00\x00" + _struct.pack("<H", 1) + _struct.pack("<HHIHH", 0x0112, 3, 1, 6, 0) + b"\x00\x00\x00\x00"
_chunk = _struct.pack(">I", len(_exif)) + b"eXIf" + _exif + _struct.pack(">I", _zlib.crc32(b"eXIf" + _exif))
_side = os.path.join(OUT, "sideways-063.png"); open(_side, "wb").write(_raw[:33] + _chunk + _raw[33:])
_sd = _core.image_to_pdf(_side, "Image"); _pl = _core.image_to_pdf(_plain, "Image")
_px = _sd[0].get_pixmap()
check("a PNG marked as lying on its side is turned upright", _pl[0].rect.width > _pl[0].rect.height and _sd[0].rect.height > _sd[0].rect.width
      and _px.pixel(_px.width - 10, 10)[:3] == (255, 0, 0) and _px.pixel(10, 10)[:3] == (255, 255, 255),
      f"{_sd[0].rect} {_px.pixel(_px.width - 10, 10)}")

# Text on a page stored on its side: a point just before a line's start is that line.
_d = fitz.open(); _pg = _d.new_page(); _pg.set_rotation(90)
_pg.insert_text(fitz.Point(100, 300) * _pg.derotation_matrix, "First line of words", fontsize=12, rotate=90)
_pg.insert_text(fitz.Point(100, 318) * _pg.derotation_matrix, "Second line of rather more words", fontsize=12, rotate=90)
_ch = _pv.page_chars(_pg)
_first = [n for n, c in enumerate(_ch) if c[2] == _ch[0][2]]
_c0 = (_ch[0][0] * _pg.rotation_matrix)
_before = fitz.Point(_c0.x0 - 14, (_c0.y0 + _c0.y1) / 2) * _pg.derotation_matrix
_cl = (_ch[_first[-1]][0] * _pg.rotation_matrix)
_past = fitz.Point(_cl.x1 + 60, (_cl.y0 + _cl.y1) / 2) * _pg.derotation_matrix
check("on a page stored on its side, just before a line's start is its first character, and past its end its last",
      (_ch[0][0] * _pg.rotation_matrix).width < 20 and _pv.nearest_char(_ch, _before, max_dist=30) == 0
      and _pv.nearest_char(_ch, _past) == _first[-1], f"{_pv.nearest_char(_ch, _before, max_dist=30)} {_pv.nearest_char(_ch, _past)} {_first[-1]}")

# A note made in another program keeps its look when its words are changed.
_np = os.path.join(OUT, "foreign-note-063.pdf")
_d = fitz.open(); _pg = _d.new_page()
_pg.add_freetext_annot(fitz.Rect(72, 72, 192, 130), "A red note that wraps inside its narrow box", fontsize=11, fontname="tiro",
                       text_color=(1, 0, 0), fill_color=(1, 1, 0.8))
_pg.add_freetext_annot(fitz.Rect(72, 300, 72 + fitz.get_text_length("Plain one", "helv", 12) + 12, 321), "Plain one", fontsize=12, fontname="helv", text_color=(0, 0, 0))
_d.save(_np); _d.close()
w.open_files([_np]); _nt = w.tab; _nv = _nt.view; pump()


def _notes063():
    _p = _nt.pdoc.doc[0]
    return [(a.xref, a.info.get("content"), fitz.Rect(a.rect), _nt.pdoc.doc.xref_get_key(a.xref, "DA")[1]) for a in _p.annots()]


_x0, _, _r0, _ = _notes063()[0]
_p = _nt.pdoc.doc[0]; _nv.edit_freetext(0, _core.annot_of(_p, _x0)); pump()
_nv.editor.setPlainText("A red note that wraps inside its narrow box, and now runs on for a good deal longer than it did"); _nv.editor.commit(); pump()
_n1 = _notes063()
_x1, _, _r1, _ = _n1[1]
_p = _nt.pdoc.doc[0]; _nv.edit_freetext(0, _core.annot_of(_p, _x1)); pump()
_nv.editor.setPlainText("Plain one, made longer"); _nv.editor.commit(); pump()
_n2 = _notes063()
_plain2 = [n for n in _n2 if n[1] == "Plain one, made longer"]
check("changing the words of another program's note keeps its font, colour and width, and gives it room",
      _n1[0][0] == _x0 and "longer than it did" in _n1[0][1] and "TiRo" in _n1[0][3] and _n1[0][3].startswith("1 0 0 rg")
      and abs(_n1[0][2].width - _r0.width) < 0.5 and _n1[0][2].height > _r0.height and _nt.pdoc.modified, str(_n1[0]))
check("one of the app's own notes is still fitted to its words", len(_plain2) == 1 and _plain2[0][2].width > _r1.width + 30, str(_n2))
_nt.pdoc.set_modified(False); w.close_tab(_nt)

# A digitally signed file: saving says what happens to the signature, once.
_sp = os.path.join(OUT, "signed-063.pdf")
_d = fitz.open(); _d.new_page()
_d.xref_set_key(_d.pdf_catalog(), "AcroForm", "<</Fields[]/SigFlags 3>>"); _d.save(_sp); _d.close()
_before_bytes = open(_sp, "rb").read()
w.open_files([_sp]); _sg = w.tab; pump()
_sg.pdoc.rotate([0], 90)
_asked = []
_real_question = QMessageBox.question
QMessageBox.question = staticmethod(lambda *a, **k: (_asked.append(a[2]), QMessageBox.No)[1])
_no = w.save(_sg)
_kept = open(_sp, "rb").read() == _before_bytes
QMessageBox.question = staticmethod(lambda *a, **k: (_asked.append(a[2]), QMessageBox.Yes)[1])
w.save(_sg); _sg.pdoc.rotate([0], 90); w.save(_sg)
QMessageBox.question = _real_question
check("saving a digitally signed file says the signature will stop being valid, and No leaves the file alone",
      _kept and len(_asked) == 2 and all("digitally signed" in q and "replaces the signed original" in q for q in _asked)
      and fitz.open(_sp)[0].rotation == 180 and not _core.is_signed(t.pdoc.doc), f"{_kept} {_asked}")
w.close_tab(_sg)

# Pages dropped beside a page in the main view go after that page, not to the end.
w.tabs.setCurrentWidget(t); pump()
_got = []
v.pages_dropped.connect(lambda data, at: _got.append(at))
v.set_zoom(0.3); v.verticalScrollBar().setValue(0); pump()
_r = v.page_rects[0]
_at = v.mapFrom(v.canvas, QPoint(_r.right() + _pv.MARGIN + 30, _r.center().y()))
_n063 = t.pdoc.page_count
_mime063 = pages_mime(t.pdoc, [0])
_beside063 = v.page_at(v.canvas.mapFrom(v, _at), slack=_pv.MARGIN) is None
_ev063 = QDropEvent(QPointF(_at), Qt.CopyAction, _mime063, Qt.LeftButton, Qt.NoModifier)
v.dropEvent(_ev063)
pump()
check("pages dropped beside the first page go after it, not to the end",
      _got == [1] and _n063 > 2 and _beside063, f"{_got} {_n063} {t.pdoc.page_count} {_beside063}")
t.pdoc.undo(); pump()

w.tabs.setCurrentWidget(t)
pump(200)
w.grab().save(os.path.join(OUT, "04-final.png"))

# --- pages are drawn by helper processes, so scrolling never waits for one ----------------------------------------
# (see kosmospdf.renderer). With KOSMOSPDF_RENDER_WORKERS=0 there are none, and nothing to check.
_svc, _v = renderer.service(), t.view
if renderer.WORKERS:
    _drawn = []
    _done = _v.render_done
    _v.render_done = lambda token, image: (_drawn.append((token[0], image is not None)), _done(token, image))
    _v.go_to_page(0); pump()
    _v._cache.clear(); _v._newest.clear()
    _k = _v._render_key(0)
    _state = _svc.state(_v.pdoc, _k[0])
    _v.canvas.repaint()
    _standin = _v.picture(0)
    pump()
    _theirs = _v._cache[_k].toImage() if _k in _v._cache else None
    _v._cache.clear()
    _ours = _v.render(0).toImage()
    check("a page not yet drawn is painted blank and handed to a helper, without drawing it in the window's process",
          _state == "ready" and _standin == (None, False) and (_k, True) in _drawn, f"{_state} {_standin} {_drawn[:3]}")
    check("the helper's page is the same, pixel for pixel, as one drawn in the window's process",
          _theirs is not None and _theirs.size() == _ours.size()
          and _theirs.convertToFormat(_ours.format()) == _ours)
    _ahead = [i for i in range(_v.pdoc.page_count) if _v._render_key(i) in _v._cache or (_v._render_key(i), True) in _drawn]
    check("the pages after the ones in view are drawn in readiness",
          len(_ahead) > len(_v._visible_pages()) or len(_ahead) == _v.pdoc.page_count, f"{_ahead} {_v._visible_pages()}")
    _v.set_zoom(_v.zoom * 1.5)
    _pm, _sharp = _v.picture(0)
    check("after zooming, the page as it was stands in until it is drawn at the new size",
          not _sharp and _pm is not None and _pm.width() < _v.page_rects[0].width() * _v.devicePixelRatioF())
    pump()
    check("and is then sharp", _v.picture(0)[1] and _v._render_key(0) in _v._cache)
    # An edited page is drawn here, at once: the helpers' copy of it is out of date.
    _was = len(_drawn)
    _v.pdoc.checkpoint()
    _v.pdoc.doc[0].add_highlight_annot(fitz.Rect(72, 72, 200, 90))
    _v.pdoc.edited([0])
    _k = _v._render_key(0)
    _pm, _sharp = _v.picture(0)
    check("an edited page is drawn in the window's process at once, never from the helpers' older copy",
          _sharp and _svc.state(_v.pdoc, _k[0]) == "no" and _k in _v._cache and len(_drawn) == _was)
    _v.pdoc.undo(); pump()
    _k = _v._render_key(0)
    check("after an undo the helpers are sent the document as it now is", _svc.state(_v.pdoc, _k[0]) == "ready")
    _th = t.thumbs
    check("and every thumbnail has been drawn", not _th._queue and all(_th.pdoc.key(i) in _th._cache
                                                                             for i in range(_th.pdoc.page_count)))
    # A page a helper can't draw is not asked for again: it is drawn here.
    _st8 = _svc.docs[_v.pdoc.uid]
    _k8 = _v._render_key(1)
    _st8.failed.add(_k8[0])
    check("a page a helper has failed on is drawn in the window's process from then on",
          _svc.state(_v.pdoc, _k8[0]) == "no" and _v.picture(1)[1])
    _st8.failed.clear()
    # A very large picture is capped, and drawn stretched to the page's size.
    _zoom = _v.zoom
    _v.set_zoom(8.0)
    _w8, _h8 = _v.page_size(0)
    _cap = pageview.MAX_PIXELS
    pageview.MAX_PIXELS = 4_000_000
    _pm8 = _v.render(0)
    pageview.MAX_PIXELS = _cap
    check("a page too large to draw at its zoom is drawn smaller and stretched to fit",
          _pm8.width() * _pm8.height() <= 4_100_000
          and abs(_pm8.width() / _pm8.devicePixelRatio() - _v.page_rects[0].width()) <= 4,
          f"{_pm8.width()}x{_pm8.height()} ratio {_pm8.devicePixelRatio()} zoom {_v.zoom} for {_v.page_rects[0].width()}")
    _v._cache.clear(); _v._newest.clear()
    _v.set_zoom(_zoom); pump()
    # Many small pages in view at once all stay in the cache.
    _small = fitz.open()
    for _n in range(80): _small.new_page(width=200, height=60).insert_text((10, 30), f"slip {_n}")
    _spath = os.path.join(OUT, "slips-063.pdf"); _small.save(_spath)
    w.open_files([_spath]); _slt = w.tab; pump()
    _slt.view.set_zoom(0.25); pump()
    _seen = _slt.view._visible_pages()
    check("with more pages in view than the cache used to hold, every one of them is kept and none is drawn over and over",
          len(_seen) > 24 and all(_slt.view._render_key(i) in _slt.view._cache for i in _seen) and not _svc.busy(), str(len(_seen)))
    # Closing a tab while its thumbnails are being drawn doesn't stall the others.
    _slt.thumbs._cache.clear(); _slt.thumbs.rebuild()
    app.processEvents()
    _slt.pdoc.modified = False
    w.close_tab(_slt)
    w.tabs.setCurrentWidget(t)
    _v._cache.clear(); _v._newest.clear(); _v.canvas.repaint(); pump()
    check("closing a tab while its thumbnails are being drawn leaves the next tab's pages drawing as usual",
          _v._render_key(_v._visible_pages()[0]) in _v._cache and _slt.pdoc.uid not in _svc.docs and not _svc.busy())
    # A helper stuck on one page is replaced, and that page is shown as a stand-in from then on, never drawn here.
    if sys.platform != "win32":
        import signal as _signal
        _v._cache.clear(); _v._newest.clear(); _v.canvas.repaint()
        _until = time.monotonic() + 5
        while not any(x.job for x in _svc.workers) and time.monotonic() < _until:
            _v._cache.clear(); _v._newest.clear(); _v.canvas.repaint(); app.processEvents()
        _stuck = [x for x in _svc.workers if x.job]
        for _x in _stuck: os.kill(_x.proc.pid, _signal.SIGSTOP)
        # The page each is ended over is its last: an answer already on its way when it was stopped
        # is still taken, and the helper is then given another page, which is the one it sticks on.
        _last = {}
        _hang, renderer.HANG = renderer.HANG, 0.5
        _svc._watchdog.setInterval(100)
        _until = time.monotonic() + 15
        while time.monotonic() < _until and not (all(x.gone for x in _stuck) and len(_svc._alive()) >= len(_stuck)
                                                 and all(x.connected for x in _svc._alive())):
            _last.update({id(x): x.job[4] for x in _stuck if x.job and not x.gone})
            app.processEvents(); time.sleep(0.01)
        _keys = list(_last.values())
        renderer.HANG = _hang; _svc._watchdog.setInterval(2000)
        pump()
        check("a helper stuck on a page is ended and replaced, and that page is never drawn in the window's process",
              bool(_stuck) and all(x.gone and x.proc.poll() is not None for x in _stuck) and len(_svc._alive()) >= 1
              and all(_svc.given_up(_v.pdoc, k) and _svc.state(_v.pdoc, k) == "ready" for k in _keys)
              and _v.picture(_v._visible_pages()[0])[1],
              f"{len(_stuck)} stuck, {len(_svc._alive())} alive")
    # Without the helpers (they couldn't start, or died), everything is drawn as before.
    _svc.docs[_v.pdoc.uid].stuck.clear()
    _svc.shutdown(); pump()
    _v._cache.clear(); _v._newest.clear()
    _v.canvas.repaint()
    check("with the helpers gone, pages are drawn in the window's process",
          _svc.state(_v.pdoc, _k[0]) == "no" and _v.picture(0)[1] and _k in _v._cache and not _svc.busy())
    _v.render_done = _done
# --- bug hunt fixes: startup and updates ---
import io as _io, json as _json, subprocess as _subprocess  # noqa: E401,E402
from kosmospdf import app as _bh_app, updates as _bh_up  # noqa: E402

# A whole launch, in a process of its own with its own settings and socket. While the terms of use
# are up it hands itself a file as a second launch would, then agrees or quits; once the first
# files are open it hands itself another.
_BH_LAUNCH = """
import json, os, sys
from kosmospdf import app, dialogs, window
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
how, folder = sys.argv[1:3]
sys.argv = ["kosmospdf"] + sys.argv[3:]
app.SOCKET_PATH = os.path.join(folder, "s.sock")
os.environ["KOSMOSPDF_SETTINGS_DIR"] = folder
out = {"windows": 0}
real_exec, real_open = dialogs.TermsDialog.exec, window.MainWindow.open_files

def at_terms(dlg):
    out["sent"] = app.send_to_running([os.path.join(folder, "second.pdf")])
    lock = app.LaunchLock(); out["unlocked"] = lock.acquire(); lock.release()
    dlg.agree.setChecked(True)
    QTimer.singleShot(200, (dlg.ok if how == "agree" else dlg.quit).click)

def ask(dlg):
    QTimer.singleShot(0, lambda: at_terms(dlg))
    return real_exec(dlg)

def opened(win, files):
    real_open(win, files)
    if "later" not in out and how == "agree":
        out["later"] = app.send_to_running([os.path.join(folder, "third.pdf")])
        QTimer.singleShot(1500, QApplication.quit)
    elif how == "accepted":
        QTimer.singleShot(0, QApplication.quit)
    out["windows"] = len(window.WINDOWS)
    out["tabs"] = [os.path.basename(t.pdoc.path) for w in window.WINDOWS for t in w.doc_tabs()]

dialogs.TermsDialog.exec, window.MainWindow.open_files = ask, opened
if how == "accepted":
    dialogs.terms_accepted = lambda *a: True
out["code"] = app.main()
out["after"] = app.send_to_running(["/late.pdf"])
print("RESULT " + json.dumps(out), flush=True)
os._exit(0)
"""


def _bh_launch(how, name):
    folder = tempfile.mkdtemp(prefix="kosmospdf-test-launch-")        # (not in OUT: a socket's path must be short)
    for n in (name, "second.pdf", "third.pdf"):
        shutil.copy(os.path.join(SAMPLES, "sample.pdf"), os.path.join(folder, n))
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", CUPS_SERVER="/nonexistent/cups.sock", XDG_RUNTIME_DIR=folder,
               PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(_bh_app.__file__))))
    try:
        run = _subprocess.run([sys.executable, "-c", _BH_LAUNCH, how, folder, os.path.join(folder, name)], env=env,
                              cwd=folder, capture_output=True, timeout=60)
    except _subprocess.TimeoutExpired:
        return {}, "timed out"
    line = next((x for x in run.stdout.decode(errors="replace").splitlines() if x.startswith("RESULT ")), "RESULT {}")
    return _json.loads(line[7:]), f"exit {run.returncode} {line} {run.stderr.decode(errors='replace')[-300:]}"


if sys.platform != "win32":
    _bh_name = os.fsdecode(b"caf\xe9.pdf")
    _bh_out, _bh_detail = _bh_launch("accepted", _bh_name)
    check("a first launch with a file whose name isn't valid UTF-8 opens it", _bh_out.get("tabs") == [_bh_name], ascii(_bh_detail))
    check("Qt still gets its own options", _bh_app.qt_args(["k", "-platform", "offscreen", _bh_name, "é.pdf"])
          == ["k", "-platform", "offscreen", "é.pdf"])
    _bh_out, _bh_detail = _bh_launch("agree", "first.pdf")
    check("a file handed over while the terms of use are up is taken at once, and opens with the first when they are agreed to",
          _bh_out.get("sent") and _bh_out.get("unlocked") and _bh_out.get("tabs") == ["first.pdf", "second.pdf", "third.pdf"]
          and _bh_out["windows"] == 1, _bh_detail)
    _bh_out, _bh_detail = _bh_launch("quit", "first.pdf")
    check("if the terms are declined nothing opens, and later launches aren't told that their files were taken",
          _bh_out.get("sent") and _bh_out.get("code") == 0 and _bh_out["windows"] == 0 and _bh_out.get("after") is False, _bh_detail)

# What Flatpak's "done" means, and where the latest version is looked up.
_bh_was = _bh_up.superseded, _bh_up.urllib.request.urlopen, sys.platform
_bh_said, _bh_asked = [], []
try:
    _bh_job = _bh_up.FlatpakUpdate()
    _bh_job.done.connect(lambda outcome, detail: _bh_said.append(outcome))
    for _bh_new in (False, True):
        _bh_up.superseded = lambda: _bh_new
        _bh_job._progress({"status": _bh_up.DONE})
    check("when Flatpak updated only the runtime, the app isn't said to be updated", _bh_said == ["current", "updated"], str(_bh_said))

    def _bh_open(request, timeout=None):
        _bh_asked.append(request.full_url)
        return _io.BytesIO(b'{"tag_name": "v0.5.4"}' if "github" in request.full_url
                           else b'{"app": "law.kosmos.KosmosPDF", "version": "0.6.4", "date": "2026-12-22"}')
    _bh_up.urllib.request.urlopen = _bh_open
    sys.platform = "linux"
    _bh_found = [_bh_up.latest_release()]
    sys.platform = "win32"
    _bh_found.append(_bh_up.latest_release())
    check("installed from source, the latest version is the one published for the Flatpak; on Windows, GitHub's",
          _bh_found == ["0.6.4", "0.5.4"] and _bh_asked == [_bh_up.LATEST, _bh_up.RELEASE_API], f"{_bh_found} {_bh_asked}")
finally:
    _bh_up.superseded, _bh_up.urllib.request.urlopen, sys.platform = _bh_was

# The day's unasked request is used up only by an answer.
_bh_was = _bh_up.FLATPAK_ID, _bh_up.FlatpakUpdate, _bh_up.QDBusMessage
_bh_up.FLATPAK_ID, _bh_up.FlatpakUpdate, _bh_up.QDBusMessage = "law.kosmos.KosmosPDF", FakeFlatpak, _bh_up.QDBusMessage or object
try:
    _bh_quiet = _bh_up.QuietUpdate(app); _bh_quiet.timer.stop()
    _bh_due = {}
    for _bh_how in ("cut short", "failed", "denied", "current"):
        _settings().remove(_bh_up.LAST_QUIET)
        _bh_quiet.look()
        if _bh_how != "cut short":
            _bh_quiet.worker.done.emit(_bh_how, "")
        _bh_quiet.worker = None
        _bh_t = time.time()
        _bh_due[_bh_how] = [_bh_up.quiet_due(_bh_t + _h * 3600) for _h in (0, 1, 4, 23, 25)]
    _bh_soon, _bh_day = [False, False, True, True, True], [False, False, False, False, True]
    check("an update request that failed or was cut short is made again in a few hours, not at every launch; an answered one the next day",
          _bh_due == {"cut short": _bh_soon, "failed": _bh_soon, "denied": _bh_day, "current": _bh_day}, str(_bh_due))
finally:
    _settings().remove(_bh_up.LAST_QUIET)
    _bh_quiet.deleteLater()
    _bh_up.FLATPAK_ID, _bh_up.FlatpakUpdate, _bh_up.QDBusMessage = _bh_was
# --- bug hunt fixes: window ---
from PySide6.QtCore import QMimeData  # noqa: E402
_wf = os.path.join(OUT, "window-fixes"); os.makedirs(_wf, exist_ok=True)
_wf_real = QMessageBox.question, QMessageBox.warning, QMessageBox.information, QMessageBox.exec
_wf_said = []
QMessageBox.warning = staticmethod(lambda *a, **k: _wf_said.append(a[2]))
QMessageBox.information = staticmethod(lambda *a, **k: _wf_said.append(a[2]))


def _wf_pdf(name, pages=3, kid=None):
    """A PDF whose pages say "page 1 of <name>" and so on; kid: what stands in the list of pages for the second."""
    d = fitz.open()
    for k in range(pages):
        d.new_page().insert_text((72, 100), f"page {k + 1} of {name}")
    if kid:
        root = int(d.xref_get_key(d.pdf_catalog(), "Pages")[1].split()[0])
        d.xref_set_key(root, "Kids", d.xref_get_key(root, "Kids")[1].replace(f"{d.page_xref(1)} 0 R", kid))
    path = os.path.join(_wf, name); d.save(path); d.close()
    return path


def _wf_window(*files):
    win = window.MainWindow(); win.show(); win.open_files(list(files)); pump()
    return win


def _wf_done(*wins):
    for win in wins:
        for tab in win.doc_tabs():
            tab.pdoc.modified = False
        win.close()
    pump()


def _wf_raise(*a, **k):
    raise RuntimeError("a damaged page")


_wf_a, _wf_b, _wf_c = _wf_pdf("a.pdf"), _wf_pdf("b.pdf"), _wf_pdf("c.pdf")

# An error while saving on the way out.
_wf_win = _wf_window(_wf_a); _wf_t = _wf_win.tab
_wf_t.rotate(90)
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Save)
_wf_t.pdoc.redaction_count = _wf_raise
_wf_closed = _wf_win.close(); pump()
check("a window whose document can't be saved stays open, and says so", not _wf_closed and _wf_win.isVisible()
      and _wf_win in window.WINDOWS and _wf_win.doc_tabs() == [_wf_t] and _wf_said == ["Could not save:\na damaged page"], str(_wf_said))
del _wf_t.pdoc.redaction_count
_wf_said.clear(); _wf_t.pdoc.settle = _wf_raise
_wf_closed = _wf_win.close(); pump()
check("so does one with a note that can't be put on its page", not _wf_closed and _wf_win.isVisible() and len(_wf_said) == 1, str(_wf_said))
del _wf_t.pdoc.settle

# A file handed over while the window asks about unsaved changes.
QMessageBox.question = staticmethod(lambda *a, **k: (_wf_win.open_files([_wf_b]), QMessageBox.Discard)[1])
_wf_closed = _wf_win.close(); pump()
check("a file that arrives while a closing window asks about changes is left open in it",
      not _wf_closed and _wf_win.isVisible() and [x.pdoc.path for x in _wf_win.doc_tabs()] == [_wf_b])
_wf_closed = _wf_win.close(); pump()
check("(and the window then closes as usual)", _wf_closed and _wf_win not in window.WINDOWS)
QMessageBox.question = _wf_real[0]

# Files that can't be shown, among others that can.
_wf_said.clear()
_wf_null = _wf_pdf("null.pdf", kid="null")
_wf_win = window.MainWindow(); _wf_win.show()
_wf_win.open_files([_wf_a, _wf_null, _wf_b]); pump()
check("a PDF with a damaged list of pages gets a message, and the files after it still open",
      [x.pdoc.path for x in _wf_win.doc_tabs()] == [_wf_a, _wf_b] and len(_wf_said) == 1 and "null.pdf" in _wf_said[0]
      and _wf_null not in window.recent_files(), str(_wf_said))
_wf_said.clear(); _wf_load = window.load_any
window.load_any = lambda path, *a: _wf_raise() if path == _wf_c else _wf_load(path, *a)
_wf_restore = _wf_win.restore_view; _wf_win.restore_view = _wf_raise
_wf_d = _wf_pdf("d.pdf"); _wf_win.open_files([_wf_c, _wf_d]); pump()
window.load_any, _wf_win.restore_view = _wf_load, _wf_restore
check("an error at any later point of opening one leaves no part-built tab", len(_wf_win.doc_tabs()) == 2 and len(_wf_said) == 2, str(_wf_said))

# A link to a file that is open.
if hasattr(os, "symlink") and sys.platform != "win32":
    _wf_link = os.path.join(_wf, "link.pdf")
    if not os.path.lexists(_wf_link):
        os.symlink(_wf_a, _wf_link)
    _wf_win.open_files([_wf_link]); pump()
    check("a link to a file already open brings its tab forward", len(_wf_win.doc_tabs()) == 2 and _wf_win.tab.pdoc.path == _wf_a)
_wf_done(_wf_win)

# Bates numbering that fails part-way.
_wf_said.clear()
_wf_gap = _wf_pdf("gap.pdf", kid="9999 0 R")
_wf_win = _wf_window(_wf_a, _wf_gap); _wf_t, _wf_g = _wf_win.doc_tabs()
_wf_t.rotate(90); _wf_t.rotate(90); _wf_t.pdoc.undo(); pump()
_wf_next, _wf_exec = dialogs.settings().value("bates/next"), dialogs.BatesDialog.exec


def _wf_number(dlg):
    dlg.fields.prefix.setText("GAP"); dlg.start.setValue(1); dlg.all_docs.setChecked(True)
    return True


dialogs.BatesDialog.exec = _wf_number
try:
    _wf_win.bates(); pump()
finally:
    dialogs.BatesDialog.exec = _wf_exec
check("Bates numbering that fails part-way says so and leaves no numbers in any file", len(_wf_said) == 1 and "gap.pdf" in _wf_said[0]
      and "GAP" not in _wf_t.pdoc.doc[0].get_text() + _wf_g.pdoc.doc[0].get_text()
      and dialogs.settings().value("bates/next") == _wf_next, str(_wf_said))
check("and leaves undo, redo and the unsaved marks as they were",
      (len(_wf_t.pdoc._undo), len(_wf_t.pdoc._redo), _wf_t.pdoc.modified) == (1, 1, True)
      and (len(_wf_g.pdoc._undo), len(_wf_g.pdoc._redo), _wf_g.pdoc.modified) == (0, 0, False)
      and _wf_t.pdoc.doc[0].rotation == 90)
_wf_t.pdoc.undo()
check("(undoing the rest is back to the saved file)", not _wf_t.pdoc.modified and _wf_t.pdoc.doc[0].rotation == 0)
_wf_done(_wf_win)

# Labelling files in place while one is open.
_wf_lab = [_wf_pdf("Lease.pdf"), _wf_pdf("Deed.pdf")]
_wf_win = _wf_window(*_wf_lab); _wf_first, _wf_t = _wf_win.doc_tabs()
_wf_lexec = labels.LabelFilesDialog.exec


def _wf_label(dlg):
    dlg.list.add(_wf_lab); dlg.fields.designation.setText("A"); dlg.in_place.setChecked(True)
    return True


labels.LabelFilesDialog.exec = _wf_label
QMessageBox.exec = lambda self: 0
_wf_typed = [True]
_wf_t.pdoc._settlers.append(lambda: _wf_typed and _wf_typed.pop() and _wf_t.pdoc.set_modified(True))   # a note being typed
_wf_said.clear()
try:
    _wf_win.label_files(); pump()
    check("a note still being typed counts as an unsaved change when labelling files in place",
          len(_wf_said) == 1 and "Deed.pdf" in _wf_said[0] and _wf_win.doc_tabs() == [_wf_first, _wf_t]
          and all(map(os.path.exists, _wf_lab)), str(_wf_said))
    _wf_t.pdoc.set_modified(False)
    _wf_close = _wf_win.close_tab
    _wf_win.close_tab = lambda tab, *a, **k: tab is not _wf_t and _wf_close(tab, *a, **k)     # Cancel, at the second
    _wf_win.label_files(); pump()
    del _wf_win.close_tab
    check("a tab kept open stops the labelling, and the tabs already closed come back",
          all(map(os.path.exists, _wf_lab)) and sorted(x.pdoc.path for x in _wf_win.doc_tabs()) == sorted(_wf_lab)
          and not _wf_win._staying)
finally:
    labels.LabelFilesDialog.exec, QMessageBox.exec = _wf_lexec, _wf_real[3]
_wf_done(_wf_win)

# A file handed over while the question about unapplied redactions is up.
for _wf_do in ("flatten", "ocr", "pdfa"):
    _wf_win = _wf_window(_wf_a); _wf_t = _wf_win.tab
    mark_redaction(_wf_t.pdoc.doc[0], fitz.Rect(60, 85, 200, 105)); _wf_t.pdoc.edited([0])
    _wf_jobs = []
    _wf_was = window.ExternalJob, _wf_win._need_ocrmypdf, dialogs.OcrDialog.exec, dialogs.PdfaDialog.exec
    window.ExternalJob = lambda win, tab, args, label: _wf_jobs.append(tab) or tab
    _wf_win._need_ocrmypdf = lambda: True
    dialogs.OcrDialog.exec = dialogs.PdfaDialog.exec = lambda self: True
    QMessageBox.question = staticmethod(lambda *a, **k: (_wf_win.open_files([_wf_b]), QMessageBox.Yes)[1])
    try:
        getattr(_wf_win, _wf_do)(); pump()
    finally:
        window.ExternalJob, _, dialogs.OcrDialog.exec, dialogs.PdfaDialog.exec = _wf_was
        QMessageBox.question = _wf_real[0]
    _wf_win.jobs.clear()
    _wf_names = [x.pdoc.title for x in _wf_win.doc_tabs()]
    _wf_copy = next((x for x in _wf_win.doc_tabs() if x.pdoc.title == "a - Redacted.pdf"), None)
    check(f"{_wf_do} with marks unapplied acts on the redacted copy of the document asked about, whatever opens meanwhile",
          _wf_copy is not None and sorted(_wf_names) == ["a - Redacted.pdf", "a.pdf", "b.pdf"]
          and (_wf_copy.pdoc.can_undo() if _wf_do == "flatten" else _wf_jobs == [_wf_copy]), str(_wf_names))
    _wf_done(_wf_win)

# Printing with a selection in the page panel, shown and hidden.
_wf_win = _wf_window(_wf_a); _wf_t = _wf_win.tab
_wf_print, _wf_got = window.printing.print_dialog, []
window.printing.print_dialog = lambda win, doc, title, page, chosen: _wf_got.append(chosen) or True
_wf_thumbs = _wf_t.thumbs.isHidden()
try:
    _wf_win.set_thumbs(True); _wf_t.thumbs.select_pages([0, 2]); _wf_win.print_doc()
    _wf_win.set_thumbs(False); _wf_win.print_doc()
finally:
    window.printing.print_dialog = _wf_print
check("pages selected in the page panel are not what is printed once it is hidden", _wf_got == [[0, 2], []], str(_wf_got))

# Commands chosen from the menu act where the keyboard was.
_wf_win.set_thumbs(True); _wf_win.activateWindow(); _wf_t.thumbs.clearSelection(); pump()


def _wf_menu(name):
    _wf_win.show_menu(); pump()
    _wf_win.menu_panel.search.setText(_wf_win.actions_by_name[name].text().replace("&", "")); pump()
    row = next(r for r in _wf_win.menu_panel.rows if r.action is _wf_win.actions_by_name[name])
    _wf_win.menu_panel.run(row); pump()


_wf_t.thumbs.setFocus(); _wf_menu("select_all")
_wf_all = _wf_t.thumbs.selected_pages()
QGuiApplication.clipboard().clear(); _wf_menu("copy")
check("Select All and Copy from the menu act on the thumbnails when they had the keyboard",
      _wf_all == [0, 1, 2] and window.mime_pdf_bytes(QGuiApplication.clipboard().mimeData()) is not None and _wf_t.thumbs.hasFocus(), str(_wf_all))
_wf_t.thumbs.select_pages([1]); _wf_menu("cut")
check("so does Cut", _wf_t.pdoc.page_count == 2)
_wf_t.view.setFocus(); _wf_win.show_menu(); pump(); _wf_t.thumbs.setFocus(); pump()
check("a click elsewhere closes the menu and keeps the keyboard there", not _wf_win.menu_panel.isVisible() and _wf_t.thumbs.hasFocus())
_wf_win.show_menu(); pump(); _wf_win.set_thumbs(False); _wf_win.menu_panel.close_menu(); pump()
check("if what had the keyboard is gone, the page gets it", _wf_t.view.hasFocus() or _wf_t.view.isAncestorOf(QApplication.focusWidget()))
_wf_win.set_thumbs(True); pump()

# Pages dropped by another program that can't be read.
_wf_d = fitz.open(); _wf_d.new_page()
_wf_steps = len(_wf_t.pdoc._undo), _wf_t.pdoc.page_count
_wf_msgs = []
for _wf_data in (_wf_d.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="x", owner_pw="y"), b"not a PDF at all"):
    _wf_win.statusBar().clearMessage()
    _wf_t.thumbs.pages_dropped.emit(_wf_data, 1); pump()
    _wf_msgs.append(_wf_win.statusBar().currentMessage())
_wf_mime = QMimeData(); _wf_mime.setData("application/pdf", b"not a PDF at all")
QGuiApplication.clipboard().setMimeData(_wf_mime); _wf_t.paste_pages()
_wf_msgs.append(_wf_win.statusBar().currentMessage())
check("dropped or pasted pages that are protected or damaged get a message, and change nothing",
      "password" in _wf_msgs[0] and "dropped could not be read" in _wf_msgs[1] and "clipboard could not be read" in _wf_msgs[2]
      and _wf_steps == (len(_wf_t.pdoc._undo), _wf_t.pdoc.page_count), str(_wf_msgs))

# A file that can't be inserted, before one that can.
_wf_said.clear()
_wf_bad = os.path.join(_wf, "bad.png")
with open(_wf_bad, "wb") as _f: _f.write(b"not a picture")
_wf_t.insert_files([_wf_bad, _wf_b], 1); pump()
check("a file that can't be inserted gets a message, and the next still goes in at the right place",
      len(_wf_said) == 1 and "bad.png" in _wf_said[0] and _wf_t.pdoc.page_count == 5
      and "page 1 of b.pdf" in _wf_t.pdoc.doc[1].get_text(), str(_wf_said))
_wf_win.set_thumbs(not _wf_thumbs)
_wf_done(_wf_win)
QMessageBox.question, QMessageBox.warning, QMessageBox.information, QMessageBox.exec = _wf_real
# --- bug hunt fixes: labels and Bates ---
_bh = os.path.join(OUT, "bughunt-labels"); shutil.rmtree(_bh, ignore_errors=True); os.makedirs(_bh)
_bh_terms = dialogs.settings().value("terms/accepted")
dialogs.accept_terms()          # as the command line needs; put back at the end of this block
_bh_boxes = QMessageBox.question, QMessageBox.information
_bh_said = []
QMessageBox.information = staticmethod(lambda *a, **k: _bh_said.append(a[2]))


def _bh_try(f):
    """What f returns, or the error it raises, so that one failure doesn't end the run."""
    try:
        return f()
    except Exception as exc:
        return repr(exc)


def _bh_pdf(name, pages=1, designation=None, **save):
    """A PDF in a folder (made if need be) of the test's own, with a label if designation is given."""
    path = os.path.join(_bh, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with fitz.open() as d:
        for _ in range(pages):
            d.new_page()
        if designation:
            _labels.add_label(d[0], fitz.Rect(20, 20, 110, 74), dict(_labels.DEFAULTS, designation=designation))
        d.save(path, **save)
    return path


def _bh_ink(page):
    """The box round everything drawn on the page, in points as displayed: (left, top, right, bottom) margins."""
    pm = page.get_pixmap(colorspace=fitz.csGRAY)
    lines = [pm.samples[y * pm.stride:y * pm.stride + pm.width] for y in range(pm.height)]
    ys = [y for y, line in enumerate(lines) if line.strip(b"\xff")]
    if not ys:
        return None
    return (min(len(line) - len(line.lstrip(b"\xff")) for line in lines), ys[0],
            min(len(line) - len(line.rstrip(b"\xff")) for line in lines), pm.height - 1 - ys[-1])


# Bates numbers on pages with a unit, a rotation, a crop and an origin of their own.
_bh_wrong = []
for _bh_unit in (1, 1.5, 2):
    for _bh_x, _bh_y in ((0, 0), (100, -50)):
        for _bh_crop in (False, True):
            for _bh_rot in (0, 90, 180, 270):
                for _bh_pos, _bh_want in (("Bottom right", (None, None, 26, 23)), ("Top left", (24, 24, None, None))):
                    _bh_d = fitz.open(); _bh_n = _bh_d.new_page().xref
                    _bh_d.xref_set_key(_bh_n, "MediaBox", f"[{_bh_x} {_bh_y} {_bh_x + 612} {_bh_y + 792}]")
                    if _bh_crop:
                        _bh_d.xref_set_key(_bh_n, "CropBox", f"[{_bh_x + 30} {_bh_y + 40} {_bh_x + 500} {_bh_y + 600}]")
                    _bh_d.xref_set_key(_bh_n, "Rotate", str(_bh_rot)); _bh_d.xref_set_key(_bh_n, "UserUnit", str(_bh_unit))
                    _bh_d = fitz.open("pdf", _bh_d.tobytes())
                    dialogs.stamp_bates(_bh_d, 1, "ABC", 6, "", _bh_pos, 10, 24, True)
                    _bh_got = _bh_ink(_bh_d[0]); _bh_page = _bh_d[0].rect
                    _bh_size = _bh_got and (_bh_page.width - _bh_got[0] - _bh_got[2], _bh_page.height - _bh_got[1] - _bh_got[3])
                    if not _bh_got or any(b is not None and abs(a - b) > 1.5 for a, b in zip(_bh_got, _bh_want)) \
                            or abs(_bh_size[0] - 52) > 2.5 or abs(_bh_size[1] - 9) > 2.5:
                        _bh_wrong.append((_bh_unit, _bh_x, _bh_crop, _bh_rot, _bh_pos, _bh_got))
check("a Bates number is in its corner, at its size, whatever the page's unit, rotation, crop and origin", not _bh_wrong,
      f"{len(_bh_wrong)} wrong: {_bh_wrong[:3]}")

# One contents list between several pages, and one page listed twice.
_bh_d = fitz.open()
for _bh_k in range(3):
    _bh_d.new_page().insert_text((72, 100), "text")
_bh_n = _bh_d.get_new_xref(); _bh_d.update_object(_bh_n, f"[{_bh_d[0].get_contents()[0]} 0 R]")
for _bh_k in range(3):
    _bh_d.xref_set_key(_bh_d[_bh_k].xref, "Contents", f"{_bh_n} 0 R")
    _bh_d.xref_set_key(_bh_d[_bh_k].xref, "Resources", _bh_d.xref_get_key(_bh_d[0].xref, "Resources")[1])
_bh_d = fitz.open("pdf", _bh_d.tobytes())
dialogs.stamp_bates(_bh_d, 1, "B", 3, "", "Bottom right", 10, 24, False)
_bh_got = [p.get_text().split() for p in _bh_d]
check("pages that share one list of contents each get their own Bates number and no other",
      _bh_got == [["text", "B001"], ["text", "B002"], ["text", "B003"]], str(_bh_got))
_bh_d = fitz.open()
for _bh_k in range(2):
    _bh_d.new_page().insert_text((72, 100), f"page{_bh_k}")
_bh_d.copy_page(0, -1); _bh_d.set_toc([[1, "First", 1], [1, "Second", 2]])
_bh_d = fitz.open("pdf", _bh_d.tobytes())
_bh_once = len({_bh_d.page_xref(k) for k in range(3)})
dialogs.stamp_bates(_bh_d, 1, "B", 3, "", "Bottom right", 10, 24, False)
_bh_d = fitz.open("pdf", _bh_d.tobytes(garbage=3))
_bh_got = [p.get_text().split() for p in _bh_d]
check("a page listed twice in the file gets a number for each time, and the bookmarks stay",
      _bh_once == 2 and _bh_got == [["page0", "B001"], ["page1", "B002"], ["page0", "B003"]]
      and [x[1:] for x in _bh_d.get_toc()] == [["First", 1], ["Second", 2]], f"{_bh_once} {_bh_got} {_bh_d.get_toc()}")

# The file's own name.
_bh_names = {"Exhibit 3_Contract": "Contract", "Exhibit 12-Lease": "Lease", "Exhibit 3.Deed": "Deed", "Exhibit 1-Affidavit": "Affidavit",
             "Exhibit 3-Lease - Smith": "Lease - Smith", "Exhibit 12-A_Deed": "Deed", "Exhibit A_Contract": "Contract",
             "Exhibit 3_2023 Return": "2023 Return", "Exhibit PX-12 - Deed": "Deed", "Exhibit 3(b) - Deed": "Deed",
             **{s: s for s in ("Exhibit Map - Site", "Exhibit Tax - 2023 Return", "Exhibit 3-Day Notice", "Exhibit X-ray",
                               "Exhibit 2024Lease", "Exhibit 2024-01-05_Letter", "Exhibit Map")},
             **{s: "" for s in ("Exhibit 3", "Exhibit A", "Exhibit AA", "Exhibit P-1", "Exhibit 12A", "Exhibit 1.2", "Exhibit 3(b)")}}
_bh_wrong = {s: _exname(s + ".pdf", "7") for s, own in _bh_names.items()
             if _exname(s + ".pdf", "7") != ("Exhibit 7 - " + own if own else "Exhibit 7") + ".pdf"}
check("labelling replaces a file's exhibit number and never a part of its own name", not _bh_wrong, str(_bh_wrong))

# Signed and read-only files, replaced only when that is agreed to.
_bh_f = _bh_pdf("signed/Signed.pdf")
with fitz.open(_bh_f) as _bh_d:
    _bh_d.xref_set_key(_bh_d.pdf_catalog(), "AcroForm", "<</SigFlags 3/Fields[]>>"); _bh_bytes = _bh_d.tobytes()
open(_bh_f, "wb").write(_bh_bytes)
_bh_g = _bh_pdf("readonly/Locked.pdf"); os.chmod(_bh_g, 0o444)
_bh_asked = []


def _bh_answer(answer):
    def ask(*a, **k):
        _bh_asked.append(a[2])
        return answer
    return staticmethod(ask)


_bh_can_write = os.access(_bh_g, os.W_OK)          # (as root, everything can be written)
for _bh_path, _bh_word, _bh_flag in ((_bh_f, "signed", "--replace-signed"), (_bh_g, "read-only", "--replace-read-only")):
    if _bh_path == _bh_g and _bh_can_write:
        continue
    _bh_dlg = _labels.LabelFilesDialog(None, [_bh_path]); _bh_dlg.fields.designation.setText("1"); _bh_dlg.in_place.setChecked(True)
    _bh_asked.clear(); QMessageBox.question = _bh_answer(QMessageBox.Cancel); _bh_dlg.accept(); _bh_no = _bh_dlg.result(), list(_bh_asked)
    QMessageBox.question = _bh_answer(QMessageBox.Yes); _bh_dlg.accept()
    check(f"Label Exhibit Files asks before it replaces a {_bh_word} file, and names it", _bh_no[0] == 0 and len(_bh_no[1]) == 1
          and _bh_word in _bh_no[1][0] and os.path.basename(_bh_path) in _bh_no[1][0] and _bh_dlg.result() == 1, str(_bh_no))
    _bh_res = label_cli("apply", _bh_path, "--start", "1", "--in-place")
    _bh_kept = os.path.exists(_bh_path)
    _bh_copy = label_cli("apply", _bh_path, "--start", "1", "--folder", os.path.join(_bh, "copies-of-both"))
    _bh_done = label_cli("apply", _bh_path, "--start", "1", "--in-place", _bh_flag)
    check(f"…and the label command refuses to unless {_bh_flag} is given", _bh_res[0] == 1 and _bh_flag in _bh_res[2] and _bh_kept
          and _bh_copy[0] == 0 and _bh_done[0] == 0 and not os.path.exists(_bh_path), f"{_bh_res} {_bh_kept} {_bh_copy} {_bh_done}")
QMessageBox.question = _bh_boxes[0]

# Restrictions, and what can be counted.
_bh_f = _bh_pdf("Restricted.pdf", encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="own", user_pw="", permissions=fitz.PDF_PERM_PRINT)
_bh_bf = dialogs.BatesFields()
_bh_out = dialogs.number_files([_bh_f], os.path.join(_bh, "bates"), "keep", 1, _bh_bf)[0][0][0]
with fitz.open(_bh_f) as _bh_d, fitz.open(_bh_out) as _bh_e:
    check("a Bates numbered copy of a restricted PDF keeps its restrictions",
          bool(_bh_e.metadata["encryption"]) and not _bh_e.needs_pass and _bh_e.permissions == _bh_d.permissions,
          f"{_bh_e.metadata['encryption']} {_bh_e.permissions} {_bh_d.permissions}")
for _bh_n in ("bad.png", "notes.txt"):
    open(os.path.join(_bh, _bh_n), "wb").write(b"not a picture")
_bh_dlg = dialogs.BatesFilesDialog(None, [_bh_pdf("Good.pdf"), os.path.join(_bh, "bad.png"), os.path.join(_bh, "notes.txt")])
_bh_got = _bh_dlg.problem() or ""
check("a damaged picture or a text file is refused before a Bates run starts",
      "bad.png" in _bh_got and "notes.txt" in _bh_got and "Good.pdf" not in _bh_got, _bh_got)

# Two identical labels saved with one drawing between them.
_bh_d = fitz.open()
for _bh_k in range(2):
    _labels.add_label(_bh_d.new_page(), fitz.Rect(20, 20, 110, 74), _labels.DEFAULTS)
_bh_d = fitz.open("pdf", _bh_d.tobytes(garbage=4, deflate=True))
_bh_xrefs = [next(p.annots()).xref for p in _bh_d]
_bh_one = len({_bh_d.xref_get_key(x, "AP/N") for x in _bh_xrefs})
_labels.update_label(_bh_d[0], _bh_xrefs[0], dict(_labels.DEFAULTS, designation="77"))
_bh_got = [next(p.annots()).get_text().split() for p in _bh_d]
check("editing one of two labels that share a drawing changes that one only",
      _bh_one == 1 and _bh_got == [["Exhibit", "77"], ["Exhibit", "1"]], f"{_bh_one} {_bh_got}")

# Links, files listed twice, permissions.
if sys.platform != "win32":
    _bh_real, _bh_links = _bh_pdf("real/Deed.pdf"), os.path.join(_bh, "links"); os.makedirs(_bh_links)
    _bh_link = os.path.join(_bh_links, "Deed.pdf"); os.symlink(_bh_real, _bh_link)
    _bh_res = label_cli("apply", _bh_link, "--start", "4", "--in-place", "--naming", "keep")
    check("labelling a link in place labels the file it points to, where that is, and the link still works",
          _bh_res[0] == 0 and os.path.islink(_bh_link) and os.listdir(os.path.dirname(_bh_real)) == ["Deed.pdf"]
          and _labels.file_labels(_bh_link) == ["4"], f"{_bh_res} {os.listdir(os.path.dirname(_bh_real))}")
    _bh_res = label_cli("apply", _bh_link, "--start", "5", "--in-place")
    check("…and renamed, it stays in its own folder", os.listdir(os.path.dirname(_bh_real)) == ["Exhibit 5 - Deed.pdf"]
          and os.listdir(_bh_links) == ["Deed.pdf"], f"{_bh_res} {os.listdir(_bh_links)}")
    _bh_f = _bh_pdf("private/Notes.pdf"); os.chmod(_bh_f, 0o600)
    label_cli("apply", _bh_f, "--start", "1", "--in-place")
    _bh_mode = os.stat(os.path.join(_bh, "private", "Exhibit 1 - Notes.pdf")).st_mode & 0o777
    check("a file only its owner could read stays so when it is labelled in place", _bh_mode == 0o600, oct(_bh_mode))
_bh_f, _bh_g = _bh_pdf("twice/Contract.pdf"), _bh_pdf("twice/Letter.pdf")
_bh_dlg = _labels.LabelFilesDialog(None, [_bh_f, _bh_g, os.path.join(_bh, "twice", "..", "twice", "Contract.pdf"), _bh_f])
_bh_dlg.in_place.setChecked(True); _bh_dlg.fields.designation.setText("1")
_bh_got = _bh_dlg.list.list.item(3).text(), _bh_dlg.problem() or ""
check("a file listed twice in Label Exhibit Files is refused, and each row shows the name it would get",
      _bh_got[0].startswith("Exhibit 4 - Contract.pdf") and "more than once" in _bh_got[1] and "Contract.pdf" in _bh_got[1]
      and "Letter.pdf" not in _bh_got[1], str(_bh_got))

# Copies being replaced are put back if one of them can't be.
_bh_files, _bh_to = [_bh_pdf("many/Alpha.pdf"), _bh_pdf("many/Bravo.pdf"), _bh_pdf("many/Charlie.pdf")], os.path.join(_bh, "many-out")
label_cli("apply", *_bh_files, "--start", "1", "--folder", _bh_to)
os.remove(os.path.join(_bh_to, "Exhibit 1 - Alpha.pdf"))
_bh_before = {n: open(os.path.join(_bh_to, n), "rb").read() for n in sorted(os.listdir(_bh_to))}


def _bh_failing_replace(src, dst, *a, **k):
    if src.endswith(".kosmospdf-tmp") and "Charlie" in dst:
        raise PermissionError("in use by another program")
    return _real_replace(src, dst, *a, **k)


os.replace = _bh_failing_replace
try:
    _bh_res = label_cli("apply", *_bh_files, "--start", "1", "--caption", "Joint", "--folder", _bh_to, "--overwrite")
finally:
    os.replace = _real_replace
_bh_after = {n: open(os.path.join(_bh_to, n), "rb").read() for n in sorted(os.listdir(_bh_to))}
check("copies being replaced are as they were when one of them can't be", _bh_res[0] == 1 and "No file was changed" in _bh_res[2]
      and len(_bh_before) == 2 and _bh_after == _bh_before, f"{_bh_res} {list(_bh_after)}")
_bh_res = label_cli("apply", *_bh_files, "--start", "1", "--caption", "Joint", "--folder", _bh_to, "--overwrite")
check("…and replaced, with nothing left behind, when all can", _bh_res[0] == 0 and sorted(os.listdir(_bh_to))
      == ["Exhibit 1 - Alpha.pdf", "Exhibit 2 - Bravo.pdf", "Exhibit 3 - Charlie.pdf"], f"{_bh_res} {os.listdir(_bh_to)}")

# Long designations.
_labels.remember(dialogs.settings(), dict(_labels.DEFAULTS, designation="Smith Dep 99"))
_bh_dlg = _labels.LabelDialog(None, _labels.remembered(dialogs.settings()))
_bh_long = _labels.LabelDialog(None, dict(_labels.DEFAULTS, designation="Deposition of Jane Smith 1000"), editing=True)
check("a number that has grown past what can be typed is not cut short", _bh_dlg.params()["designation"] == "Smith Dep 100"
      and _bh_long.params()["designation"] == "Deposition of Jane Smith 1000",
      f"{_bh_dlg.params()['designation']} / {_bh_long.params()['designation']}")
_labels.remember(dialogs.settings(), dict(_labels.DEFAULTS), placed=False)

# A folder typed with ~.
_bh_home = os.environ.get("HOME"), os.environ.get("USERPROFILE")
os.environ["HOME"] = os.environ["USERPROFILE"] = _bh
try:
    _bh_f = _bh_pdf("tilde/Memo.pdf")
    _bh_bd = dialogs.BatesFilesDialog(None, [_bh_f]); _bh_bd.folder.setText("~/tilde-bates"); _bh_bd.accept()
    _bh_ld = _labels.LabelFilesDialog(None, [_bh_f]); _bh_ld.copies.setChecked(True); _bh_ld.folder.setText("~/tilde-labels"); _bh_ld.accept()
    _bh_got = (_bh_bd.folder.text(), dialogs.number_files([_bh_f], "~/tilde-bates", "keep", 1, _bh_bd.fields)[0][0][0],
               _bh_ld.folder.text(), os.path.dirname(_bh_ld.targets()[0]))
    _bh_res = label_cli("apply", _bh_f, "--start", "1", "--folder", "~/tilde-cli")
finally:
    for _bh_k, _bh_v in zip(("HOME", "USERPROFILE"), _bh_home):
        os.environ.pop(_bh_k) if _bh_v is None else os.environ.__setitem__(_bh_k, _bh_v)
check("a folder typed with ~ is in the home folder", _bh_got == (os.path.join(_bh, "tilde-bates"), os.path.join(_bh, "tilde-bates", "Memo.pdf"),
                                                                 os.path.join(_bh, "tilde-labels"), os.path.join(_bh, "tilde-labels"))
      and os.path.exists(_bh_got[1]) and os.path.exists(os.path.join(_bh, "tilde-cli", "Exhibit 1 - Memo.pdf")), f"{_bh_got} {_bh_res}")

# Damaged presets.
_bh_good = {"name": "Good", "caption": "Exhibit", "color": "#cfe0ff", "width": 1.25, "height": 0.75}
_bh_bad = [{"name": "x"}, {k: v for k, v in _bh_good.items() if k != "height"}, dict(_bh_good, color=5), dict(_bh_good, color="nonsense"),
           dict(_bh_good, width="wide"), dict(_bh_good, width=float("nan")), dict(_bh_good, caption=None), "text", 3, None]
_labels.save_presets(dialogs.settings(), [*_bh_bad, _bh_good])


def _bh_offered():
    one, several = _labels.LabelDialog(None, _labels.DEFAULTS), _labels.LabelFilesDialog(None)
    return one.preset.count(), several.fields.preset.count(), _labels.presets(dialogs.settings())


_bh_got = _bh_try(_bh_offered)
_bh_odd = []
for _bh_v in ("5", "null", "{}", "not json", ["a", "b"]):
    dialogs.settings().setValue(_labels.PRESETS_KEY, _bh_v)
    _bh_odd.append(_bh_try(_bh_offered))
_labels.save_presets(dialogs.settings(), [])
check("damaged presets are skipped, and the label dialogs open", _bh_got == (2, 2, [_bh_good]) and _bh_odd == [(1, 1, [])] * 5, f"{_bh_got} {_bh_odd}")
QMessageBox.question, QMessageBox.information = _bh_boxes
dialogs.settings().remove("terms/accepted") if _bh_terms is None else dialogs.settings().setValue("terms/accepted", _bh_terms)
# A page can already have some other font under the name PyMuPDF gives Helvetica ("helv"): the
# number is still set in Helvetica, not in that font (Symbol would print it in Greek letters).
_bf = fitz.open()
for _ in range(2): _bf.new_page().insert_text((72, 72), "abc", fontname="helv")
_bf = fitz.open("pdf", _bf.tobytes())
_bf.xref_set_key(_bf[0].get_fonts()[0][0], "BaseFont", "/Symbol")
_bf = fitz.open("pdf", _bf.tobytes())
dialogs.stamp_bates(_bf, 1, "ABC", 6, "", "Bottom right", 10, 24, False)
_bf = fitz.open("pdf", _bf.tobytes())
_bf_spans = [[(s["font"], s["text"]) for b in pg.get_text("dict")["blocks"] for ln in b["lines"] for s in ln["spans"]]
             for pg in _bf]
check("a Bates number is set in Helvetica even where the page has another font under that name",
      [x[-1] for x in _bf_spans] == [("Helvetica", "ABC000001"), ("Helvetica", "ABC000002")], str(_bf_spans))
_bf.close()
# --- bug hunt fixes: rendering and printing ---
_rp = tempfile.mkdtemp(prefix="kosmospdf-test-rp-")
from PySide6.QtCore import QMimeData  # noqa: E402
from PySide6.QtGui import QDropEvent  # noqa: E402


def _rp_pdf(name, n):
    d = fitz.open()
    for i in range(n): d.new_page().insert_text((72, 200), f"PAGE{i + 1}", fontsize=60)
    d.save(os.path.join(_rp, name)); d.close()
    return os.path.join(_rp, name)


def _rp_slow(name):
    """Three pages, the second of forms that draw forms, ten times ten deep: MuPDF would take years over it."""
    d = fitz.open(_rp_pdf("plain.pdf", 3)); inner = ""
    for k in range(18):
        x = d.get_new_xref()
        d.update_object(x, f"<</Type/XObject/Subtype/Form/BBox[0 0 612 792]/Resources<<{inner}>>>>")
        d.update_stream(x, b"/X Do " * 10 if k else b"0 0 5 5 re f"); inner = f"/XObject<</X {x} 0 R>>"
    c = d.get_new_xref(); d.update_object(c, "<<>>"); d.update_stream(c, b"/X Do")
    d.xref_set_key(d[1].xref, "Resources", f"<<{inner}>>"); d.xref_set_key(d[1].xref, "Contents", f"{c} 0 R")
    d.save(os.path.join(_rp, name)); d.close()
    return os.path.join(_rp, name)


def _rp_wait(cond, secs=20):
    end = time.monotonic() + secs
    while not cond() and time.monotonic() < end:
        app.processEvents(); time.sleep(0.01)
    return cond()


if renderer.WORKERS and sys.platform != "win32":
    import signal  # noqa: E402
    import subprocess  # noqa: E402
    # The helpers were stopped above: a new service, with helpers of its own. Any attempt to draw the slow page in
    # this process is noted, and refused, as it would never return.
    renderer._service = None
    _rp_svc, _rp_here, _rp_real = renderer.service(), [], fitz.Page.get_pixmap
    _rp_svc._watchdog.setInterval(100)

    def _rp_pixmap(page, *a, **k):
        if "/X Do" in page.read_contents().decode("latin-1"):
            _rp_here.append(page.number)
            raise RuntimeError("the slow page, in the window's process")
        return _rp_real(page, *a, **k)

    fitz.Page.get_pixmap = _rp_pixmap
    _rp_hang, renderer.HANG = renderer.HANG, 1
    try:
        w.open_files([_rp_slow("slow.pdf")]); _rp_t = w.tab; _rp_P, _rp_v = _rp_t.pdoc, _rp_t.view
        _rp_thumb = lambda: _rp_t.thumbs._cache.get(_rp_P.key(1))  # noqa: E731
        _rp_wait(lambda: _rp_thumb() and len(_rp_svc._alive()) == renderer.WORKERS and not _rp_svc.busy()); pump()
        _rp_v.go_to_page(1); pump()
        _rp_pm = _rp_v._cache.get(_rp_v._render_key(1))
        check("a page MuPDF never finishes costs one helper, which is replaced, and is shown as a stand-in",
              _rp_thumb() is not None and _rp_pm is not None and _rp_svc.restarts == 1 and not _rp_here
              and len(_rp_svc._alive()) == renderer.WORKERS
              and abs(_rp_pm.width() / _rp_pm.devicePixelRatio() - _rp_v.page_rects[1].width()) <= 2,
              f"{_rp_svc.restarts} replaced, drawn here {_rp_here}")
        _rp_P.rotate([1], 90); pump(); _rp_P.move_pages([0], 3); pump(); _rp_P.undo(); _rp_P.undo(); pump()
        _rp_v._cache.clear(); _rp_v.canvas.repaint(); pump()
        check("and stays one, tried by nobody, through turning it, moving pages and undoing",
              _rp_svc.restarts == 1 and not _rp_here and _rp_svc.given_up(_rp_P, _rp_P.key(1)) and _rp_thumb() is not None,
              f"{_rp_svc.restarts} replaced, drawn here {_rp_here}")
        _rp_P.checkpoint(); _rp_c = int(_rp_P.doc.xref_get_key(_rp_P.doc[1].xref, "Contents")[1].split()[0])
        _rp_P.doc.update_stream(_rp_c, b"1 0 0 rg 0 0 612 792 re f"); _rp_P.edited([1])
        _rp_wait(lambda: _rp_thumb() is not None); pump()
        check("once its content has changed, a helper draws it as it now is",
              _rp_thumb() is not None and _rp_thumb().toImage().pixelColor(40, 40).getRgb()[:3] == (255, 0, 0)
              and not _rp_svc.given_up(_rp_P, _rp_P.key(1)) and not _rp_here)
        # A page that crashes the helper drawing it.
        renderer.HANG = 1000
        w.open_files([_rp_slow("crash.pdf")]); _rp_t = w.tab; _rp_P = _rp_t.pdoc
        _rp_on = lambda: [x for x in _rp_svc.workers if x.job and x.job[4] == _rp_P.key(1) and not x.gone]  # noqa: E731
        _rp_wait(_rp_on)
        _rp_hit = _rp_on(); [os.kill(x.proc.pid, signal.SIGKILL) for x in _rp_hit]
        _rp_wait(lambda: _rp_thumb() and len(_rp_svc._alive()) == renderer.WORKERS)
        check("a page that crashes a helper isn't given to another, nor drawn in the window's process, and the helper is replaced",
              len(_rp_hit) == 1 and not _rp_on() and not _rp_here and _rp_svc.restarts == 2 and _rp_thumb() is not None
              and len(_rp_svc._alive()) == renderer.WORKERS, f"{_rp_svc.restarts} replaced, drawn here {_rp_here}")
        pump()
    finally:
        fitz.Page.get_pixmap = _rp_real; renderer.HANG = _rp_hang
    if sys.platform == "linux":
        # An app that dies abruptly while its helper is deep in a page takes the helper with it.
        _rp_code = """if 1:
            import sys, time
            from kosmospdf.renderer import Worker
            class Service:
                class event: emit = staticmethod(lambda ev: seen.append(ev[1][0]))
            seen = []
            w = Worker(Service)
            w.outbox.put(("doc", 1, open(sys.argv[1], "rb").read())); w.outbox.put(("render", 1, 1, 1, 1.0))
            while "doc" not in seen: time.sleep(0.05)
            time.sleep(1); print(w.proc.pid, w.proc.poll(), flush=True); time.sleep(60)"""
        _rp_app = subprocess.Popen([sys.executable, "-c", _rp_code, _rp_slow("orphan.pdf")], stdout=subprocess.PIPE,
                                   text=True, env=renderer.worker_command()[1])
        _rp_pid, _rp_was = _rp_app.stdout.readline().split()
        _rp_app.kill(); _rp_app.wait()

        def _rp_ended():
            try:
                with open(f"/proc/{_rp_pid}/stat") as f: return f.read().rsplit(")", 1)[1].split()[0] == "Z"
            except OSError:
                return True

        _rp_gone = _rp_wait(_rp_ended, 5)
        if not _rp_gone: os.kill(int(_rp_pid), signal.SIGKILL)
        check("a helper in the middle of a page ends with the app, even when the app is killed", _rp_was == "None" and _rp_gone)

# Printing: to a PDF only, and never through a real dialog.
_rp_was = printing._printer, QPrintDialog.exec, QMessageBox.warning, fitz.Page.get_pixmap
_rp_told, _rp_out = [], os.path.join(_rp, "out.pdf")


def _rp_printer(path=_rp_out):
    p = _BdPrinter(QPrinter.HighResolution); p.engine = _BdEngine(None)
    p.setOutputFormat(QPrinter.PdfFormat); p.setOutputFileName(path); p.setResolution(72)
    printing._printer = p
    return p


def _rp_accept(self):
    # With a real printer about (in the Flatpak, say), making the dialog turns the PDF printer into the
    # system's; it still prints to the file it is given, and it is the file that keeps paper out of this.
    assert printing._printer.outputFileName()
    return QPrintDialog.Accepted


def _rp_print(doc, **k):
    _rp_told.clear()
    if os.path.isfile(_rp_out): os.remove(_rp_out)
    return printing.print_dialog(None, doc, "Test", **k)


def _rp_pages():
    """The shade of each page printed, which tells the pages of _rp_shades apart."""
    with fitz.open(_rp_out) as d: return [round(q.get_pixmap().pixel(300, 400)[0] / 20) for q in d]


def _rp_shades(n):
    d = fitz.open()
    for i in range(n): d.new_page().draw_rect(fitz.Rect(0, 0, 612, 792), fill=((i + 1) * 20 / 255,) * 3, width=0)
    return d


try:
    _rp_p, QPrintDialog.exec = _rp_printer(), _rp_accept
    QMessageBox.warning = staticmethod(lambda *a, **k: _rp_told.append(a[2]))
    _rp_d = _rp_shades(5)
    QTimer.singleShot(0, lambda: _rp_d.delete_page(0))
    _rp_got = _rp_print(_rp_d), _rp_pages(), _rp_d.page_count
    check("an edit made while the pages are being sent doesn't reach the print", _rp_got == (True, [1, 2, 3, 4, 5], 4), str(_rp_got))
    _rp_d = _rp_shades(4)
    QTimer.singleShot(0, _rp_d.close)
    _rp_got = _rp_print(_rp_d), _rp_pages()
    check("nor does closing the document", _rp_got == (True, [1, 2, 3, 4]), str(_rp_got))
    _rp_lock = _rp_shades(2).tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="a", owner_pw="b")
    _rp_d = fitz.open("pdf", _rp_lock); _rp_d.authenticate("a")
    _rp_got = _rp_print(_rp_d), _rp_pages()
    check("a document opened with its password prints", _rp_got == (True, [1, 2]), str(_rp_got))

    def _rp_fault(page, *a, **k):
        if page.number == 2: raise RuntimeError("a fault in the page")
        return _rp_was[3](page, *a, **k)

    fitz.Page.get_pixmap = _rp_fault
    _rp_got = _rp_print(_rp_shades(4)), os.path.exists(_rp_out), list(_rp_told)
    fitz.Page.get_pixmap = _rp_was[3]
    check("when a page fails part-way nothing is printed, and the user is told", _rp_got[:2] == (False, False)
          and len(_rp_told) == 1 and "was not printed" in _rp_told[0] and "a fault in the page" in _rp_told[0], str(_rp_got))
    check("cancelling part-way prints nothing either",
          printing.print_pages(_rp_p, _rp_shades(3), range(3), lambda n: n < 2) is False and not os.path.exists(_rp_out))
    if sys.platform == "linux":
        # The job for CUPS is in a temporary file, told by its name (there is no CUPS here to make one).
        _rp_n, _rp_before = QPrinter(QPrinter.HighResolution), printing.open_files()
        _rp_n.setOutputFormat(QPrinter.PdfFormat); _rp_n.setOutputFileName("")
        _rp_spool = os.path.join(os.path.realpath(tempfile.gettempdir()), "0abcd12345678")
        with open(_rp_spool, "w"), open(os.path.join(_rp, "other.txt"), "w"):
            _rp_got = printing.job_files(_rp_n, _rp_before)
            printing.call_off(_rp_n, _rp_before)
        check("calling a job off removes the file CUPS would have printed, and no other",
              _rp_got == [_rp_spool] and not os.path.exists(_rp_spool) and os.path.exists(os.path.join(_rp, "other.txt")), str(_rp_got))
        if os.path.exists("/dev/full"):
            _rp_got = []
            for _rp_n in (1, 3):
                _rp_printer("/dev/full"); _rp_got.append((_rp_print(_rp_shades(_rp_n)), len(_rp_told)))
            check("printing to a full disk is reported as not printed, whether one page or several",
                  _rp_got == [(False, 1), (False, 1)] and os.path.exists("/dev/full"), str(_rp_got))
            check("and the next print starts with a fresh printer, as Qt's would go on failing", printing._printer is None)
            _rp_p = _rp_printer()
    # "Reverse" in the dialog.
    _rp_p.setPageOrder(QPrinter.LastPageFirst)
    _rp_got = [(_rp_print(_rp_shades(5)), _rp_pages())]
    for _rp_o in (["page-ranges", "2-4"], ["page-set", "odd", "number-up", "1"]):
        _rp_p.engine = _BdEngine(_rp_o); _rp_got.append((_rp_print(_rp_shades(6)), _rp_pages()))
    check("Reverse prints the last page first, also of the pages typed, and of the odd pages as the document numbers them",
          _rp_got == [(True, [5, 4, 3, 2, 1]), (True, [4, 3, 2]), (True, [5, 3, 1])]
          and _rp_p.engine.options == ["number-up", "1"], f"{_rp_got} {_rp_p.engine.options}")
finally:
    printing._printer, QPrintDialog.exec, QMessageBox.warning, fitz.Page.get_pixmap = _rp_was

# One page listed twice in the file: an edit to it shows in both thumbnails.
_rp_d = fitz.open(_rp_pdf("two.pdf", 2)); _rp_x = _rp_d.page_xref(0)
_rp_d.xref_set_key(int(_rp_d.xref_get_key(_rp_x, "Parent")[1].split()[0]), "Kids", f"[{_rp_x} 0 R {_rp_x} 0 R]")
_rp_d.save(os.path.join(_rp, "twice.pdf")); w.open_files([os.path.join(_rp, "twice.pdf")]); pump()
_rp_t = w.tab; _rp_P = _rp_t.pdoc
_rp_P.checkpoint(); _rp_P.doc[0].draw_rect(fitz.Rect(0, 0, 612, 792), fill=(1, 0, 0)); _rp_P.edited([0]); pump()
_rp_got = [_rp_t.thumbs.item(i).icon().pixmap(120, 156).toImage().pixelColor(30, 30).getRgb()[:3] for i in range(_rp_P.page_count)]
check("a page listed twice in the file has both its thumbnails redrawn after an edit", _rp_got == [(255, 0, 0)] * 2, str(_rp_got))

# Dropping PDF data that can't be inserted is not reported as taken. The insert may raise, or say so and return.
w.open_files([_rp_pdf("drop.pdf", 2)]); pump(); _rp_t, _rp_got = w.tab, []
_rp_warn, QMessageBox.warning = QMessageBox.warning, staticmethod(lambda *a, **k: None)
_rp_hook, sys.excepthook = sys.excepthook, lambda *a: None
with fitz.open(_rp_pdf("one.pdf", 1)) as _rp_d: _rp_good = _rp_d.tobytes()
for _rp_data in (b"this is not a PDF", _rp_lock, _rp_good):
    _rp_m = QMimeData(); _rp_m.setData("application/pdf", _rp_data)
    _rp_e = QDropEvent(QPointF(20, 20), Qt.CopyAction, _rp_m, Qt.LeftButton, Qt.NoModifier)
    _rp_t.thumbs.dropEvent(_rp_e); _rp_got.append((_rp_e.isAccepted(), _rp_e.dropAction() == Qt.CopyAction, _rp_t.pdoc.page_count))
QMessageBox.warning, sys.excepthook = _rp_warn, _rp_hook
check("a drop on the page panel is reported as taken only when pages went in",
      _rp_got == [(False, False, 2), (False, False, 2), (True, True, 3)], str(_rp_got))
shutil.rmtree(_rp, ignore_errors=True)
# --- bug hunt fixes: page view ---
def _bv(doc, width=700, height=800, zoom=1.0, fit=None):
    """A page view of its own on a document."""
    view = pageview.PageView(PdfDocument(fitz.open("pdf", doc.tobytes())))
    view.resize(width, height); view.show(); view.set_zoom(zoom, fit); pump(3)
    return view


def _bv_page(size=(612, 792), rotate=0, **keys):
    """A one-page document with the word SECRET on it, and these entries (CropBox...) in the page."""
    d = fitz.open(); p = d.new_page(width=size[0], height=size[1])
    p.insert_text((200, 300), "SECRET", fontsize=20)
    for k, val in keys.items():
        d.xref_set_key(p.xref, k, val)
    p.set_rotation(rotate)
    return d


def _bv_ink(view, was=None, dark=False):
    """Page 0 as displayed, in greys, a row of bytes per line; or where it differs from such a
    picture `was` (or is dark), as (x0, y0, x1, y1)."""
    pix = view.pdoc.doc[0].get_pixmap(colorspace=fitz.csGRAY)
    data = pix.samples
    now = [data[y * pix.stride:y * pix.stride + pix.width] for y in range(pix.height)]
    if dark:
        now, was = [row.translate(bytes(n < 100 for n in range(256))) for row in now], [bytes(pix.width)] * pix.height
    elif was is None:
        return now
    hits = []
    for y, (a, b) in enumerate(zip(now, was)):
        if a != b:
            bits = int.from_bytes(a, "little") ^ int.from_bytes(b, "little")
            hits.append((((bits & -bits).bit_length() - 1) // 8, y, (bits.bit_length() - 1) // 8 + 1, y + 1))
    return (min(h[0] for h in hits), hits[0][1], max(h[2] for h in hits), hits[-1][3]) if hits else None


def _bv_annots(view):
    page = view.pdoc.doc[0]
    return [(a.xref, a.rect * page.rotation_matrix, a.flags, a.info["content"]) for a in page.annots()]


def _bv_drag(view, a, b, release=True):
    at = view.page_rects[0].topLeft()
    mouse(view.canvas, "press", at + QPoint(*a)); mouse(view.canvas, "move", at + QPoint(*b))
    if release:
        mouse(view.canvas, "release", at + QPoint(*b))


def _bv_close(view):
    view.pdoc.modified = False; view.hide(); view.deleteLater()


# Fit Width and Fit Page settle, whatever the height of the window.
_bv_count = [0]
_bv_relayout = pageview.PageView.relayout
def _bv_counted(self, *a, **k):
    _bv_count[0] += 1
    if _bv_count[0] < 100:                      # (past that it would never end: the check fails instead)
        return _bv_relayout(self, *a, **k)
pageview.PageView.relayout = _bv_counted
_bv_spins, _bv_bars = [], set()
for _sizes in ([(792, 612)], [(300, 500), (792, 300)], [(612, 792), (900, 100)]):
    _d = fitz.open()
    for _s in _sizes: _d.new_page(width=_s[0], height=_s[1])
    for _fit in ("width", "page"):
        _v = _bv(_d, 700, 500, fit=_fit)
        for _h in list(range(500, 580, 3)) + list(range(700, 1400, 45)):
            _bv_count[0] = 0; _v.resize(700, _h); app.processEvents(); app.processEvents()
            _bv_count[0] = 0
            for _ in range(6): app.processEvents()
            if _bv_count[0]:
                _bv_spins.append((_sizes, _fit, _h))
            if _fit == "width":
                _bv_bars.add(_v.verticalScrollBar().isVisible())
                if _v.horizontalScrollBar().isVisible(): _bv_spins.append(("sideways bar", _sizes, _h))
        _bv_close(_v)
pageview.PageView.relayout = _bv_relayout
check("Fit Width and Fit Page settle at every window height, with the scroll bar only when it is needed",
      not _bv_spins and _bv_bars == {True, False}, f"{len(_bv_spins)}: {_bv_spins[:3]}")

# Double-clicking a note with the Typewriter opens it once, and it shows again afterwards.
_d = fitz.open(); _d.new_page().add_freetext_annot(fitz.Rect(100, 100, 300, 200), "short", fontsize=12)
_v = _bv(_d, zoom=2.0); _v.mode = "typewriter"
_at = _v.page_rects[0].topLeft() + QPoint(500, 350); _f0 = _bv_annots(_v)[0][2]
mouse(_v.canvas, "press", _at); _e1 = _v.editor; mouse(_v.canvas, "release", _at)
_out = not _e1.geometry().contains(_at)
mouse(_v.canvas, "double", _at); mouse(_v.canvas, "release", _at)
_one = _v.editor is _e1
_v.finish_editing(); pump(3)
check("double-clicking a note with the Typewriter opens one editor, and the note is not left hidden",
      _out and _one and _bv_annots(_v)[0][2] == _f0, f"{_out} {_one} flags {_f0} -> {_bv_annots(_v)[0][2]}")
_pg = _v.pdoc.doc[0]; _v.edit_freetext(0, next(_pg.annots()))
_pg = _v.pdoc.doc[0]; _v.edit_freetext(0, next(_pg.annots())); _v.finish_editing(); pump(3)
check("…nor when it is opened again while open", _bv_annots(_v)[0][2] == _f0, str(_bv_annots(_v)[0][2]))
_bv_close(_v)

# Ctrl+Z and redo in a note being typed.
_v = _bv(_bv_page()); _v.start_typewriter(0, fitz.Point(100, 100), "original text"); _ed = _v.editor; pump(3)
_undo = lambda: (QTest.keyClick(_ed, Qt.Key_Z, Qt.ControlModifier), _ed.toPlainText())[1]
_t0 = _undo()                                   # nothing typed: nothing to undo
_ed.selectAll(); QTest.keyClick(_ed, Qt.Key_Delete); _t1 = _ed.toPlainText()
_t2 = _undo(); _ed.redo(); _t3 = _ed.toPlainText(); _undo()
_ed.moveCursor(_ed.textCursor().MoveOperation.End); _ed.insertPlainText("\nsecond\nthird")
def _leads():
    b, out = _ed.document().begin(), []
    while b.isValid():
        out.append(round(b.blockFormat().lineHeight(), 2)); b = b.next()
    return out
_l1 = _leads(); _t4 = _undo(); _ed.redo(); _t5, _l2 = _ed.toPlainText(), _leads()
_v.set_zoom(2.0); _l3 = _leads(); _t6 = _undo(); _l4 = _leads()
check("Ctrl+Z in a note being typed brings back what was deleted or takes out what was pasted, and it can be redone",
      (_t0, _t1, _t2, _t3, _t4, _t5, _t6) == ("original text", "", "original text", "", "original text",
                                              "original text\nsecond\nthird", "original text"),
      str((_t0, _t1, _t2, _t3, _t4, _t5, _t6)))
check("…and every line keeps the note's spacing, also after a zoom",
      [_l1, _l2, _l3, _l4] == [[14.4] * 3, [14.4] * 3, [28.8] * 3, [28.8]], str((_l1, _l2, _l3, _l4)))
_v.finish_editing(); _bv_close(_v)

# The Typewriter's own box, opened as the user opens it, in a dark theme.
QApplication.setPalette(theme.kosmos_dark_palette()); pump(3)
_v = _bv(_bv_page()); _v.start_typewriter(0, fitz.Point(100, 100), "MMMM WWWW", 16); pump(3)
_img = _v.editor.grab().toImage()
_in = [QColor(_img.pixel(x, y)).lightness() for x in range(3, _img.width() - 3) for y in range(3, _img.height() - 3)]
check("a note being typed on a page is dark on its pale box in a dark theme",
      min(_in) < 60 and max(_in) > 200 and _v.colors.accent.name() in _v.editor.styleSheet(), f"darkest {min(_in)}, lightest {max(_in)}")
_v.finish_editing(); _bv_close(_v); QApplication.setPalette(light_palette); pump(3)

# Where things land on pages that are turned, cropped, off their origin, or in a unit of their own.
_near = lambda got, want, by=3: got is not None and all(abs(a - b) <= by for a, b in zip(got, want))
_bad = []
for _keys in ({}, {"UserUnit": "2"}, {"MediaBox": "[-20 -30 592 762]", "CropBox": "[30 40 500 700]"},
              {"MediaBox": "[-20 -30 592 762]", "CropBox": "[30 40 500 700]", "UserUnit": "2"}):
    for _rot in (0, 90, 180, 270):
        _v = _bv(_bv_page(rotate=_rot, **_keys)); _was = _bv_ink(_v); _where = (_keys, _rot)
        _ink = _bv_ink(_v, dark=True)
        _word = _v.to_canvas(0, _v.pdoc.doc[0].search_for("SECRET")[0]).translated(-QPointF(_v.page_rects[0].topLeft()))
        if not _word.adjusted(-2, -2, 2, 2).contains(QPointF(*_ink[:2])) or not _word.adjusted(-2, -2, 2, 2).contains(QPointF(*_ink[2:])):
            _bad.append(("text", _where, _word, _ink))
        _v.mode, _v.redact_by = "redact", "area"
        _bv_drag(_v, (100, 120), (180, 170))
        if not _near(_bv_ink(_v, _was), (100, 120, 180, 170)): _bad.append(("mark", _where, _bv_ink(_v, _was)))
        _hit = _v.mark_at(_v.page_rects[0].topLeft() + QPoint(140, 145))
        if not _hit or not _near(_hit[2].translated(-QPointF(_v.page_rects[0].topLeft())).getCoords(), (100, 120, 180, 170)):
            _bad.append(("mark found", _where, _hit))
        _v.mode = "select"; _bv_drag(_v, (140, 145), (170, 185))
        if not _near(_bv_ink(_v, _was), (130, 160, 210, 210)): _bad.append(("mark moved", _where, _bv_ink(_v, _was)))
        _pg = _v.pdoc.doc[0]; _pg.delete_annot(next(_pg.annots()))
        _pg.add_rect_annot(fitz.Rect(100, 120, 180, 170) * ~pageview.turn_matrix(_pg))
        _bv_drag(_v, (140, 145), (170, 185))
        if not _near(_bv_ink(_v, _was), (130, 160, 210, 210)): _bad.append(("square moved", _where, _bv_ink(_v, _was)))
        _pg = _v.pdoc.doc[0]
        for _x in [a.xref for a in _pg.annots()]: _pg.delete_annot(_pg.load_annot(_x))
        _v.start_typewriter(0, fitz.Point(100, 120)); _v.editor.setPlainText("MMMMMMMM\nMMMMMMMM\nMMMMMMMM"); _v.finish_editing()
        _got = _bv_ink(_v, _was)
        if not _near(_got, (101, 121, 180, 160), 4): _bad.append(("note", _where, _got))
        _bv_drag(_v, (110, 130), (140, 170))
        if not _near(_bv_ink(_v, _was), [a + b for a, b in zip(_got or (0,) * 4, (30, 40, 30, 40))], 2):
            _bad.append(("note moved", _where, _bv_ink(_v, _was)))
        _pg = _v.pdoc.doc[0]; _v.edit_freetext(0, next(_pg.annots()))
        if abs(_v.editor.font_size - _v.font_size) > 0.01: _bad.append(("note's size", _where, _v.editor.font_size))
        _v.finish_editing()
        _pg = _v.pdoc.doc[0]; _pg.delete_annot(next(_pg.annots()))
        _v.mode = "highlight"; _v.hl_color = pageview.HIGHLIGHT_COLORS["Yellow"]
        _q = _v.pdoc.doc[0].search_for("SECRET")[0]; _v.add_highlight(0, [_q])
        if not _v.highlights_within(0, [_q]) or not _v.highlights_touching(0, [_q]): _bad.append(("highlight found", _where))
        _bv_close(_v)
check("marks, boxes, notes and highlights land, move and are found where they show, whatever the page's rotation, crop, origin or unit",
      not _bad, f"{len(_bad)}: {_bad[:4]}")

# Lines added to a note after its page was turned.
_bad = []
for _turn in (90, 180, 270):
    for _long in ("A typed note here", "Hi"):
        _v = _bv(_bv_page()); _was = _bv_ink(_v)
        _v.start_typewriter(0, fitz.Point(250, 350)); _v.editor.setPlainText(_long); _v.finish_editing()
        _full = _bv(_bv_page())                          # the same note typed whole before the turn
        _full.start_typewriter(0, fitz.Point(250, 350)); _full.editor.setPlainText(_long + "\nsecond line, longer\nthird line"); _full.finish_editing()
        for _x in (_v, _full): _x.pdoc.rotate([0], _turn)
        _pg = _v.pdoc.doc[0]; _v.edit_freetext(0, next(_pg.annots()))
        _v.editor.setPlainText(_long + "\nsecond line, longer\nthird line"); _v.finish_editing()
        _blank = _bv(_bv_page(rotate=_turn)); _was = _bv_ink(_blank)
        if not _near(_bv_ink(_v, _was), _bv_ink(_full, _was), 1): _bad.append((_turn, _long, _bv_ink(_v, _was), _bv_ink(_full, _was)))
        for _x in (_v, _full, _blank): _bv_close(_x)
check("lines added to a note after its page was turned all show, beside the others", not _bad, str(_bad[:3]))

# Drags that don't end as they should.
_d = fitz.open(); _d.new_page().add_freetext_annot(fitz.Rect(100, 100, 300, 200), "short", fontsize=12)
_raised = []
_hook, sys.excepthook = sys.excepthook, lambda *a: _raised.append(repr(a[1]))
_v = _bv(_d); _r0 = _bv_annots(_v)[0][1]; _p0 = _v.page_rects[0].topLeft() + QPoint(150, 150)
_bv_drag(_v, (150, 150), (210, 220), release=False)     # the release goes to a menu or a dialog
mouse(_v.canvas, "press", _p0); mouse(_v.canvas, "release", _p0)
_r1 = _bv_annots(_v)[0][1]
_bv_drag(_v, (150, 150), (210, 220), release=False)
mouse(_v.canvas, "move", _p0, Qt.NoButton); _off = (_v._press, _v._move_offset); mouse(_v.canvas, "release", _p0)
check("a drag whose release is lost moves nothing, then or at the next click",
      _r1 == _r0 and _off == (None, None) and _bv_annots(_v)[0][1] == _r0, f"{_r0} {_r1} {_off}")
_left = []
for _key in (Qt.Key_Escape, Qt.Key_Delete):
    _bv_drag(_v, (150, 150), (180, 180), release=False); QTest.keyClick(_v.canvas, _key)
    mouse(_v.canvas, "release", _p0 + QPoint(30, 30)); _left.append([a[1] for a in _bv_annots(_v)])
check("Esc during a drag calls it off, and Delete deletes what is dragged", _left == [[_r0], []] and not _raised, f"{_left} {_raised}")
_bv_close(_v)
_v = _bv(_bv_page()); _v.pdoc.insert_blank(1); _v.set_zoom(1.0); _v.mode, _v.redact_by = "redact", "area"
_at = _v.page_rects[1].topLeft()
mouse(_v.canvas, "press", _at + QPoint(50, 50)); mouse(_v.canvas, "move", _at + QPoint(150, 150)); _v.pdoc.undo()
mouse(_v.canvas, "move", _at + QPoint(160, 150)); mouse(_v.canvas, "release", _at + QPoint(160, 150))
check("Undo that takes away the page being dragged on ends the drag", not _raised and _v._rubber is None and _v.pdoc.page_count == 1, str(_raised))
sys.excepthook = _hook
_bv_close(_v)

# Clearing one line's highlight where the text runs up the page.
_d = fitz.open(); _pg = _d.new_page()
for _n in range(3): _pg.insert_text((300 + _n * 13, 500), f"Sideways line number {_n}", fontsize=12, rotate=90)
_pg.set_rotation(90)
_v = _bv(_d); _ch = _v.chars(0); _lines = sorted({c[2] for c in _ch})
_spans = [[n for n, c in enumerate(_ch) if c[2] == line] for line in _lines]
for _s in _spans: _v.sel = (0, _s[0], _s[-1]); _v.highlight_selection()
_n3 = len(_bv_annots(_v))
_v.erase_highlights(0, pageview.line_rects(_ch, _spans[1][0], _spans[1][2]))      # a few letters of it will do
check("on sideways text, clearing one line's highlight leaves the lines beside it highlighted",
      _n3 == 3 and len(_bv_annots(_v)) == 2, f"{_n3} -> {len(_bv_annots(_v))}")
_bv_close(_v)

# Another program's note, with a look of its own, is moved as it is.
_d = fitz.open(); _pg = _d.new_page()
_a = _pg.add_freetext_annot(fitz.Rect(100, 100, 300, 200), "Styled", fontsize=14, callout=((60, 60), (80, 150), (100, 150)))
_x = _a.xref; _ap = int(_d.xref_get_key(_x, "AP/N")[1].split()[0]); _d.update_stream(_ap, b"q 0 0 1 rg -1000 -1000 3000 3000 re f Q")
_a = None; _v = _bv(_d); _dd = _v.pdoc.doc; _was = _bv_ink(_bv(fitz.open("pdf", (lambda b: (b.new_page(), b.tobytes())[1])(fitz.open()))))
_nums = lambda key: [float(n) for n in _dd.xref_get_key(_x, key)[1].strip("[]").split()]
_i0, _c0 = _bv_ink(_v, _was), _nums("CL")
_v.sel_annot = (0, _x); _v.move_annot(0, QPointF(50, 40)); _i1, _c1 = _bv_ink(_v, _was), _nums("CL")
check("moving another program's note keeps the look it was given, and a callout's line goes with it",
      b"3000 3000 re" in _dd.xref_stream(_ap) and _near(_i1, [a + b for a, b in zip(_i0, (50, 40, 50, 40))], 1)
      and _near(_c1, [n + (-40 if k % 2 else 50) for k, n in enumerate(_c0)], 0.01), f"{_i0} {_i1} {_c0} {_c1}")
_bv_close(_v)

# A note that can't be put on its page (no undo snapshot could be made) stays open.
_v = _bv(_d); _v.start_typewriter(0, fitz.Point(100, 400)); _v.editor.setPlainText("long typed note"); _ed = _v.editor
_real_checkpoint = _v.pdoc.checkpoint
def _cannot(): raise RuntimeError("cannot write")
_v.pdoc.checkpoint = _cannot
try: _ed.commit(); _said = ""
except RuntimeError as _err: _said = str(_err)
_kept = _v.editor is _ed and _ed.isVisible() and _ed.toPlainText() == "long typed note"
_v.pdoc.checkpoint = _real_checkpoint; _ed.commit()
check("a note that can't be put on its page stays open, the error is passed on, and it can be tried again",
      _kept and _said == "cannot write" and _v.editor is None and "long typed note" in [a[3] for a in _bv_annots(_v)], f"{_kept} {_said!r}")
_bv_close(_v)
# --- bug hunt fixes: core ---
_hd = os.path.join(OUT, "hunt-core"); shutil.rmtree(_hd, ignore_errors=True); os.makedirs(_hd)


def _hdoc(n=1, text="page"):
    d = fitz.open()
    for i in range(n):
        d.new_page().insert_text((72, 72), f"{text} {i}")
    return d


def _hredact(d, rect, name):
    """Save a redacted copy of d with rect marked on its first page, and open that file."""
    m = PdfDocument(fitz.open("pdf", d.tobytes()))
    _core.mark_redaction(m.doc[0], rect)
    m.redacted_copy().save(os.path.join(_hd, name))
    return fitz.open(os.path.join(_hd, name))


def _hholds(d, word):
    """The objects of d that hold a word, in themselves or in their stream."""
    return [x for x in range(1, d.xref_length())
            if word in d.xref_object(x) or d.xref_is_stream(x) and word.encode() in (d.xref_stream(x) or b"")]


def _hraises(kind, fn):
    """The message of the exception fn raises, or None if it raises none (or another kind)."""
    try:
        fn()
    except kind as exc:
        return str(exc)
    except Exception:
        pass
    return None


# Redaction: text on a layer that is turned off, and on one that shows only while another is off.
_hr = fitz.Rect(90, 180, 300, 210)
_d = _hdoc(); _hoc = _d.add_ocg("hid é日", on=False); _hon = _d.add_ocg("shown", on=True)
_d[0].insert_text((100, 200), "HIDDENSECRET", oc=_hoc)
_d[0].insert_text((100, 205), "OTHERSECRET", oc=_d.set_ocmd(ocgs=[_hon], policy="AllOff"))
_d[0].insert_text((100, 400), "LAYERKEPT", oc=_hoc)
_q = _hredact(_d, _hr, "layer.pdf")
check("redacting removes text on a layer that is turned off", not _hholds(_q, "SECRET"), str(_hholds(_q, "SECRET")))
_hstates = {u["text"]: bool(u["on"]) for u in _q.layer_ui_configs()}
_hbefore = _q[0].get_text()
for _u in _q.layer_ui_configs(): _q.set_layer_ui_config(_u["number"], 0)
check("the redacted copy keeps its layers, on or off as they were, and what wasn't marked on them",
      _hstates == {"hid é日": False, "shown": True} and "LAYERKEPT" not in _hbefore and "LAYERKEPT" in _q[0].get_text(), str(_hstates))

# The form's second copy of its values (XFA), whether the form is written in the catalog or is an object of its own.
_hx = []
for _own in (False, True):
    _d = _hdoc(); _wd = fitz.Widget(); _wd.field_name = "ssn"; _wd.field_type = fitz.PDF_WIDGET_TYPE_TEXT
    _wd.rect = fitz.Rect(100, 185, 290, 205); _wd.field_value = "SECRETNUMBER"; _d[0].add_widget(_wd)
    _x = _d.get_new_xref(); _d.update_object(_x, "<<>>"); _d.update_stream(_x, b"<ssn>SECRETNUMBER</ssn>")
    _d.xref_set_key(_d.pdf_catalog(), "AcroForm/XFA", f"{_x} 0 R")
    if _own:
        _f = _d.get_new_xref(); _d.update_object(_f, _d.xref_get_key(_d.pdf_catalog(), "AcroForm")[1])
        _d.xref_set_key(_d.pdf_catalog(), "AcroForm", f"{_f} 0 R")
    _hx.append(_hholds(_hredact(_d, _hr, f"xfa{_own}.pdf"), "SECRET"))
check("redacting a form field removes the form's XFA copy of its value", _hx == [[], []], str(_hx))

# Replacement text in a property list written in the page's resources, and in a form placed on the page; metadata,
# private data and associated files on the page and on what is placed on it.
_d2 = _hdoc(text="under"); _x = _d2[0].get_contents()[0]
_d2.update_stream(_x, b"/Span <</ActualText (SECRETALT \\) (a (b (c)))) /E (SECRETEXP)>> BDC " + _d2.xref_stream(_x) + b" EMC")
_d = _hdoc(); _d[0].insert_text((100, 200), "SECRETWORD"); _d[0].insert_text((100, 300), "KEPTWORD")
_d[0].show_pdf_page(_d[0].rect, _d2, 0)
_x = _d.xref_get_key(_d[0].xref, "Resources"); _x = int(_x[1].split()[0]) if _x[0] == "xref" else _d[0].xref
_d.xref_set_key(_x, "Properties" if _x != _d[0].xref else "Resources/Properties",
                "<</MC0 <</ActualText (SECRETPROP) /Lang (en)>> /MC1 <</K [<</Alt (SECRETDEEP)>>]>>>>")
def _hstream(word):
    x = _d.get_new_xref(); _d.update_object(x, "<<>>"); _d.update_stream(x, word)
    return f"{x} 0 R"
_hform = next(x for x in range(1, _d.xref_length()) if _d.xref_get_key(x, "Subtype")[1] == "/Form")
for _x in (_d[0].xref, _hform, _d.pdf_catalog()):
    _d.xref_set_key(_x, "PieceInfo", f"<</App <</Private {_hstream(b'SECRETPIECE')}>>>>")
    _d.xref_set_key(_x, "Metadata", _hstream(b"SECRETMETA"))
    _d.xref_set_key(_x, "AF", f"[<</Type/Filespec/F(a.txt)/EF<</F {_hstream(b'SECRETFILE')}>>>>]")
_hwas = len(_hholds(_d, "SECRET")); _q = _hredact(_d, _hr, "beside.pdf")
check("a redacted copy keeps no replacement text, metadata, private data or associated files, wherever they hang",
      _hwas >= 10 and not _hholds(_q, "SECRET") and "KEPTWORD" in _q[0].get_text() and "under 0" in _q[0].get_text(),
      f"{_hwas} {[_q.xref_object(x, compressed=True)[:200] for x in _hholds(_q, 'SECRET')]}")

# What isn't a PDF, whatever its name.
for _n, _data in (("page.pdf", b"<html><body>Not found</body></html>"), ("notes.pdf", b"just text"),
                  ("scan.pdf", _hdoc()[0].get_pixmap().tobytes("png"))):
    open(os.path.join(_hd, _n), "wb").write(_data)
_hsaid = [_hraises(ValueError, lambda: _core.load_any(os.path.join(_hd, n))) for n in ("page.pdf", "scan.pdf")]
check("a web page or a picture saved under a .pdf name is refused as not a PDF", _hsaid == ["it is not a PDF."] * 2, str(_hsaid))
shutil.copy(os.path.join(_hd, "scan.pdf"), os.path.join(_hd, "scan.png"))
check("a picture under its own name still opens", _core.load_any(os.path.join(_hd, "scan.png")).is_pdf)


# Pages that take their size, rotation and resources from the page tree above them.
def _hnested():
    d = _hdoc(4); root = int(d.xref_get_key(d.pdf_catalog(), "Pages")[1].split()[0])
    xs = [d.page_xref(i) for i in range(4)]; n1, n2 = d.get_new_xref(), d.get_new_xref()
    res = d.xref_get_key(xs[2], "Resources")[1]
    d.update_object(n1, f"<</Type/Pages/Parent {root} 0 R/Count 2/Kids[{xs[0]} 0 R {xs[1]} 0 R]/MediaBox[0 0 595 842]/CropBox[0 0 595 800]/Rotate 90>>")
    d.update_object(n2, f"<</Type/Pages/Parent {root} 0 R/Count 2/Kids[{xs[2]} 0 R {xs[3]} 0 R]/MediaBox[0 0 612 850]/Resources {res}>>")
    for k, x in enumerate(xs):
        d.xref_set_key(x, "Parent", f"{n1 if k < 2 else n2} 0 R")
        for key in ("MediaBox", "Rotate") + (("Resources",) if k > 1 else ()): d.xref_set_key(x, key, "null")
    d.xref_set_key(root, "Kids", f"[{n1} 0 R {n2} 0 R]")
    return PdfDocument(fitz.open("pdf", d.tobytes()))


def _hlook(m):
    return {p.get_text().strip(): (tuple(p.rect), p.rotation, p.get_pixmap().digest) for p in m.doc}


_m = _hnested(); _hwas = _hlook(_m); _m.move_pages([0], 4); _m.move_pages([2], 0)
_horder = [p.get_text().strip() for p in _m.doc]
check("pages moved within the document keep the size, rotation and fonts they took from the page tree",
      len({v[:2] for v in _hwas.values()}) == 2 and _hlook(_m) == _hwas and _horder == ["page 3", "page 1", "page 2", "page 0"], str(_horder))
_m = _hnested(); _d = _hdoc(text="new"); _d.xref_set_key(_d.page_xref(0), "Rotate", "null")
_hnew = (tuple(_d[0].rect), _d[0].rotation); _m.insert_doc(_d, 1); _hnow = _hlook(_m)
check("a page inserted among them keeps its own, and leaves theirs alone",
      _hnow.pop("new 0")[:2] == _hnew and _hnow == _hwas)

# A save over a file lent by the portal that fails part way.
_ht = os.path.join(_hd, "lent.pdf"); _hdoc(text="before").save(_ht); _hwas = open(_ht, "rb").read()
_real_portal, _real_fsync, _real_cache = _core.in_portal, os.fsync, os.environ.get("XDG_CACHE_HOME")
_core.in_portal = lambda path: True
os.environ["XDG_CACHE_HOME"] = os.path.join(_hd, "cache"); os.makedirs(os.environ["XDG_CACHE_HOME"])
_hfails = [1]


def _hfsync(fd):
    if _hfails[0]:
        _hfails[0] -= 1
        os.ftruncate(fd, 100)
        raise OSError(28, "No space left on device")
    _real_fsync(fd)


os.fsync = _hfsync
try:
    _m = PdfDocument(_hdoc(text="after")); _m.set_modified(True)
    _hone = _hraises(OSError, lambda: _m.save(_ht)); _hback = open(_ht, "rb").read() == _hwas
    _hleft = os.listdir(os.environ["XDG_CACHE_HOME"]); _hmod = _m.modified
    _hfails[0] = 2
    _htwo = _hraises(OSError, lambda: _m.save(_ht)) or ""; _hkept = os.listdir(os.environ["XDG_CACHE_HOME"])
finally:
    os.fsync, _core.in_portal = _real_fsync, _real_portal
    os.environ.pop("XDG_CACHE_HOME") if _real_cache is None else os.environ.__setitem__("XDG_CACHE_HOME", _real_cache)
check("a save over a lent file that fails part way puts the file back as it was", bool(_hone) and _hback and not _hleft and _hmod, str(_hone))
check("and if it can't be put back, the whole document is kept and the message says where",
      len(_hkept) == 1 and _hkept[0] in _htwo and fitz.open(os.path.join(_hd, "cache", _hkept[0]))[0].get_text().strip() == "after 0", _htwo)

# A password longer than a file can be protected with again.
_hp = os.path.join(_hd, "long.pdf"); _m = PdfDocument(_hdoc()); _m.password, _m.permissions = "x" * 41, -4
_hsaid = _hraises(_core.PasswordTooLong, lambda: _m.save(_hp)) or ""
_hnone = not os.path.exists(_hp); _m.save(_hp, unprotected=True)
check("a password too long to write back is said plainly, and the file can be saved without it",
      "Copy Pages to New PDF" in _hsaid and _hnone and not fitz.open(_hp).needs_pass and _m.password is None, _hsaid)

# An operation that fails leaves no undo entry, and what could be redone.
_m = PdfDocument(_hdoc(2)); _m.rotate([0], 90); _m.undo()
_hlocked = _hdoc().tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="a", owner_pw="b")
_hsaid = [_hraises(ValueError, lambda: _m.insert_bytes(_hlocked, 0)), _hraises(ValueError, lambda: _m.replace(b"<html><body>no</body></html>"))]
check("a locked PDF inserted, or an output that isn't a PDF, leaves undo and redo as they were",
      all(_hsaid) and not _m.can_undo() and _m.can_redo() and not _m.modified and _m.page_count == 2, str(_hsaid))
_real_insert = fitz.Document.insert_pdf
fitz.Document.insert_pdf = lambda self, *a, **k: (_real_insert(self, *a, **k), 1 / 0)
try:
    _hpart = _hraises(ZeroDivisionError, lambda: _m.insert_doc(_hdoc(), 0))
finally:
    fitz.Document.insert_pdf = _real_insert
check("an insertion that fails part way is taken back", _hpart is not None and _m.page_count == 2 and not _m.can_undo()
      and _m.can_redo() and not _m.modified)
_m.redo()
check("and the redo still works", _m.doc[0].rotation == 90)

# A folder whose name isn't UTF-8.
if sys.platform.startswith("linux"):
    _hp = os.path.join(_hd, os.fsdecode(b"d\xe9p\xf4t")); os.makedirs(_hp); _hp = os.path.join(_hp, "x.pdf")
    PdfDocument(_hdoc()).save(_hp)
    check("a file is saved in a folder whose name isn't UTF-8", os.listdir(os.path.dirname(_hp)) == ["x.pdf"] and _core.load_any(_hp).page_count == 1)

# A note that can't be put on its page stops the save; a view that has been deleted doesn't.
import shiboken6  # noqa: E402
from PySide6.QtCore import QObject  # noqa: E402


class _HView(QObject):
    def finish(self):
        raise RuntimeError("the page can't take the note")


_m = PdfDocument(_hdoc()); _hv = _HView(); _m._settlers.append(_hv.finish)
_hp = os.path.join(_hd, "note.pdf"); _hsaid = _hraises(RuntimeError, lambda: _m.save(_hp))
check("a note that can't be put on its page stops the save, and is tried again next time",
      _hsaid == "the page can't take the note" and not os.path.exists(_hp) and len(_m._settlers) == 1)
shiboken6.delete(_hv); _m.save(_hp)
check("a view that has been deleted is let go", not _m._settlers and os.path.exists(_hp))

# A damaged PDF whose list of pages names one that isn't there.
_d = _hdoc(4); _x = int(_d.xref_get_key(_d.pdf_catalog(), "Pages")[1].split()[0])
_d.xref_set_key(_x, "Kids", _d.xref_get_key(_x, "Kids")[1].replace(f"{_d.page_xref(2)} 0 R", "9999 0 R"))
_hp = os.path.join(_hd, "missing.pdf"); _d.save(_hp); _hwas = open(_hp, "rb").read()
_m = PdfDocument(_core.load_any(_hp), path=_hp)
_hsaid = _hraises(ValueError, lambda: _m.save(_hp)) or ""
_huntouched = open(_hp, "rb").read() == _hwas and not [f for f in os.listdir(_hd) if f.endswith("-tmp")]
_m.delete_pages([2]); _m.save(_hp); _q = fitz.open(_hp)
check("a save that couldn't be opened again is refused, and the file left as it was", "page 3" in _hsaid and _huntouched, _hsaid)
check("and without the missing page it saves", [p.get_text().strip() for p in _q] == ["page 0", "page 1", "page 3"])
# A mark on a turned page that has a scale of its own (UserUnit) takes the text under it, as on any other page.
from kosmospdf import core as _core  # noqa: E402
_uu = []
for _unit in (1, 2):
    for _rot in (0, 90, 180, 270):
        _d = fitz.open(); _p = _d.new_page(); _p.insert_text((100, 300), "SECRET"); _p.insert_text((100, 500), "KEPT")
        _core.mark_redaction(_p, _p.search_for("SECRET")[0] + (-2, -2, 2, 2))
        _p.set_rotation(_rot)
        if _unit != 1: _d.xref_set_key(_p.xref, "UserUnit", str(_unit))
        _text = fitz.open("pdf", PdfDocument(fitz.open("pdf", _d.tobytes())).redacted_copy().doc.tobytes())[0].get_text()
        if "SECRET" in _text or "KEPT" not in _text: _uu.append((_unit, _rot))
check("a redacted copy leaves out what is marked on a turned page with a scale of its own", not _uu, str(_uu))
for win in list(window.WINDOWS):
    for tab in win.doc_tabs():
        tab.pdoc.modified = False
    win.close()
fails = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(fails)}/{len(results)} passed" + (f"; failed: {fails}" if fails else ""))
sys.exit(1 if fails else 0)
