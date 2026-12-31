"""Warehouse database.

Run:   python database.py                         leave it running next to simulation.py
Look:  python database.py "SELECT * FROM stock"   in a second terminal

dashboard.py does the same recording, so you need only one of the two.

It reads OpenPLC and writes every pallet, crane job and alarm into the SQL file
warehouse.db. It never writes to OpenPLC, so the warehouse works the same with
or without it. While it is closed it sees no crane jobs and alarms; the stock is
right again as soon as it runs.

Tables   products   what is on the pallets
         bins       the 24 places in the rack
         pallets    one row for every pallet that came in, and where it is now
         moves      one row for every finished crane job
         alarms     when an alarm came and when it went away
Views    stock      what is in each bin right now
         history    the crane jobs with pallet number and product
"""
import logging
import socket
import sqlite3
import sys
import time
from pathlib import Path

from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ModbusException

PLC_HOST, PLC_PORT = "127.0.0.1", 1502
MW = 1024                       # Modbus register of %MW0
DB_FILE = Path(__file__).with_name("warehouse.db")
logging.getLogger("pymodbus.logging").setLevel(logging.CRITICAL)   # the program tells it itself

PRODUCTS = ["Bottled water", "Paper rolls", "Spare parts", "Paint", "Snacks"]   # examples, change them
ALARMS = ["E-stop", "Simulation lost", "Infeed jam", "Outfeed jam", "Crane too slow",
          "Drive fault", "Bin already full", "Pallet lost"]
BINS = set(range(1, 25))
PLACES = ["crane", *range(1, 25), "infeed"]     # order of the pallet numbers in MW200 to MW225
AUTO = 2                        # value of MW61 when the warehouse is running
LOCK_PORT = 15030               # only one copy of this program can hold it

TABLES = """
CREATE TABLE IF NOT EXISTS products (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bins (
    bin        INTEGER PRIMARY KEY,
    level      INTEGER NOT NULL,
    col        INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pallets (
    id         INTEGER PRIMARY KEY,
    number     INTEGER NOT NULL,                     -- barcode, starts again when the simulation does
    product_id INTEGER REFERENCES products (id),
    place      TEXT NOT NULL,                        -- infeed, crane, rack, shipped, lost, removed
    bin        INTEGER REFERENCES bins (bin),        -- only while it is in the rack
    arrived    TEXT,
    stored     TEXT,
    shipped    TEXT
);
CREATE TABLE IF NOT EXISTS moves (
    id         INTEGER PRIMARY KEY,
    time       TEXT NOT NULL,
    job        TEXT NOT NULL,                        -- store, ship, or move from bin to bin
    pallet_id  INTEGER NOT NULL REFERENCES pallets (id),
    bin        INTEGER REFERENCES bins (bin),
    seconds    REAL                                  -- working time of the crane
);
CREATE TABLE IF NOT EXISTS alarms (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    started    TEXT NOT NULL,
    ended      TEXT
);
CREATE VIEW IF NOT EXISTS stock AS
    SELECT bins.bin, level, col, number AS pallet, name AS product, stored
    FROM bins
    LEFT JOIN pallets  ON pallets.bin = bins.bin
    LEFT JOIN products ON products.id = pallets.product_id
    ORDER BY bins.bin;
CREATE VIEW IF NOT EXISTS history AS
    SELECT moves.id, time, job, number AS pallet, name AS product, moves.bin, seconds
    FROM moves
    JOIN pallets       ON pallets.id = moves.pallet_id
    LEFT JOIN products ON products.id = pallets.product_id
    ORDER BY moves.id;
"""


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def say(text):
    print(time.strftime("%H:%M:%S "), text, flush=True)


