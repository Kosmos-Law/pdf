"""Draws pages in helper processes, so the window never waits for one.

Drawing a page of a scan takes MuPDF a tenth of a second or so, nearly all of it decoding
the page's image. Done in the window's own thread, that is a stall each time a new page
scrolls into view. PyMuPDF can't be used from several threads, so the drawing is handed to
helper processes instead (see renderworker), each holding a copy of the open documents.

A copy is a snapshot: the document's bytes at one moment, with the key (PdfDocument.key)
each page had then. A page whose key is still the same has not changed since, so a helper
can draw it. A page edited since has a new key and is drawn in the window's process, as
every page used to be; when enough pages have changed, a fresh snapshot is taken. So an
edit shows at once, and the helpers never draw a page as it used to be.

Everything falls back to drawing in the window's process: before the helpers are up, for a
document too large to copy, and for good if the helpers can't be started or die. Except a
page that a helper never finished, or died drawing: in the window's process that page would
freeze the app or take it down, so it is only ever shown as a stand-in (see stand_in).
"""
import atexit
import hashlib
import itertools
import os
import queue
import re
import subprocess
import sys
import threading
import time
import weakref

from PySide6.QtCore import QCoreApplication, QObject, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter

# Set KOSMOSPDF_RENDER_WORKERS=0 to draw everything in the window's process.
WORKERS = max(0, int(os.environ.get("KOSMOSPDF_RENDER_WORKERS") or min(2, max(1, (os.cpu_count() or 2) - 1))))
SNAPSHOT_DELAY = 300          # ms after a change before a fresh snapshot is considered
STALE_PAGES = 8               # this many pages changed since the snapshot calls for a fresh one
SNAPSHOT_MAX = 400 << 20      # a document larger than this is not copied to the helpers
HANG = 30                     # seconds on one page after which a helper is taken to be stuck
RESTARTS = 3                  # helpers lost to a page (stuck on it, or crashed) replaced in one run of the app
NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def worker_command():
    """The command that starts a helper, and its environment."""
    env = dict(os.environ)
    if getattr(sys, "frozen", False):           # the Windows build: see packaging/windows/kosmospdf_entry.py
        return [sys.executable, "--render-worker"], env, None
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    # Never load modules from the folder the app happened to be started in: "python -m" puts
    # the current folder first on the import path, so the helper runs in the app's own
    # folder, and with -P where Python has it (3.11) the current folder isn't used at all.
    safe = ["-P"] if sys.version_info >= (3, 11) else []
    return [sys.executable, *safe, "-m", "kosmospdf.renderworker"], env, root


def content_mark(doc, xref):
    """What tells the content of the page with this object number from what it is after a
    change to it: its content streams and the resources they use. Notes and highlights, its
    rotation and its place in the document don't count, as they leave what it draws the same."""
    h = hashlib.sha256()
    for name in ("Contents", "Resources"):
        kind, value = doc.xref_get_key(xref, name)
        h.update(f"{name} {kind} {value}".encode("utf-8", "replace"))
        for n in map(int, re.findall(r"(\d+) 0 R", value) if name == "Contents" or kind == "xref" else ()):
            try:
                h.update(doc.xref_object(n).encode("utf-8", "replace"))
                h.update((doc.xref_stream_raw(n) or b"") if doc.xref_is_stream(n) else b"")
            except Exception:           # a number the file has no object for
                pass
    return h.digest()


