"""Entry point. One process per user: launching again (e.g. double-clicking a PDF
in the file manager) hands the files to the running instance, so every document
lives in one process and tabs and pages can be dragged between all windows.

Startup is arranged so something appears quickly. A launch that only hands files
to the running copy does so before loading Qt. A first launch shows its window
before PyMuPDF is loaded and the document is opened (see MainWindow.open_when_shown).
"""
import importlib.util
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import time
import types

from . import __version__

WINDOWS = sys.platform == "win32"
# The single-instance handoff uses a plain socket (Python's socket module rather than
# QtNetwork, which needs Kerberos libraries the Flatpak runtime doesn't ship): a Unix
# socket, or on Windows, which has none, a loopback TCP port. Inside a Flatpak each
# launch gets its own /tmp, so the socket goes in the app's runtime folder, which all
# of its sandboxed copies share.
FLATPAK_ID = os.environ.get("FLATPAK_ID")
# --dev marks the development copy (./install.sh --dev): its own name, grey icon and
# socket, so it runs alongside the installed app instead of handing files to it.
DEV = "--dev" in sys.argv
_runtime = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
if FLATPAK_ID:
    SOCKET_PATH = os.path.join(_runtime, "app", FLATPAK_ID, "kosmospdf.sock")
elif WINDOWS:
    # Not a socket but a note of where the running copy listens: its port, a secret that
    # proves a caller read this file, and its process id (see _connect).
    SOCKET_PATH = os.path.join(os.environ.get("LOCALAPPDATA") or _runtime, "kosmospdf",
                               f"instance{'-dev' if DEV else ''}.json")
else:
    SOCKET_PATH = os.path.join(_runtime, f"kosmospdf{'-dev' if DEV else ''}-{os.getuid()}.sock")


def _connect():
    """A socket connected to the running copy, and the secret to send it (None on Unix).
    Raises OSError (or ValueError, for a damaged note) when nothing is listening."""
    if WINDOWS:
        with open(SOCKET_PATH) as f:
            note = json.load(f)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.5)
        try:
            s.connect(("127.0.0.1", int(note["port"])))
        except OSError:
            s.close()
            raise
        # Windows gives the focus only to the foreground process (this launch) or one it
        # names here; without this the running copy's window could only flash its button.
        try:
            import ctypes
            ctypes.windll.user32.AllowSetForegroundWindow(int(note["pid"]))
        except (OSError, AttributeError, ValueError, KeyError):
            pass
        return s, str(note["secret"])
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(SOCKET_PATH)
    except OSError:
        s.close()
        raise
    return s, None


def send_to_running(files, token=None):
    """Hand files to an already-running Kosmos PDF. False if none is running. On Wayland,
    `token` is this launch's activation token (XDG_ACTIVATION_TOKEN), which lets the
    running copy bring its window forward: Wayland gives focus only to a window that
    shows one."""
    try:
        s, secret = _connect()
    except (OSError, ValueError, KeyError):
        return False
    with s:
        try:
            # A copy is there, so give it time: one long PyMuPDF call (saving a big file, say)
            # stops all of its threads, the one that reads this included.
            s.settimeout(10)
            s.sendall(json.dumps({"files": files, "token": token, "secret": secret}).encode())
            if WINDOWS:
                # The port in the note may have been reused by another program since the copy
                # that wrote it died: only Kosmos PDF answers "ok".
                s.shutdown(socket.SHUT_WR)
                return s.recv(2) == b"ok"
            return True
        except OSError:
            return False


def finish_startup_notification():
    """End the desktop's busy cursor for a launch that handed its files on (see x11)."""
    from .x11 import finish_startup_notification as finish
    finish(os.environ.pop("DESKTOP_STARTUP_ID", ""))


class DeferredModule(types.ModuleType):
    """Stands in for a module until something uses it, then loads it and becomes it.
    (importlib's LazyLoader can't be used: an `import` statement itself loads the module.)"""

    def __getattr__(self, attr):
        # Introspection, such as the source lookup Shiboken's import hook does on every
        # newly imported module, doesn't count as use.
        if attr.startswith("__") and attr.endswith("__"):
            raise AttributeError(attr)
        if sys.modules.get(self.__name__) is self:
            del sys.modules[self.__name__]
        self.__dict__.update(importlib.import_module(self.__name__).__dict__)
        try:
            return self.__dict__[attr]
        except KeyError:
            raise AttributeError(f"module {self.__name__!r} has no attribute {attr!r}") from None