def open_database():
    db = sqlite3.connect(DB_FILE, timeout=10)
    db.executescript(TABLES)
    db.executemany("INSERT INTO products VALUES (?, ?) "
                   "ON CONFLICT (id) DO UPDATE SET name = excluded.name", enumerate(PRODUCTS, 1))
    db.executemany("INSERT OR IGNORE INTO bins VALUES (?, ?, ?)",
                   [(b, (b - 1) // 6 + 1, (b - 1) % 6 + 1) for b in range(1, 25)])
    db.commit()
    return db


class Tracker:
    """Compares the machine with the database and writes down every change."""

    def __init__(self, db):
        self.db = db
        self.pallets = {number: (i, bin_no or place) for i, number, place, bin_no in db.execute(
            "SELECT id, number, place, bin FROM pallets WHERE place IN ('infeed', 'crane', 'rack')")}
        self.open_alarms = dict(db.execute("SELECT name, id FROM alarms WHERE ended IS NULL"))
        self.source = None      # where the pallet on the crane came from
        self.lost_contact()

    def lost_contact(self):
        """We do not see what happens now, so the next comparison is a new beginning."""
        self.first, self.last_step, self.seconds = True, 0, None

    # --- alarms ---
    def check_alarms(self, word):
        active = {name for i, name in enumerate(ALARMS) if word >> i & 1}
        for name in active - set(self.open_alarms):
            self.open_alarms[name] = self.db.execute(
                "INSERT INTO alarms (name, started) VALUES (?, ?)", (name, now())).lastrowid
            say(f"ALARM: {name}")
        for name in set(self.open_alarms) - active:
            self.db.execute("UPDATE alarms SET ended = ? WHERE id = ?", (now(), self.open_alarms.pop(name)))
            say(f"Alarm over: {name}")

    # --- pallets ---
    def check_pallets(self, r, numbers, dt):
        """r = MW0 to MW65, numbers = MW200 to MW225, dt = seconds since the last call"""
        mode, step, homed = r[61], r[62], r[6] >> 3 & 1
        if step == 0 or step < self.last_step:              # a new crane job begins
            self.seconds = 0
        elif mode == AUTO and self.seconds is not None:
            self.seconds += dt
        self.last_step = step

        seen = homed and not self.first     # if not, the simulation or this program has just started
        machine = {number: place for place, number in zip(PLACES, numbers) if number}
        changes = 0
        for number in set(self.pallets) - set(machine):
            if not seen or self.pallets[number][1] != "crane":
                self.leave(number, "removed")
            else:                                           # steps 30 to 60 carry a pallet
                self.leave(number, "lost" if 30 <= step <= 60 else "shipped")
            changes += 1
        for number, place in machine.items():
            if number not in self.pallets:
                self.add(number, place)
                changes += place in BINS
            elif self.pallets[number][1] != place:
                self.move(number, place, seen)
                changes += 1
        if self.first or changes and not seen:
            say(f"Compared with the machine: {len(BINS & set(machine.values()))} pallets in the rack")
        self.first = False

    def add(self, number, place):
        """A pallet the database does not have yet."""
        i = self.db.execute("INSERT INTO pallets (number, product_id, place, arrived) VALUES (?, ?, ?, ?)",
                            (number, number % len(PRODUCTS) + 1, place, now())).lastrowid
        self.pallets[number] = i, place
        self.save(i, place, "stored" if place in BINS else None)
        if place == "infeed":
            say(f"Pallet {number} arrived")

    def move(self, number, place, seen):
        """The pallet is in another place now. seen = the crane did it while we were watching."""
        i, old = self.pallets[number]
        self.pallets[number] = i, place
        self.save(i, place, "stored" if place in BINS else None)
        if place not in BINS:
            self.source = old
        elif seen and old == "crane":
            self.job("move" if self.source in BINS else "store", i, place)
            say(f"Pallet {number} stored in bin {place}")

    def leave(self, number, how):
        """The pallet is not in the warehouse any more: shipped, lost or removed."""
        i, _ = self.pallets.pop(number)
        self.save(i, how, "shipped" if how == "shipped" else None)
        if how == "shipped":
            bin_no = self.source if self.source in BINS else None
            self.job("ship", i, bin_no)
            say(f"Pallet {number} shipped" + (f" from bin {bin_no}" if bin_no else ""))
        elif how == "lost":
            say(f"Pallet {number} was lost")

    def save(self, i, place, time_column=None):
        bin_no = place if place in BINS else None
        self.db.execute("UPDATE pallets SET place = ?, bin = ? WHERE id = ?",
                        ("rack" if bin_no else place, bin_no, i))
        if time_column:
            self.db.execute(f"UPDATE pallets SET {time_column} = ? WHERE id = ?", (now(), i))

    def job(self, name, i, bin_no):
        seconds = None if self.seconds is None else round(self.seconds, 1)
        self.db.execute("INSERT INTO moves (time, job, pallet_id, bin, seconds) VALUES (?, ?, ?, ?, ?)",
                        (now(), name, i, bin_no, seconds))


class Heartbeat:
    """True while a number keeps changing."""

    def __init__(self):
        self.value, self.time, self.changes = None, 0.0, 0

    def beats(self, value):
        t = time.monotonic()
        if value != self.value:
            self.value, self.time, self.changes = value, t, self.changes + 1
        elif t - self.time > 2:
            self.changes = 0
        return self.changes > 2


def read(plc):
    """[MW0 to MW65, MW200 to MW225], or None if OpenPLC does not answer."""
    try:
        if plc.connected or plc.connect():
            answers = [plc.read_holding_registers(MW + first, count=n) for first, n in ((0, 66), (200, 26))]
            if not any(a.isError() for a in answers):
                return [a.registers for a in answers]
    except (ModbusException, OSError):
        pass
    plc.close()
    return None


def record():
    """Runs until Ctrl+C. Comes back at once if another program is already recording."""
    lock = socket.socket()      # a second copy would write everything twice
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
    except OSError:
        return
    db = open_database()
    tracker = Tracker(db)
    plc = ModbusTcpClient(PLC_HOST, port=PLC_PORT, timeout=1, retries=0)
    plc_beat, sim_beat = Heartbeat(), Heartbeat()
    status, last = "", time.monotonic()
    print(f"Writing to {DB_FILE.name}. Stop with Ctrl+C.", flush=True)
    while True:
        answer = read(plc)
        r, numbers = answer or (None, None)
        dt, last = time.monotonic() - last, time.monotonic()
        if not answer or not any(r[:9]):                    # no answer, or OpenPLC has just started
            plc_beat, sim_beat = Heartbeat(), Heartbeat()
        plc_ok = bool(answer) and plc_beat.beats(r[60])
        sim_ok = plc_ok and sim_beat.beats(r[0])
        old = sim_ok and any(r[7:9]) and not any(numbers)   # bins are full, but no pallet numbers
        text = ("Close the simulation and start simulation.py again, it is an older version" if old else
                "Connected to OpenPLC and the simulation" if sim_ok else
                "Waiting for the simulation" if plc_ok else "Waiting for OpenPLC")
        if text != status:
            status = text
            say(text)
        if plc_ok:
            tracker.check_alarms(r[65])
        if sim_ok and not old:
            tracker.check_pallets(r, numbers, dt)
        else:
            tracker.lost_contact()
        db.commit()
        time.sleep(0.1 if answer else 1)


def show(sql):
    """Print the answer to an SQL question. The file is opened read-only."""
    if not DB_FILE.exists():
        return print(f"{DB_FILE.name} does not exist yet. Start  python database.py  first.")
    try:
        db = sqlite3.connect(DB_FILE.as_uri() + "?mode=ro", uri=True)
        answer = db.execute(sql)
        rows = [[c[0] for c in answer.description or [("nothing to show",)]]]
        rows += [["" if v is None else str(v) for v in row] for row in answer]
    except sqlite3.Error as error:
        return print("SQL error:", error)
    wide = [max(map(len, column)) for column in zip(*rows)]
    rows.insert(1, ["-" * w for w in wide])
    for row in rows:
        print("  ".join(v.ljust(w) for v, w in zip(row, wide)).rstrip())


if __name__ == "__main__":
    try:
        if len(sys.argv) > 1:
            show(" ".join(sys.argv[1:]))
        else:
            record()
            print("The database is already being recorded by dashboard.py or another database.py.")
    except KeyboardInterrupt:
        print("Stopped.")
