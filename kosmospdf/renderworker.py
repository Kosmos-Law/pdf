"""A helper process that draws pages for the window (see renderer). Run as
`python -m kosmospdf.renderworker`, or by the Windows build as `KosmosPDF.exe --render-worker`.

It holds a copy of each open document, sent by the app, and answers requests to draw one
page of one of them at a given scale. Nothing here loads Qt, so it starts quickly and stays
small. It ends when the app does: the connection closes, and so does the helper.
"""
import os
import sys


def end_with_app():
    """Have the system end this process when the app dies, however abruptly (Linux). The
    closed connection is noticed only between pages, and a page can take for ever."""
    if sys.platform != "linux":
        return
    try:
        import ctypes
        import signal
        ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0)         # 1: PR_SET_PDEATHSIG
    except Exception:
        pass


def main():
    end_with_app()          # before connecting: if the app has gone already, that fails
    from multiprocessing.connection import Client
    address = os.environ.pop("KOSMOSPDF_RENDER_ADDRESS", None)
    key = os.environ.pop("KOSMOSPDF_RENDER_KEY", None)
    if not address or not key:
        return 2
    conn = Client(address, authkey=bytes.fromhex(key))
    import pymupdf as fitz
    docs = {}           # snapshot id -> fitz.Document
    stored = None       # the snapshot whose images MuPDF's store holds (see core.claim_store)
    while True:
        try:
            msg = conn.recv()
        except (EOFError, OSError):
            return 0
        op = msg[0]
        if op == "doc":
            _, sid, data = msg
            try:
                doc = fitz.open("pdf", data)
                ok = not doc.needs_pass
                if ok:
                    docs[sid] = doc
            except Exception:
                ok = False
            del data, msg
            conn.send(("doc", sid, ok))
        elif op == "drop":
            doc = docs.pop(msg[1], None)
            if doc is not None:
                if stored == msg[1]:
                    fitz.TOOLS.store_shrink(100)
                    stored = None
                doc.close()
        elif op == "render":
            _, job, sid, index, scale = msg
            try:
                if stored != sid:
                    fitz.TOOLS.store_shrink(100)
                    stored = sid
                pix = docs[sid][index].get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                reply = ("done", job, pix.width, pix.height, pix.stride, pix.samples)
            except Exception:
                reply = ("done", job, 0, 0, 0, None)
            conn.send(reply)
            del reply


if __name__ == "__main__":
    sys.exit(main())
