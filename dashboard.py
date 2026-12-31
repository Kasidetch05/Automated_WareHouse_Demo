"""Warehouse dashboard: a web page for this warehouse.

Run:   python dashboard.py      the page opens by itself at http://localhost:8050

It reads the live signals from OpenPLC and the history from the SQL file
warehouse.db. It never writes to OpenPLC: START, STOP and RESET stay on the
CODESYS panel. If database.py does not run in its own terminal, this program
records the history too, so one terminal is enough for both.

The page itself is in the folder web: index.html, style.css, app.js and img.
"""
import json
import sqlite3
import threading
import time
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from pymodbus.client import ModbusTcpClient

import database

PORT = 8050
WEB = Path(__file__).with_name("web").resolve()
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".js": "text/javascript; charset=utf-8", ".webp": "image/webp", ".svg": "image/svg+xml"}
PERIODS = {"hour": (300, 12), "day": (3600, 24), "week": (86400, 7)}  # seconds per column, columns


# ======================================================================
# 1. LIVE SIGNALS FROM OPENPLC
# ======================================================================
def place_at(x, y):
    """Name of the place at a crane position: infeed, outfeed or a bin number."""
    column, level = round(x / 1000), int(y // 800)
    if column == 0:
        return "infeed"
    return "outfeed" if column == 7 else level * 6 + column


class Live(threading.Thread):
    """Reads OpenPLC ten times a second and remembers how the machine looks now."""

    def __init__(self):
        super().__init__(daemon=True)
        self.state = {}
        self.changed = threading.Condition()

    def run(self):
        plc = ModbusTcpClient(database.PLC_HOST, port=database.PLC_PORT, timeout=1, retries=0)
        beats = [database.Heartbeat() for _ in range(3)]
        db = None
        while True:
            answer = database.read(plc)
            if answer:
                r, numbers = answer
                plc_ok, sim_ok, hmi_ok = [b.beats(r[word]) for b, word in zip(beats, (60, 0, 42))]
                state = self.describe(r, numbers)
                state.update(plc=plc_ok, sim=plc_ok and sim_ok, hmi=plc_ok and hmi_ok)
            else:
                beats = [database.Heartbeat() for _ in range(3)]
                state = dict(plc=False, sim=False, hmi=False)
            try:                        # this number changes whenever the SQL file changes
                db = db or connect()
                state["data"] = db.execute("PRAGMA data_version").fetchone()[0]
            except sqlite3.Error:
                db = None
            with self.changed:
                if state != self.state:
                    self.state = state
                    self.changed.notify_all()
            time.sleep(0.1 if answer else 1)

    @staticmethod
    def describe(r, numbers):
        """r = MW0 to MW65, numbers = MW200 to MW225"""
        step = r[62]
        return dict(
            mode=r[61], step=step, homed=bool(r[6] & 8),
            alarms=[name for i, name in enumerate(database.ALARMS) if r[65] >> i & 1],
            x=r[3], y=r[4], z=r[5],
            target=place_at(r[21], r[22]) if step else None,
            fork=numbers[0], bins=numbers[1:25], infeed=numbers[25],
            arriving=bool(r[1] & 2), leaving=bool(r[1] & 24))


# ======================================================================
# 2. QUESTIONS TO THE SQL FILE
# ======================================================================
def connect():
    """Opens warehouse.db for reading only."""
    db = sqlite3.connect(database.DB_FILE.as_uri() + "?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def rows(sql, **values):
    db = connect()
    try:
        return [dict(r) for r in db.execute(sql, values)]
    finally:
        db.close()


def overview():
    """Everything the first page needs."""
    return dict(
        products=rows("SELECT id, name FROM products WHERE id <= :n ORDER BY id",
                      n=len(database.PRODUCTS)),
        pallets=rows("""SELECT number, product_id AS product, place, bin, arrived, stored
                        FROM pallets WHERE place IN ('rack', 'crane', 'infeed')"""),
        today=rows("""SELECT COUNT(*) FILTER (WHERE job = 'store') AS stored,
                             COUNT(*) FILTER (WHERE job = 'ship')  AS shipped,
                             AVG(seconds) AS seconds
                      FROM moves WHERE time >= date('now', 'localtime')""")[0],
        last_alarm={r["name"]: r["last"] for r in rows(
            "SELECT name, MAX(started) AS last FROM alarms GROUP BY name")},
        activity=rows("""
            SELECT time, job AS kind, pallet, product, bin, seconds FROM history
            UNION ALL
            SELECT started, 'alarm', NULL, name, ended IS NULL,
                   strftime('%s', ended) - strftime('%s', started) FROM alarms
            UNION ALL
            SELECT arrived, 'arrive', number, name, NULL, NULL
            FROM pallets JOIN products ON products.id = product_id
            WHERE stored IS NULL OR stored > arrived
            ORDER BY time DESC LIMIT 30"""))


def one_bin(bin="1"):
    return dict(
        jobs=rows("SELECT COUNT(*) AS n FROM moves WHERE bin = :bin", bin=bin)[0]["n"],
        history=rows("SELECT * FROM history WHERE bin = :bin ORDER BY id DESC LIMIT 8", bin=bin))


def pallets(place="here", find=""):
    where = {"here": "place IN ('rack', 'crane', 'infeed')", "all": "1"}.get(place, "place = :place")
    return dict(
        count={r["place"]: r["n"] for r in rows(
            "SELECT place, COUNT(*) AS n FROM pallets GROUP BY place")},
        rows=rows(f"""SELECT number, product_id AS product, name, place, bin, arrived, stored, shipped
                      FROM pallets LEFT JOIN products ON products.id = product_id
                      WHERE {where} AND (number LIKE :find OR name LIKE :find)
                      ORDER BY pallets.id DESC LIMIT 200""", place=place, find=f"%{find}%"))


def jobs(period="hour"):
    size, columns = PERIODS.get(period, PERIODS["hour"])
    now = datetime.now()
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = day + timedelta(seconds=((now - day).seconds // size + 1) * size)
    start = end - timedelta(seconds=size * columns)
    since = dict(start=start.strftime("%Y-%m-%d %H:%M:%S"))
    found = {(r["slot"], r["job"]): r["n"] for r in rows("""
        SELECT (strftime('%s', time) - strftime('%s', :start)) / :size AS slot, job, COUNT(*) AS n
        FROM moves WHERE time >= :start GROUP BY slot, job""", size=size, **since)}
    slots = [dict(time=(start + timedelta(seconds=size * i)).strftime("%Y-%m-%d %H:%M:%S"),
                  store=found.get((i, "store"), 0), ship=found.get((i, "ship"), 0))
             for i in range(columns)]
    return dict(
        size=size, slots=slots,
        total=rows("""SELECT COUNT(*) AS jobs, AVG(seconds) AS seconds, MAX(seconds) AS longest,
                             COUNT(*) FILTER (WHERE job = 'store') AS stored,
                             COUNT(*) FILTER (WHERE job = 'ship')  AS shipped
                      FROM moves WHERE time >= :start""", **since)[0],
        bins={r["bin"]: r["n"] for r in rows("""
            SELECT bin, COUNT(*) AS n FROM moves
            WHERE time >= :start AND bin IS NOT NULL GROUP BY bin""", **since)},
        rows=rows("""SELECT * FROM history WHERE time >= :start
                     ORDER BY id DESC LIMIT 100""", **since))


def alarms():
    return dict(
        names=database.ALARMS,
        types={r["name"]: r for r in rows("""
            SELECT name, COUNT(*) AS times, MAX(started) AS last FROM alarms GROUP BY name""")},
        rows=rows("""SELECT name, started, ended,
                            strftime('%s', COALESCE(ended, datetime('now', 'localtime')))
                            - strftime('%s', started) AS seconds
                     FROM alarms ORDER BY id DESC LIMIT 100"""))


API = {"/api/overview": overview, "/api/bin": one_bin, "/api/pallets": pallets,
       "/api/jobs": jobs, "/api/alarms": alarms}


# ======================================================================
# 3. THE WEB SERVER
# ======================================================================
class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        try:
            if url.path == "/live":
                self.send_live()
            elif url.path in API:
                self.send_json(url)
            else:
                self.send_file(url.path)
        except ConnectionError:         # the browser was closed
            pass

    def send_live(self):
        """An endless answer: one line for every change of the machine."""
        self.start(200, "text/event-stream")
        last = None
        while True:
            with LIVE.changed:
                LIVE.changed.wait_for(lambda: LIVE.state is not last, timeout=1)
                state = LIVE.state
            line = ": still here" if state is last else "data: " + json.dumps(state)
            self.wfile.write((line + "\n\n").encode())
            last = state

    def send_json(self, url):
        try:
            answer = API[url.path](**dict(parse_qsl(url.query)))
        except TypeError:
            return self.answer(400, b"unknown question", "text/plain")
        except sqlite3.Error as error:  # the SQL file is not there yet
            return self.answer(503, str(error).encode(), "text/plain")
        self.answer(200, json.dumps(answer).encode(), "application/json")

    def send_file(self, path):
        name = path.strip("/") or "index.html"
        for file in WEB.rglob("*.*"):   # only files that are really in the folder web
            if file.relative_to(WEB).as_posix() == name and file.suffix in TYPES:
                return self.answer(200, file.read_bytes(), TYPES[file.suffix])
        self.answer(404, b"not found", "text/plain")

    def answer(self, code, body, kind):
        self.start(code, kind, len(body))
        self.wfile.write(body)

    def start(self, code, kind, size=None):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-cache")
        if size is not None:
            self.send_header("Content-Length", str(size))
        self.end_headers()

    def log_message(self, *_):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False         # Windows would let a second copy use the same port
    request_queue_size = 100            # a page asks for many pictures at once


def keep_recording():
    """Does the job of database.py whenever nobody else does it."""
    while True:
        try:
            database.record()           # comes back at once if database.py is running
        except sqlite3.Error as error:
            print("SQL file:", error, flush=True)
        time.sleep(3)


LIVE = Live()


def main():
    address = f"http://localhost:{PORT}"
    try:
        server = Server(("127.0.0.1", PORT), Page)
    except OSError:
        print(f"The dashboard is already running: {address}")
        return webbrowser.open(address)
    threading.Thread(target=keep_recording, daemon=True).start()
    LIVE.start()
    print(f"Dashboard: {address}   Stop with Ctrl+C.", flush=True)
    webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


if __name__ == "__main__":
    main()