def defer_import(name):
    """Load a module only when first used. PyMuPDF takes a noticeable fraction of a
    second to load, and nothing needs it until a document is opened, which now happens
    after the window is on screen."""
    if name not in sys.modules and importlib.util.find_spec(name):
        sys.modules[name] = DeferredModule(name)


class LaunchLock:
    """Held by a launch from when it finds no running copy until it is listening for later
    launches itself (before it asks about the terms of use). Without it, several launches at once (some PDFs opened together with
    the app not yet running) would each find no running copy and each become one, and the
    same file could then be open, and saved, in two of them."""

    def __init__(self):
        self.file = None
        try:
            os.makedirs(os.path.dirname(SOCKET_PATH), exist_ok=True)
            self.file = open(SOCKET_PATH + ".lock", "a+")
        except OSError:
            pass

    def acquire(self):
        """True if the lock is now held (or can't be used at all); False if another launch has it."""
        if self.file is None:
            return True
        try:
            if WINDOWS:
                import msvcrt
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
        except Exception:           # no such locking here: go on without it
            self.release()
            return True

    def release(self):
        if self.file is not None:
            try:
                self.file.close()
            except OSError:
                pass
            self.file = None


class InstanceServer:
    """Listens for later launches and opens the files they pass on. A thread of its own takes
    the messages, so that a launch gets its answer while the window is busy (it would otherwise
    give up and become a second copy); on_files is then called in the main thread."""

    def __init__(self, on_files):
        from PySide6.QtCore import QCoreApplication, QObject, Qt, Signal, Slot

        class Relay(QObject):
            received = Signal(object, object)

            @Slot(object, object)
            def deliver(self, files, token):
                on_files(files, token)

        self.relay = Relay()            # belongs to this, the main thread, so deliver() runs here
        self.relay.received.connect(self.relay.deliver, Qt.QueuedConnection)
        self.secret = None
        self.closed = False
        os.makedirs(os.path.dirname(SOCKET_PATH), exist_ok=True)
        if WINDOWS:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.bind(("127.0.0.1", 0))
            self.secret = secrets.token_hex(16)
            note = {"port": self.sock.getsockname()[1], "secret": self.secret, "pid": os.getpid()}
            with open(SOCKET_PATH + ".tmp", "w") as f:
                json.dump(note, f)
            os.replace(SOCKET_PATH + ".tmp", SOCKET_PATH)   # never half-written when a launch reads it
        else:
            try:
                os.unlink(SOCKET_PATH)          # left behind by an instance that didn't exit cleanly
            except FileNotFoundError:
                pass
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.bind(SOCKET_PATH)
        self.sock.listen(128)
        # Once the app is quitting nothing would open the files, so later launches must not be
        # told "ok": with the socket closed they find no running copy and start up themselves.
        QCoreApplication.instance().aboutToQuit.connect(self.close)
        threading.Thread(target=self._listen, name="launches", daemon=True).start()

    def close(self):
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)    # wakes the thread waiting in accept() on Linux
        except OSError:                             # (on Windows closing does, and this isn't allowed)
            pass
        self.sock.close()

    def _listen(self):
        while not self.closed:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                time.sleep(0.1)         # closed, or a passing failure such as too many open files
                continue
            try:
                self._receive(conn)
            except Exception:           # whatever one message holds, go on listening for the next
                pass

    def _receive(self, conn):
        with conn:
            conn.settimeout(2)
            data = b""
            try:
                while chunk := conn.recv(65536):
                    data += chunk
            except OSError:
                pass
            try:
                message = json.loads(data.decode() or "[]")
            except ValueError:
                return
            if isinstance(message, list):      # from a launch of an earlier version: just the files
                message = {"files": message}
            if self.secret and message.get("secret") != self.secret:
                return                         # not a launch of Kosmos PDF (it didn't read the note)
            try:
                conn.sendall(b"ok")
            except OSError:
                pass
        self.relay.received.emit(message.get("files") or [], message.get("token"))