def stand_in(pdoc, key, scale):
    """The picture shown for a page that can't be drawn safely: its size, and a line saying
    so. None if the document has no page with this key any more."""
    i = next((i for i in range(pdoc.page_count) if pdoc.key(i) == key), None)
    if i is None:
        return None
    r = pdoc.doc[i].rect
    w, h = max(1, round(r.width * scale)), max(1, round(r.height * scale))
    image = QImage(w, h, QImage.Format_RGB32)
    image.fill(QColor("#f1f1f1"))
    p = QPainter(image)
    font = p.font()
    font.setPixelSize(max(9, w // 26))
    p.setFont(font)
    p.setPen(QColor("#555555"))
    p.drawText(QRectF(w * 0.08, 0, w * 0.84, h), Qt.AlignCenter | Qt.TextWordWrap,
               "This page can't be shown. It is still in the document.")
    p.end()
    return image


class Worker:
    """One helper process. Its threads only pass messages: one sends what is put in the
    outbox, one reads replies and hands them to the service in the window's thread."""

    def __init__(self, service):
        self.service = service
        self.connected = False      # the fields below are only touched in the window's thread
        self.gone = False
        self.job = None             # (job id, weak reference to who asked, their token, pdoc.uid, page key)
        self.since = 0              # when it was given that job
        self.outbox = queue.SimpleQueue()
        self.proc = None
        try:
            from multiprocessing.connection import Listener
            key = os.urandom(32)
            self.listener = Listener(authkey=key)
            cmd, env, cwd = worker_command()
            env["KOSMOSPDF_RENDER_ADDRESS"] = str(self.listener.address)
            env["KOSMOSPDF_RENDER_KEY"] = key.hex()
            self.proc = subprocess.Popen(cmd, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        except Exception:
            self.gone = True
            return
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._watch, daemon=True).start()

    def _tell(self, *msg):
        try:
            self.service.event.emit((self, msg))
        except Exception:           # the app is closing
            pass

    def _watch(self):
        self.proc.wait()
        self._tell("gone")

    def _read(self):
        try:
            conn = self.listener.accept()
            self.listener.close()
        except Exception:
            self._tell("gone")
            return
        threading.Thread(target=self._write, args=(conn,), daemon=True).start()
        self._tell("up")
        try:
            while True:
                msg = conn.recv()
                if msg[0] == "done":
                    _, job, w, h, stride, samples = msg
                    image = None
                    if samples is not None:
                        # Converted here, off the window's thread, to the format a pixmap uses;
                        # the conversion also gives the image its own memory.
                        image = QImage(samples, w, h, stride, QImage.Format_RGB888).convertToFormat(QImage.Format_RGB32)
                    msg = ("done", job, image)
                    del samples
                self._tell(*msg)
        except Exception:
            self._tell("gone")

    def _write(self, conn):
        try:
            while True:
                msg = self.outbox.get()
                if msg is None:
                    return
                conn.send(msg)
        except Exception:
            pass

    def kill(self):
        """End the process at once. Its going is then reported like any other (see _watch)."""
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.kill()
            except OSError:
                pass

    def stop(self):
        self.gone = True
        self.outbox.put(None)
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except OSError:
                pass


class Snapshot:
    """What the helpers hold of one document."""

    def __init__(self, service, pdoc):
        uid = pdoc.uid
        self.ref = weakref.ref(pdoc, lambda _: service._drop(uid))
        self.sid = None             # id of the snapshot the helpers were sent, if any
        self.keymap = {}            # page key at the time of the snapshot -> page index in it
        self.generation = None      # pdoc.generation at the time
        self.skip = None            # the generation found too large to copy
        self.loaded = set()         # workers that have opened it
        self.failed = set()         # page keys a helper tried to draw and couldn't
        self.stuck = {}             # page xref -> content marks a helper never finished, or died drawing
        self.judged = {}            # page key -> whether its content is one of those
        self.retry = False          # a page in stuck has new content: a helper is to try it (see _hopeless)
        self.pending = set()        # workers yet to say whether they could
        self.timer = QTimer(service, singleShot=True)
        self.timer.timeout.connect(lambda: service._refresh(uid))


class Renderer(QObject):
    event = Signal(object)          # (worker, message), from the workers' threads
    changed = Signal()              # what state() answers may have changed

    def __init__(self):
        super().__init__()
        self.workers = []
        self.started = False
        self.docs = {}              # pdoc.uid -> Snapshot
        self.wants = {}             # id(owner) -> [priority, order, weak ref to owner, pdoc.uid, requests]
        self._ids = itertools.count(1)
        self.restarts = 0
        self._watchdog = QTimer(self)       # runs while a helper has a page in hand (see _check)
        self._watchdog.setInterval(2000)
        self._watchdog.timeout.connect(self._check)
        self.event.connect(self._on_event)
        atexit.register(self.shutdown)
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

    # --- what the views ask ----------------------------------------------------
    def state(self, pdoc, key):
        """Whether a helper can draw the page with this key: "ready"; "soon", when one will be
        able to shortly (the helpers are starting, or a snapshot is on its way); or "no".
        A page that has stuck or crashed a helper is always "ready", so that it is asked for
        (see want) and never drawn by whoever is asking."""
        if not WORKERS:
            return "no"
        st = self.docs.get(pdoc.uid)
        if st is None:
            st = self.docs[pdoc.uid] = Snapshot(self, pdoc)
            if not self.started:
                self.started = True
                self.workers = [Worker(self) for _ in range(WORKERS)]
        if key in st.failed:
            return "no"
        if key[2] in st.stuck:
            return "ready"
        if not self._alive():
            return "no"
        if key in st.keymap:
            return "ready" if st.loaded else "soon" if st.pending else "no"
        if st.skip == pdoc.generation:
            return "no"
        if not st.timer.isActive():
            st.timer.start(0 if st.sid is None else SNAPSHOT_DELAY)
        return "soon" if st.sid is None or st.generation != pdoc.generation else "no"

    def want(self, owner, pdoc, requests, priority=0):
        """Have these drawn for owner, the most urgent first, in place of anything it asked
        for before and is still waiting its turn. Each request is (page key, scale, token);
        the answer comes as owner.render_done(token, image), where image is a QImage, or
        None when the page can't be drawn here after all and the owner should look again. A
        page that stuck or crashed a helper is answered with a stand-in."""
        in_hand = {x.job[2] for x in self.workers if x.job and x.job[1]() is owner}
        requests = [r for r in requests if r[2] not in in_hand]
        given_up = [r for r in requests if self.given_up(pdoc, r[0])]
        if given_up:
            requests = [r for r in requests if r not in given_up]
            ref = weakref.ref(owner)        # answered once this is done with, as the owner may be painting
            QTimer.singleShot(0, self, lambda: self._stand_in(ref, pdoc, given_up))
        if requests:
            self.wants[id(owner)] = [priority, next(self._ids), weakref.ref(owner), pdoc.uid, requests]
        else:
            self.wants.pop(id(owner), None)
        self._dispatch()

    def given_up(self, pdoc, key):
        """Whether the page is one shown only as a stand-in. Reading its text, too, would never end."""
        st = self.docs.get(pdoc.uid)
        return st is not None and self._hopeless(st, pdoc, key)

    def _stand_in(self, ref, pdoc, requests):
        for key, scale, token in requests:
            if not pdoc.doc.is_closed:
                self._deliver(ref, token, stand_in(pdoc, key, scale))

    def _hopeless(self, st, pdoc, key):
        """Whether the page is one that stuck or crashed a helper, and can only be shown as a
        stand-in. If its content has changed since, a helper is to try it again, from a fresh
        snapshot, unless there is none that could."""
        if key[2] not in st.stuck:
            return False
        if key not in st.judged:
            st.judged[key] = content_mark(pdoc.doc, key[2]) in st.stuck[key[2]]
        if st.judged[key] or not self._alive():
            return True
        if key in st.keymap:
            return not (st.loaded or st.pending)
        if st.skip == pdoc.generation:
            return True
        st.retry = True
        if not st.timer.isActive():
            st.timer.start(SNAPSHOT_DELAY)
        return False

    def _give_up(self, uid, key):
        """The page with this key has stuck or crashed a helper: remember its content."""
        st = self.docs.get(uid)
        pdoc = st.ref() if st else None
        if pdoc is None or pdoc.doc.is_closed:
            return
        try:
            mark = content_mark(pdoc.doc, key[2])
        except Exception:           # the page has gone since
            return
        st.stuck.setdefault(key[2], set()).add(mark)
        st.judged.clear()

    def release(self, pdoc):
        """The document is closing: the helpers can let go of their copy, and nothing more
        is drawn for it."""
        for oid in [oid for oid, entry in self.wants.items() if entry[3] == pdoc.uid]:
            del self.wants[oid]
        for w in self.workers:
            if w.job and w.job[3] == pdoc.uid:
                w.job = (w.job[0], lambda: None, None, None, None)     # its answer goes nowhere
        self._drop(pdoc.uid)

    def busy(self):
        if any(w.job for w in self.workers):
            return True
        if not self._alive():
            return False
        return bool(self.wants) or any(st.pending or self._due(st) for st in self.docs.values())

    def _due(self, st):
        """Whether a snapshot is about to be taken that the thumbnails are waiting for."""
        pdoc = st.ref()
        return st.timer.isActive() and pdoc is not None and (st.sid is None or st.generation != pdoc.generation)

    def wait_idle(self, timeout=20):
        """Run the event loop until nothing is being drawn or about to be (for the tests)."""
        end = time.monotonic() + timeout
        quiet = 0
        while quiet < 3 and time.monotonic() < end:
            QCoreApplication.processEvents()
            quiet = 0 if self.busy() else quiet + 1
            if not quiet:
                time.sleep(0.002)

    def shutdown(self):
        for w in self.workers:
            w.stop()

    # --- snapshots ---------------------------------------------------------------
    def _alive(self):
        return [w for w in self.workers if not w.gone]

    def _drop(self, uid):
        st = self.docs.pop(uid, None)
        if st is None:
            return
        try:
            st.timer.stop()
            st.timer.deleteLater()
        except RuntimeError:            # the app is closing, and Qt has let go of the timer already
            pass
        if st.sid is not None:
            for w in self._alive():
                w.outbox.put(("drop", st.sid))
        self._dispatch()

    def _refresh(self, uid, force=False):
        """Take a fresh snapshot if the document has changed enough since the last, or
        whatever it has changed when a new helper needs a copy."""
        st = self.docs.get(uid)
        pdoc = st.ref() if st else None
        if pdoc is None or not self._alive():
            return
        try:
            keys = [pdoc.key(i) for i in range(pdoc.page_count)]
            stale = sum(k not in st.keymap for k in keys)
            retry, st.retry = st.retry, False
            if (st.sid is not None and st.generation == pdoc.generation and stale < STALE_PAGES
                    and not force and not retry):
                return
            data = pdoc.doc.tobytes()
        except Exception:
            if pdoc.doc.is_closed:
                self._drop(uid)
            else:
                # A damaged file that can be shown but not written out: there is nothing to
                # send the helpers, so its pages are drawn here.
                st.sid, st.keymap, st.loaded, st.pending = None, {}, set(), set()
                st.generation = st.skip = pdoc.generation
                self.changed.emit()
            return
        for w in self._alive():
            if st.sid is not None:
                w.outbox.put(("drop", st.sid))
        st.generation = pdoc.generation
        st.loaded = set()
        st.judged = {}
        if not force:               # (a page a helper couldn't draw is not tried on a replacement)
            st.failed = set()
        if len(data) > SNAPSHOT_MAX:
            st.sid, st.keymap, st.pending, st.skip = None, {}, set(), pdoc.generation
        else:
            st.sid = next(self._ids)
            st.keymap = {k: i for i, k in enumerate(keys)}
            st.pending = set(self._alive())
            for w in st.pending:
                w.outbox.put(("doc", st.sid, data))
        self.changed.emit()
        self._dispatch()

    # --- the workers ---------------------------------------------------------------
    def _on_event(self, ev):
        try:
            self._handle(*ev)
        finally:
            self._dispatch()            # whatever went wrong, the helpers are kept working

    def _handle(self, w, msg):
        op = msg[0]
        if op == "up":
            w.connected = not w.gone
        elif op == "doc":
            _, sid, ok = msg
            for st in self.docs.values():
                if st.sid == sid:
                    st.pending.discard(w)
                    if ok and not w.gone:
                        st.loaded.add(w)
            self.changed.emit()
        elif op == "done":
            job, w.job = w.job, None
            if job and job[0] == msg[1]:
                if msg[2] is None and job[3] in self.docs:
                    # It can't draw this page (too large a picture, a fault in the page):
                    # asking again would only fail again, so the page is drawn here.
                    self.docs[job[3]].failed.add(job[4])
                self._deliver(job[1], job[2], msg[2])
        elif op == "gone":
            if not w.gone or w.connected:
                stopped = w.gone            # by us, as the app closes (see stop)
                w.gone, w.connected = True, False
                w.outbox.put(None)
                for st in self.docs.values():
                    st.loaded.discard(w)
                    st.pending.discard(w)
                job, w.job = w.job, None
                if job and not stopped:
                    # It was ended for being stuck on this page (see _check), or the page
                    # crashed it: the page is not tried again, here or by another helper.
                    if job[4] is not None:
                        self._give_up(job[3], job[4])
                    if self.restarts < RESTARTS:
                        self.restarts += 1
                        self.workers.append(Worker(self))
                        for uid in list(self.docs):         # the new helper needs its copy of each document
                            self._refresh(uid, force=True)
                if job:
                    self._deliver(job[1], job[2], None)
                if not self._alive():       # no helpers left: everyone waiting is told to draw for themselves
                    waiting, self.wants = self.wants, {}
                    for entry in waiting.values():
                        for _, _, token in entry[4]:
                            self._deliver(entry[2], token, None)
                self.changed.emit()

    def _deliver(self, ref, token, image):
        owner = ref()
        if owner is not None:
            try:
                owner.render_done(token, image)
            except Exception:       # its widget has been deleted, or its document closed
                pass

    def _dispatch(self):
        for w in self.workers:
            if w.connected and not w.gone and w.job is None:
                found = self._next(w)
                if found is None:
                    continue        # nothing this one can draw; another may hold the document
                ref, token, sid, index, scale, uid, key = found
                job = next(self._ids)
                w.job = (job, ref, token, uid, key)
                w.since = time.monotonic()
                w.outbox.put(("render", job, sid, index, scale))
                if not self._watchdog.isActive():
                    self._watchdog.start()

    def _check(self):
        """A helper that has had one page in hand for too long is stuck on it (a page MuPDF
        never finishes): without this, two such pages would leave every page not yet drawn
        blank for good. The helper is ended; when it has gone, another is started in its
        place, and the page is shown as a stand-in from then on (see _handle)."""
        working = False
        for w in list(self.workers):
            if w.job is None or w.gone:
                continue
            working = True
            if time.monotonic() - w.since > HANG:
                w.kill()
        if not working:
            self._watchdog.stop()

    def _next(self, w):
        """Take the most urgent request this worker can draw now: the views' before the
        thumbnails', and of two views, the one that asked last. Requests that no helper
        can draw any more are handed back unanswered on the way."""
        refused, found = [], None
        in_hand = {x.job[4] for x in self.workers if x.job and not x.gone}
        for oid, entry in sorted(self.wants.items(), key=lambda kv: (kv[1][0], -kv[1][1])):
            _, _, ref, uid, requests = entry
            owner, st = ref(), self.docs.get(uid)
            if owner is None:
                del self.wants[oid]
                continue
            keep = []
            for n, (key, scale, token) in enumerate(requests):
                if key in in_hand or (st is not None and st.retry and key[2] in st.stuck and key not in st.keymap):
                    # Another helper is on this page already (it may be one that never ends,
                    # and would take this one too), or a snapshot with it is on its way.
                    keep.append((key, scale, token))
                elif (st is None or key not in st.keymap or key in st.failed or not (st.loaded or st.pending)
                        or not self._alive()):
                    refused.append((ref, token))
                elif w not in st.loaded:
                    keep.append((key, scale, token))
                else:
                    found = (ref, token, st.sid, st.keymap[key], scale, uid, key)
                    keep.extend(requests[n + 1:])
                    break
            if keep:
                entry[4] = keep
            else:
                del self.wants[oid]
            if found:
                break
        if refused:                 # told once this is done with, as they may ask again at once
            QTimer.singleShot(0, self, lambda: [self._deliver(ref, token, None) for ref, token in refused])
        return found


_service = None


def service():
    global _service
    if _service is None:
        _service = Renderer()
    return _service