def app_icon():
    from PySide6.QtGui import QIcon
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons", "app")
    icon = QIcon()
    for size in (16, 24, 32, 48, 64, 128, 256):
        icon.addFile(os.path.join(folder, f"kosmospdf{'-dev' if DEV else ''}-{size}.png"))
    return icon


def window_for_files(windows, here=None):
    """The window a file from another launch goes to: the one used most recently, out of
    those on the workspace in view if any are. `here(window)` says whether a window is on
    that workspace (True, False, or None where that can't be told, as on Wayland)."""
    by_use = sorted(windows, key=lambda w: w.last_used, reverse=True)
    if here:
        nearby = [w for w in by_use if here(w)]
        if nearby:
            return nearby[0]
    return by_use[0] if by_use else None


def open_from_another_launch(paths, token=None):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication
    from .window import WINDOWS, MainWindow
    here = None
    if QGuiApplication.platformName() == "xcb":
        from .x11 import on_current_workspace
        here = lambda w: on_current_workspace(int(w.winId()))  # noqa: E731
    win = window_for_files(WINDOWS, here)
    fresh = win is None or not paths
    if fresh:                      # launched from the menu: a fresh window, on the workspace in view
        win = MainWindow()
        win.show()
    if paths:
        win.open_files(paths)
    if win.isMinimized():          # not showNormal(), which would also undo a maximized window
        win.setWindowState(win.windowState() & ~Qt.WindowMinimized)
    platform = QGuiApplication.platformName()
    if token and platform.startswith("wayland"):
        # Wayland gives the focus only to a window that shows the launch's activation token,
        # and lets the compositor decide where (typically, by switching to the window's
        # workspace). Qt reads the token from here when the window asks for the focus.
        os.environ["XDG_ACTIVATION_TOKEN"] = token
    win.raise_()
    win.activateWindow()
    if not fresh and platform == "xcb":
        # On X11 the window may be on another workspace, and the window manager won't give
        # it the focus at its own request: bring it to the user instead (see x11).
        from .x11 import bring_to_current_workspace
        bring_to_current_workspace(int(win.winId()))


def add_bundled_tools():
    """The Windows build (packaging/windows) carries OCRmyPDF, Tesseract and Ghostscript
    beside the app; put them where the OCR and PDF/A commands look, ahead of any copies
    installed on the machine."""
    if not getattr(sys, "frozen", False):
        return
    here = os.path.dirname(os.path.abspath(sys.executable))
    tools = os.path.join(here, "tools")
    ahead = [p for p in (here, os.path.join(tools, "tesseract"), os.path.join(tools, "gs", "bin")) if os.path.isdir(p)]
    os.environ["PATH"] = os.pathsep.join(ahead + [os.environ.get("PATH", "")])
    tessdata = os.path.join(tools, "tesseract", "tessdata")
    if os.path.isdir(tessdata):
        os.environ["TESSDATA_PREFIX"] = tessdata


def use_test_settings():
    """For test launches: keep settings (recent files, last folder) out of the user's own.
    Flatpak always sets XDG_CONFIG_HOME itself, so that can't be used to redirect them."""
    from PySide6.QtCore import QSettings
    if os.environ.get("KOSMOSPDF_SETTINGS_DIR"):
        QSettings.setDefaultFormat(QSettings.IniFormat)    # a folder of files, on Windows too (not the registry)
        for fmt in (QSettings.IniFormat, QSettings.NativeFormat):
            QSettings.setPath(fmt, QSettings.UserScope, os.environ["KOSMOSPDF_SETTINGS_DIR"])


def local_path(arg):
    """The path of a file named on the command line, which may be a file:// address."""
    if arg[:6].lower() != "file:/":
        return os.path.abspath(arg)
    from urllib.parse import unquote_to_bytes       # loaded only here, so a handoff stays quick
    host, path = "", arg[5:]
    if path.startswith("//"):
        host, slash, path = path[2:].partition("/")
        path = slash + path
    path = os.fsdecode(unquote_to_bytes(path))
    if WINDOWS:
        if host and host.lower() != "localhost":
            path = f"//{host}{path}"                # file://server/share/a.pdf
        elif path[2:3] == ":":
            path = path[1:]                         # file:///C:/a.pdf
    return os.path.abspath(path)


def files_in(args):
    """The files among the command line's arguments. One that starts with "-" is an option,
    unless there is a file of that name."""
    return [local_path(a) for a in args if a not in ("--dev", "--new-instance")
            and (not a.startswith("-") or os.path.isfile(a))]


def qt_args(argv):
    """The arguments Qt is given, for its own options (-platform, -style and so on). One holding
    bytes that aren't valid UTF-8 (a file name from an old zip, say) would crash it, and can't be
    an option of Qt's, so it is left out; the app itself takes its files from sys.argv."""
    def plain(arg):
        try:
            arg.encode()
        except UnicodeEncodeError:
            return False
        return True
    return [a for a in argv if plain(a)]


def main():
    # `kosmospdf label ...` labels exhibits from the command line, with no window (see cli).
    args = [a for a in sys.argv[1:] if a != "--dev"]
    if args and args[0] == "label":
        from .cli import main as label_main
        return label_main(args[1:])
    files = files_in(args)
    # --new-instance runs on its own, without taking over the running copy's socket.
    lock = None
    if "--new-instance" not in sys.argv:
        token = os.environ.get("XDG_ACTIVATION_TOKEN")
        handed = send_to_running(files, token)
        if not handed:
            # No copy is running. If another launch is starting up, wait until it listens
            # and hand the files to it; otherwise this launch is the one that starts up.
            lock = LaunchLock()
            give_up = time.monotonic() + 15
            while not handed and not lock.acquire() and time.monotonic() < give_up:
                time.sleep(0.1)
                handed = send_to_running(files, token)
            handed = handed or send_to_running(files, token)     # it may have begun listening just before the lock was got
        if handed:
            if lock:
                lock.release()
            finish_startup_notification()
            return 0

    # Qt and the app's modules are loaded only now, so a handoff above is quick.
    add_bundled_tools()
    defer_import("pymupdf")
    from PySide6.QtWidgets import QApplication
    from .theme import LucideStyle, follow_color_scheme
    from .window import MainWindow

    use_test_settings()
    app = QApplication(qt_args(sys.argv))
    app.setApplicationName("Kosmos PDF (Dev)" if DEV else "Kosmos PDF")   # also ends each window's title
    app.setApplicationVersion(__version__)
    app.setDesktopFileName(FLATPAK_ID or ("kosmospdf-dev" if DEV else "kosmospdf"))   # the installed .desktop file
    app.setWindowIcon(app_icon())
    app.setStyle(LucideStyle(app.style().name()))
    follow_color_scheme(app)
    # Listen for later launches before asking about the terms: the user may take minutes over
    # those, and a launch that found nobody listening would in the end become a second copy.
    # What arrives before there is a window waits for it.
    win = None

    def take(paths, token):
        if win is None:
            files.extend(paths)
        else:
            open_from_another_launch(paths, token)

    app.instance_server = None
    if "--new-instance" not in sys.argv:
        try:
            app.instance_server = InstanceServer(take)      # lives as long as the app
        except OSError:             # the app runs all the same, without later launches joining it
            pass
    if lock:
        lock.release()
    # Nothing can be done with the program until its terms (no warranty) are accepted.
    from .dialogs import TermsDialog, carry_over_settings, terms_accepted
    carry_over_settings()
    if not terms_accepted() and not TermsDialog().exec():
        if app.instance_server:
            app.instance_server.close()     # what was handed over is dropped: these terms were declined
        return 0
    win = MainWindow()
    win.show()
    win.open_when_shown(files)
    if FLATPAK_ID and not os.environ.get("KOSMOSPDF_SETTINGS_DIR") and not os.environ.get("KOSMOSPDF_SELFTEST"):
        from . import updates
        app.quiet_update = updates.QuietUpdate(app)     # keeps the Flatpak up to date (not in a test run)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
